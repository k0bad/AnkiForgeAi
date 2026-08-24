"""Грамматические формы из ordbokene.no — без единого обращения к LLM.

Стадия grammar самая дорогая в пайплайне: склонение каждого слова генерирует
модель. Между тем оно уже описано в Bokmålsordboka, которую Språkrådet и UiB
отдают целиком под CC BY 4.0 — недельный дамп `article.json.gz` (~19 МБ,
93 703 статьи) со всеми словоформами и проставленными на них тегами.

Модуль качает дамп один раз, собирает из него локальный индекс (SQLite рядом с
основной базой) и отдаёт формы уже в схеме `languages/nb/language.yaml`.

Чего здесь нет: транскрипции (в дампе она у 4.7 % статей, почти только у
заимствований) и примеров с переводом — это по-прежнему за LLM.

Только bokmål: у нюнорска свой дамп и свои парадигмы, а профиля `nn` в проекте
нет (см. CLAUDE.md, принцип 7).
"""

from __future__ import annotations

import gzip
import json
import re
import sqlite3
from collections.abc import Iterable
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import structlog

from .._net import http_retry
from ..config import Config
from ..models import POS, Card
from .grammar import INFLECTED_POS, forms_complete

logger = structlog.get_logger()

DUMP_URL = "https://ord.uib.no/bm/fil/article.json.gz"
DOWNLOAD_TIMEOUT = 120.0
SOURCE_PREFIX = "ordbokene"

#: Условие лицензии CC BY 4.0 — указание источника. Уходит в журнал действий,
#: чтобы происхождение форм не терялось вместе с этой сессией.
ATTRIBUTION = "Bokmålsordboka (Språkrådet / UiB), CC BY 4.0"

#: Тег, по которому в Anki видно, что парадигму дал словарь, а не модель.
SOURCE_TAG = "forms::ordbokene"


class OrdbokeneError(RuntimeError):
    """Дамп недоступен или его формат изменился."""


# ───────────────────────── разбор дампа ─────────────────────────

# Теги словоформ у ordbokene — Universal Dependencies; здесь только те наборы,
# которые ложатся на схему forms из languages/nb/language.yaml. Остальные
# (пассив, причастия, императив) карточке не нужны и отбрасываются.
_NOUN_TAGS: dict[tuple[str, ...], str] = {
    ("Sing", "Ind"): "indefinite_singular",
    ("Sing", "Def"): "definite_singular",
    ("Plur", "Ind"): "indefinite_plural",
    ("Plur", "Def"): "definite_plural",
}
_VERB_TAGS: dict[tuple[str, ...], str] = {
    ("Inf",): "infinitive",
    ("Pres",): "present",
    ("Past",): "past",
    ("<PerfPart>",): "perfect",
}
_ADJ_TAGS: dict[tuple[str, ...], str] = {
    ("Pos", "Masc/Fem", "Ind", "Sing"): "positive_common",
    ("Pos", "Masc", "Ind", "Sing"): "positive_common",
    ("Pos", "Neuter", "Ind", "Sing"): "positive_neuter",
    ("Pos", "Plur"): "positive_plural",
    ("Cmp",): "comparative",
    ("Sup", "Ind"): "superlative",
}
_TAGS_BY_POS = {POS.NOUN: _NOUN_TAGS, POS.VERB: _VERB_TAGS, POS.ADJECTIVE: _ADJ_TAGS}
_GENDER_TAGS = {"Masc": "m", "Fem": "f", "Neuter": "n"}
_LEMMA_KEY = {
    POS.NOUN: "indefinite_singular",
    POS.VERB: "infinitive",
    POS.ADJECTIVE: "positive_common",
}


def _pos_of(tags: list[str]) -> POS | None:
    if "NOUN" in tags:
        return POS.NOUN
    if "VERB" in tags:
        return POS.VERB
    # ADJ+Ord — порядковые числительные (fjerde, femte); склоняются иначе и в
    # проекте живут как num, не как adj.
    if "ADJ" in tags and "Ord" not in tags:
        return POS.ADJECTIVE
    return None


def _paradigms(dump: dict) -> Iterable[tuple[str, POS, str | None, dict[str, str]]]:
    """(лемма, часть речи, род, формы) по каждой действующей парадигме дампа."""
    for article in dump.values():
        lemma_entries: list[dict[str, Any]] = article.get("lemmas") or []
        for lemma_entry in lemma_entries:
            lemma = lemma_entry.get("lemma")
            if not lemma:
                continue
            paradigm_infos: list[dict[str, Any]] = lemma_entry.get("paradigm_info") or []
            for info in paradigm_infos:
                # `to` — дата, с которой парадигма перестала быть нормой (формы
                # 1938 года и подобное). Такие в карточку не нужны.
                if info.get("to"):
                    continue
                tags = info.get("tags") or []
                pos = _pos_of(tags)
                if pos is None:
                    continue
                mapping = _TAGS_BY_POS[pos]
                forms: dict[str, str] = {}
                inflections: list[dict[str, Any]] = info.get("inflection") or []
                for inflection in inflections:
                    key = mapping.get(tuple(inflection.get("tags") or []))
                    word_form = inflection.get("word_form")
                    if key and word_form and key not in forms:
                        forms[key] = word_form
                # Начальную форму дамп в inflection даёт не всегда — она и есть лемма.
                forms.setdefault(_LEMMA_KEY[pos], lemma)
                gender = next((_GENDER_TAGS[t] for t in tags if t in _GENDER_TAGS), None)
                yield lemma, pos, gender, forms


# ───────────────────────── индекс на диске ─────────────────────────

_SCHEMA = """
CREATE TABLE paradigm (
    lemma TEXT NOT NULL,
    pos TEXT NOT NULL,
    gender TEXT,
    forms TEXT NOT NULL,
    seq INTEGER NOT NULL
);
CREATE INDEX paradigm_lookup ON paradigm(lemma, pos);
CREATE TABLE inflected (
    form TEXT NOT NULL,
    lemma TEXT NOT NULL,
    pos TEXT NOT NULL
);
CREATE INDEX inflected_lookup ON inflected(form, pos);
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
"""


def index_path(cfg: Config) -> Path:
    """Куда кладётся индекс — рядом с SQLite, как кэш Bildetema."""
    return cfg.paths.db.parent / SOURCE_PREFIX / "bm.sqlite"


@http_retry
async def _download(url: str) -> bytes:
    async with httpx.AsyncClient(timeout=DOWNLOAD_TIMEOUT, follow_redirects=True) as client:
        response = await client.get(url)
        response.raise_for_status()
        return response.content


def _build(dump: dict, path: Path) -> dict[str, int]:
    tmp = path.with_suffix(".building")
    tmp.unlink(missing_ok=True)
    counts = {"paradigms": 0, "inflected": 0}
    with closing(sqlite3.connect(tmp)) as conn:
        conn.executescript(_SCHEMA)
        for seq, (lemma, pos, gender, forms) in enumerate(_paradigms(dump)):
            conn.execute(
                "INSERT INTO paradigm (lemma, pos, gender, forms, seq) VALUES (?, ?, ?, ?, ?)",
                (lemma, pos.value, gender, json.dumps(forms, ensure_ascii=False), seq),
            )
            counts["paradigms"] += 1
            rows = {(w, lemma, pos.value) for w in forms.values() if w != lemma}
            conn.executemany("INSERT INTO inflected (form, lemma, pos) VALUES (?, ?, ?)", rows)
            counts["inflected"] += len(rows)
        conn.execute("INSERT INTO meta (key, value) VALUES (?, ?)", ("articles", str(len(dump))))
        conn.execute("INSERT INTO meta (key, value) VALUES (?, ?)", ("source", ATTRIBUTION))
        conn.commit()
    tmp.replace(path)
    return counts


async def ensure_index(cfg: Config, refresh: bool = False) -> Path:
    """Отдать путь к индексу, собрав его при первом обращении (или при refresh).

    Дамп обновляется на стороне UiB раз в неделю, а нормы склонения меняются ещё
    реже — поэтому кэш без TTL, пересборка только по явной просьбе.
    """
    path = index_path(cfg)
    if path.exists() and not refresh:
        logger.debug("ordbokene.index_hit", path=str(path))
        return path

    logger.info("ordbokene.download", url=DUMP_URL)
    raw = await _download(DUMP_URL)
    try:
        payload = gzip.decompress(raw)
    except OSError as e:  # не gzip — значит формат раздачи поменялся
        raise OrdbokeneError(f"{DUMP_URL} вернул не gzip: {e}") from e
    dump = json.loads(payload)
    if not isinstance(dump, dict) or not dump:
        raise OrdbokeneError(f"{DUMP_URL}: ожидался словарь статей, пришло {type(dump).__name__}")

    path.parent.mkdir(parents=True, exist_ok=True)
    counts = _build(dump, path)
    logger.info("ordbokene.index_built", path=str(path), articles=len(dump), **counts)
    return path


# ───────────────────────── выбор парадигмы ─────────────────────────


@dataclass(frozen=True)
class Match:
    """Найденная парадигма и то, как именно она нашлась."""

    forms: dict[str, str]
    #: exact — слово есть в словаре как есть; variant — нашлось после снятия
    #: пояснения в скобках или выбора одного из вариантов через «/»;
    #: compound — парадигму дал последний корень композита (labfrakk → frakk);
    #: inflected — заголовок сам словоформа, парадигма взята у его леммы
    #: (только при fill_forms(inflected_headwords=True)).
    method: str
    lemma: str
    #: У слова несколько равноправных норм bokmål, и правило выбора оставило
    #: больше одной (barna/barnene). Формы верные, но вариант спорный.
    ambiguous: bool = False
    #: Род карточки словарь не подтвердил, парадигма взята с его собственным.
    gender_changed: str | None = None


def _radical_count(forms: dict[str, str]) -> int:
    """Сколько форм в парадигме радикальные (на -a: barna, kasta, hoda).

    Между равноправными нормами bokmål проект держится умеренной: её дают
    учебники, и в ней уже сделаны все карточки, которые сгенерировала модель.
    """
    return sum(1 for key, value in forms.items() if key != "gender" and value.endswith("a"))


def _choose(
    rows: list[tuple[str | None, dict[str, str]]], pos: POS, gender: str | None
) -> tuple[str | None, dict[str, str], bool]:
    """Выбрать одну парадигму из нескольких; вернуть (род, формы, спорно ли)."""
    pool = rows
    if gender:
        same_gender = [r for r in pool if r[0] == gender]
        if same_gender:
            pool = same_gender
    # У части статей дамп держит вырожденную парадигму — только лемма, ни одной
    # словоформы (`ert` → {"indefinite_singular": "ert"}). Выбрать её значит
    # отчитаться, что слова в словаре толком нет, хотя рядом лежит полная.
    if len(pool) > 1:
        richest = max(len(f) for _, f in pool)
        pool = [r for r in pool if len(r[1]) == richest]
    if len(pool) > 1:
        fewest = min(_radical_count(f) for _, f in pool)
        pool = [r for r in pool if _radical_count(r[1]) == fewest]
    if len(pool) > 1 and pos is POS.NOUN:
        # У среднего рода основная норма — нулевое множественное (et hus – hus),
        # у мужского и женского, наоборот, с окончанием (en bil – biler). Это
        # разводит ansikt/ansikter и fot/føtter, где предыдущее правило дало ничью.
        bare_plural = (gender or pool[0][0]) == "n"
        agreeing = [
            r
            for r in pool
            if (r[1].get("indefinite_plural") == r[1].get("indefinite_singular")) == bare_plural
        ]
        if agreeing:
            pool = agreeing
    distinct = {json.dumps(f, sort_keys=True, ensure_ascii=False) for _, f in pool}
    return pool[0][0], pool[0][1], len(distinct) > 1


# ───────────────────────── поиск по индексу ─────────────────────────

_PAREN = re.compile(r"\s*\([^)]*\)")


def _spellings(word: str) -> list[str]:
    """Заголовок карточки бывает не леммой: «tak (innvendig)», «is / iskrem»."""
    out = [word]
    stripped = _PAREN.sub("", word).strip()
    if stripped and stripped not in out:
        out.append(stripped)
    for part in (stripped or word).split("/"):
        part = part.strip()
        if part and part not in out:
            out.append(part)
    return out


def _split_verb(word: str) -> tuple[str, str]:
    """«å finne på» → («finne», « på»): ни å, ни частица к словарю не идут."""
    bare = word[2:].strip() if word.lower().startswith("å ") else word.strip()
    head, _, particle = bare.partition(" ")
    return head, (f" {particle.strip()}" if particle.strip() else "")


def _to_card_convention(forms: dict[str, str], pos: POS) -> dict[str, str]:
    """Привести формы к записи, принятой в карточках (см. prompts/grammar_forms.md)."""
    if pos is not POS.VERB:
        return forms
    out = dict(forms)
    if out.get("infinitive"):
        out["infinitive"] = f"å {out['infinitive']}"
    if out.get("perfect"):
        out["perfect"] = f"har {out['perfect']}"
    return out


class Index:
    """Открытый индекс парадигм. Держать один на прогон — соединение переиспользуется."""

    def __init__(self, path: Path) -> None:
        if not path.exists():
            raise OrdbokeneError(f"Индекс {path} не собран — сначала ensure_index()")
        self._conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> Index:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _rows(self, lemma: str, pos: POS) -> list[tuple[str | None, dict[str, str]]]:
        cur = self._conn.execute(
            "SELECT gender, forms FROM paradigm WHERE lemma = ? AND pos = ? ORDER BY seq",
            (lemma, pos.value),
        )
        return [(gender, json.loads(forms)) for gender, forms in cur.fetchall()]

    def lemmas_of(self, form: str, pos: POS) -> list[str]:
        """Леммы, у которых `form` — одна из словоформ (sokker → sokk, spør → spørre)."""
        cur = self._conn.execute(
            "SELECT DISTINCT lemma FROM inflected WHERE form = ? AND pos = ? ORDER BY lemma",
            (form, pos.value),
        )
        return [row[0] for row in cur.fetchall()]

    def _compound(self, word: str, pos: POS) -> tuple[str, list[tuple[str | None, dict]]] | None:
        """Композит склоняется по последнему корню: labfrakk → frakk, tursekk → sekk.

        Первая часть должна быть осмысленной (от трёх букв), иначе «druer»
        разбирается как «d» + «uer» (морской окунь) и карточка получает
        выдуманную парадигму.
        """
        for cut in range(3, max(4, len(word) - 2)):
            tail = word[cut:]
            if len(tail) < 3:
                break
            rows = self._rows(tail, pos)
            if rows:
                return word[:cut], rows
        return None

    def lookup(self, word: str, pos: POS, gender: str | None = None) -> Match | None:
        """Найти парадигму для заголовка карточки. None — в словаре ничего нет."""
        if pos not in _TAGS_BY_POS:
            return None
        particle = ""
        candidates = _spellings(word)
        if pos is POS.VERB:
            head, particle = _split_verb(word)
            candidates = _spellings(head)
        for position, spelling in enumerate(candidates):
            rows = self._rows(spelling, pos)
            if rows:
                method = "exact" if position == 0 and spelling == word else "variant"
                return self._match(rows, pos, gender, method, spelling, particle)
        for spelling in candidates:
            # Слово, которое словарь знает как чужую словоформу, композитом не
            # разбираем: «magneter» — это множественное от «magnet», а по кускам
            # оно раскладывается в «magn» + «eter» (эфир) и даёт чужую парадигму.
            # Ответ по такой карточке — её же заголовок, а он не за нами.
            if self.lemmas_of(spelling, pos):
                return None
            if " " in spelling:
                continue
            found = self._compound(spelling, pos)
            if not found:
                continue
            prefix, rows = found
            tail = self._match(rows, pos, gender, "compound", spelling[len(prefix) :], particle)
            forms = {
                key: (value if key == "gender" else prefix + value)
                for key, value in tail.forms.items()
            }
            return Match(forms, "compound", tail.lemma, tail.ambiguous, tail.gender_changed)
        return None

    def _match(
        self,
        rows: list[tuple[str | None, dict[str, str]]],
        pos: POS,
        gender: str | None,
        method: str,
        lemma: str,
        particle: str,
    ) -> Match:
        chosen_gender, forms, ambiguous = _choose(rows, pos, gender)
        if particle:
            forms = {key: value + particle for key, value in forms.items()}
        if chosen_gender:
            forms = {"gender": chosen_gender, **forms}
        forms = _to_card_convention(forms, pos)
        changed = chosen_gender if (gender and chosen_gender and chosen_gender != gender) else None
        return Match(forms, method, lemma, ambiguous, changed)


# ───────────────────────── применение к карточкам ─────────────────────────


@dataclass
class FillReport:
    """Что получилось у прогона — для отчёта в CLI и для журнала действий."""

    filled: list[dict[str, Any]] = field(default_factory=list)
    ambiguous: list[dict[str, Any]] = field(default_factory=list)
    gender_changed: list[dict[str, Any]] = field(default_factory=list)
    #: Заголовок карточки — не лемма, а словоформа (sokker, spør). Парадигму для
    #: такой карточки не ставим: она противоречила бы её же заглавному слову.
    not_a_lemma: list[dict[str, Any]] = field(default_factory=list)
    missing: list[dict[str, Any]] = field(default_factory=list)

    def counts(self) -> dict[str, int]:
        return {
            "filled": len(self.filled),
            "ambiguous": len(self.ambiguous),
            "gender_changed": len(self.gender_changed),
            "not_a_lemma": len(self.not_a_lemma),
            "missing": len(self.missing),
        }


def _complete_for(forms: dict[str, str], pos: POS) -> bool:
    probe = Card(language="nb", word="_", translation="_", pos=pos, forms=forms)
    return forms_complete(probe)


def fill_forms(cards: list[Card], index: Index, inflected_headwords: bool = False) -> FillReport:
    """Проставить карточкам недостающие парадигмы. Меняет карточки на месте.

    Род, уже стоящий на карточке, сохраняется — он пришёл из статьи Bildetema, а
    не из догадки. Остальные формы словарь перебивает: там, где они были, их
    ставила модель, и расхождение с Bokmålsordboka — это её ошибка
    (paraplyholder → paraplyholders вместо paraplyholdere).

    `inflected_headwords` — что делать с карточками, чей заголовок сам является
    словоформой (Bildetema держит отдельные карточки на `tå` и `tær`, каждую со
    своим фото и своей записью диктора). Переименовать такую в лемму нельзя: фото
    и звук останутся от прежнего слова. Но парадигма леммы — верное описание
    этого же слова, и таблица `ert – erten – erter – ertene` на обороте карточки
    «erter» ничего не искажает, а показывает недостающую половину. По умолчанию
    всё же выключено: заголовок и `indefinite_singular` при этом расходятся, и
    решать, приемлемо ли это, человеку. Леммы-омонимы (`bønner` — и «молитвы», и
    «бобы») не заполняются никогда: угадывать за человека тут нечего.
    """
    report = FillReport()
    for card in cards:
        if card.pos not in INFLECTED_POS or forms_complete(card):
            continue
        info = {"id": card.id, "word": card.word, "pos": card.pos.value}
        gender = (card.forms or {}).get("gender")
        match = index.lookup(card.word, card.pos, gender)
        if match is None:
            lemmas = index.lemmas_of(card.word, card.pos)
            if lemmas and inflected_headwords and len(lemmas) == 1:
                match = index.lookup(lemmas[0], card.pos, gender)
                if match is not None:
                    match = Match(
                        match.forms,
                        "inflected",
                        lemmas[0],
                        match.ambiguous,
                        match.gender_changed,
                    )
            if match is None:
                if lemmas:
                    report.not_a_lemma.append({**info, "lemmas": lemmas})
                else:
                    report.missing.append(info)
                continue
        if not _complete_for(match.forms, card.pos):
            report.missing.append({**info, "partial": True})
            continue
        card.forms = match.forms
        if SOURCE_TAG not in card.tags:
            card.tags = [*card.tags, SOURCE_TAG]
        entry = {**info, "method": match.method, "lemma": match.lemma, "forms": match.forms}
        report.filled.append(entry)
        if match.ambiguous:
            report.ambiguous.append(entry)
        if match.gender_changed:
            report.gender_changed.append({**entry, "was": gender, "now": match.gender_changed})
    return report
