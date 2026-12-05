"""Правила раскладки по колодам (`anki.deck_rules` в config.yaml, issue #85).

- DeckRule/AnkiConfig: совпадение по source и/или topic (fnmatch, с учётом регистра),
  первое совпавшее правило решает, нет совпадения — колода профиля; ошибки конфига.
- push: каждая карточка уходит в свою колоду, недостающие колоды создаются,
  `push --deck` перекрывает правила.
- sync: обходит колоду профиля и колоды правил, заметку из подколоды считает один
  раз; заметку, которая лишь ушла из обходимых колод, не считает удалённой.
- check_level_progress: считает по всем колодам языка сразу.

AnkiConnect здесь настоящий, подменён только HTTP-слой (_FakeAnkiServer._post).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from ankicards.anki.connect import AnkiConnect
from ankicards.anki.notetype import _get_note_type_name
from ankicards.anki.sync import sync_anki_to_cache
from ankicards.config import (
    AnkiConfig,
    Config,
    DeckRule,
    DedupeConfig,
    EnrichConfig,
    ImagesConfig,
    IngestConfig,
    LLMConfig,
    LoggingConfig,
    PathsConfig,
    ReviewConfig,
    TagsConfig,
    TTSConfig,
    resolve_anki_profile,
)
from ankicards.db import Database
from ankicards.models import POS, Card, Level, Status
from ankicards.pipeline import check_level_progress, push_approved

# Колода профиля nb (languages/nb/language.yaml) — она же колода по умолчанию.
DEFAULT_DECK = "Norsk"

RULES = [
    {"source": "bildetema:*", "deck": "Bildetema"},
    {"topic": "kap*", "deck": "Norsk::Læreboka"},
]


def _make_config(
    tmp_path: Path, rules: list[dict] | None = None, ingest: IngestConfig | None = None
) -> Config:
    return Config(
        language="nb",
        paths=PathsConfig(
            db=tmp_path / "test.db",
            logs_dir=tmp_path / "logs",
            audio_dir=tmp_path / "audio",
            images_dir=tmp_path / "images",
            prompts_dir=tmp_path / "prompts",
        ),
        anki=AnkiConfig.model_validate({"deck_rules": RULES if rules is None else rules}),
        dedupe=DedupeConfig(),
        ingest=ingest or IngestConfig(),
        llm=LLMConfig(),
        tts=TTSConfig(),
        images=ImagesConfig(enabled=False),
        review=ReviewConfig(),
        enrich=EnrichConfig(grammar=False, examples=False, pronunciation=False),
        logging=LoggingConfig(),
        tags=TagsConfig(),
    )


def _card(
    word: str,
    *,
    source: str | None = None,
    topic: str | None = None,
    status: Status = Status.APPROVED,
    level: Level | None = None,
) -> Card:
    return Card(
        language="nb",
        word=word,
        pos=POS.NOUN,
        translation="перевод",
        source=source,
        topic=topic,
        status=status,
        level=level,
    )


@pytest.fixture
def db(tmp_path: Path) -> Database:
    return Database(tmp_path / "cards.db")


# ───────────── Сопоставление правил ─────────────


def _profile(rules: list[dict]) -> AnkiConfig:
    return AnkiConfig.model_validate({"deck_name": DEFAULT_DECK, "deck_rules": rules})


def _deck(profile: AnkiConfig, source: str | None = None, topic: str | None = None) -> str:
    return profile.deck_for(source=source, topic=topic, language="nb")


def test_source_glob_matches_a_suffixed_source() -> None:
    """Импорт несёт номер записи после двоеточия (`bildetema:V0001`) — точное имя
    источника не совпало бы ни с одной карточкой, нужен шаблон."""
    profile = _profile([{"source": "bildetema:*", "deck": "Bildetema"}])

    assert _deck(profile, source="bildetema:V0001") == "Bildetema"
    assert _deck(profile, source="topic-gen") == DEFAULT_DECK

    exact = _profile([{"source": "bildetema", "deck": "Bildetema"}])
    assert _deck(exact, source="bildetema:V0001") == DEFAULT_DECK


def test_source_glob_covers_bare_and_suffixed_forms() -> None:
    profile = _profile([{"source": "excel*", "deck": "Excel"}])

    assert _deck(profile, source="excel") == "Excel"
    assert _deck(profile, source="excel:ark1") == "Excel"


def test_topic_glob_is_case_sensitive() -> None:
    profile = _profile([{"topic": "kap*", "deck": "Norsk::Læreboka"}])

    assert _deck(profile, topic="kap1") == "Norsk::Læreboka"
    assert _deck(profile, topic="kap12") == "Norsk::Læreboka"
    assert _deck(profile, topic="mat") == DEFAULT_DECK
    # fnmatchcase, а не fnmatch: тот на Windows регистр игнорирует
    assert _deck(profile, topic="Kap1") == DEFAULT_DECK


def test_rule_with_both_conditions_needs_both_to_match() -> None:
    profile = _profile([{"source": "topic-gen", "topic": "kap*", "deck": "Norsk::Læreboka"}])

    assert _deck(profile, source="topic-gen", topic="kap2") == "Norsk::Læreboka"
    assert _deck(profile, source="topic-gen", topic="mat") == DEFAULT_DECK
    assert _deck(profile, source="manual", topic="kap2") == DEFAULT_DECK


def test_first_matching_rule_wins() -> None:
    profile = _profile(
        [
            {"topic": "kap1", "deck": "Først"},
            {"topic": "kap*", "deck": "Deretter"},
        ]
    )

    assert _deck(profile, topic="kap1") == "Først"
    assert _deck(profile, topic="kap2") == "Deretter"


def test_card_without_the_field_does_not_match_a_wildcard() -> None:
    """`topic: "*"` — «любая тема», а не «тема не важна»: карточка без темы мимо."""
    profile = _profile([{"topic": "*", "deck": "MedTema"}, {"source": "*", "deck": "MedKilde"}])

    assert _deck(profile, topic="mat") == "MedTema"
    assert _deck(profile, source="manual") == "MedKilde"
    assert _deck(profile) == DEFAULT_DECK


def test_no_rules_falls_back_to_profile_deck(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path, rules=[])

    assert AnkiConnect(cfg).deck_for(_card("hus", source="bildetema:V0001")) == DEFAULT_DECK


def test_rule_can_be_scoped_to_one_language() -> None:
    profile = _profile([{"source": "bildetema:*", "deck": "Bildetema", "language": "de"}])

    assert _deck(profile, source="bildetema:V0001") == DEFAULT_DECK
    assert profile.deck_for(source="bildetema:V0001", topic=None, language="de") == "Bildetema"
    assert profile.decks("nb") == [DEFAULT_DECK]
    assert profile.decks("de") == [DEFAULT_DECK, "Bildetema"]


def test_decks_lists_default_then_rule_decks_without_repeats() -> None:
    profile = _profile(
        [
            {"source": "bildetema:*", "deck": "Bildetema"},
            {"topic": "kap*", "deck": "Norsk::Læreboka"},
            {"topic": "dyr::*", "deck": "Bildetema"},
            {"topic": "reise", "deck": DEFAULT_DECK},
        ]
    )

    assert profile.decks("nb") == [DEFAULT_DECK, "Bildetema", "Norsk::Læreboka"]


def test_rule_without_source_or_topic_is_a_config_error() -> None:
    with pytest.raises(ValidationError, match="source и/или topic"):
        DeckRule.model_validate({"deck": "Bildetema"})


def test_rule_with_unknown_key_is_a_config_error() -> None:
    """Опечатка в ключе (`tpoic`) иначе молча превращала бы правило в «без условия»
    или выкидывала бы условие — extra keys запрещены."""
    with pytest.raises(ValidationError, match="tpoic"):
        DeckRule.model_validate({"tpoic": "kap*", "deck": "Norsk::Læreboka"})


def test_rule_with_empty_deck_or_pattern_is_a_config_error() -> None:
    with pytest.raises(ValidationError):
        DeckRule.model_validate({"source": "bildetema:*", "deck": ""})
    with pytest.raises(ValidationError):
        DeckRule.model_validate({"topic": "", "deck": "Norsk::Læreboka"})


def test_rules_load_from_yaml_as_documented(tmp_path: Path) -> None:
    raw = yaml.safe_load(
        """
        deck_name: Norsk
        deck_rules:
          - { source: "bildetema:*", deck: Bildetema }
          - { topic: "kap*", deck: "Norsk::Læreboka" }
        """
    )
    anki = AnkiConfig.model_validate(raw)

    assert [r.deck for r in anki.deck_rules] == ["Bildetema", "Norsk::Læreboka"]
    # и доходят до профиля, по которому работают push/sync
    cfg = _make_config(tmp_path, rules=raw["deck_rules"])
    assert resolve_anki_profile(cfg).deck_rules == anki.deck_rules


# ───────────── Двойник AnkiConnect на уровне HTTP ─────────────


class _Collection:
    """Коллекция Anki в памяти: колоды и заметки. Одна на несколько клиентов —
    чтобы второй sync с другим конфигом видел то же самое, что и первый."""

    def __init__(self, decks: list[str] | None = None) -> None:
        self.decks: list[str] = list(decks if decks is not None else [DEFAULT_DECK])
        self.created: list[str] = []
        self.notes: dict[int, dict[str, Any]] = {}
        self.queries: list[str] = []
        self._next_id = 1000

    def put(self, deck: str, word: str, tags: list[str] | None = None, interval: int = 0) -> int:
        note_id = self._next_id
        self._next_id += 1
        self.notes[note_id] = {
            "deck": deck,
            "fields": {"Word": word},
            "tags": tags or [],
            "interval": interval,
        }
        return note_id

    def search(self, query: str) -> list[int]:
        """`deck:"X"` — как в Anki, вместе с подколодами `X::…`; плюс `tag:…`."""
        self.queries.append(query)
        deck = re.search(r'deck:"([^"]+)"', query)
        tag = re.search(r"tag:(\S+)", query)
        found = []
        for note_id, note in self.notes.items():
            if deck and not (note["deck"] == deck[1] or note["deck"].startswith(deck[1] + "::")):
                continue
            if tag and tag[1] not in note["tags"]:
                continue
            found.append(note_id)
        return found


class _FakeAnkiServer(AnkiConnect):
    """Настоящий AnkiConnect, у которого подменён только _post — отвечает из
    _Collection. Номер карточки = номер заметки * 10 (одна карточка на заметку)."""

    def __init__(
        self, cfg: Config, collection: _Collection | None = None, deck: str | None = None
    ) -> None:
        super().__init__(cfg, deck=deck)
        self.col = collection or _Collection()

    async def _post(self, payload: dict[str, Any]) -> Any:
        action, params = payload["action"], payload["params"]
        result: Any
        col = self.col
        if action == "deckNames":
            result = list(col.decks)
        elif action == "createDeck":
            col.decks.append(params["deck"])
            col.created.append(params["deck"])
            result = len(col.decks)
        elif action == "modelNames":
            result = [_get_note_type_name()]
        elif action == "addNote":
            note = params["note"]
            assert note["deckName"] in col.decks, "колода должна существовать заранее"
            result = col.put(note["deckName"], note["fields"]["Word"], note["tags"])
        elif action == "findNotes":
            result = col.search(params["query"])
        elif action == "notesInfo":
            result = [
                {
                    "noteId": nid,
                    "fields": {k: {"value": v} for k, v in col.notes[nid]["fields"].items()},
                    "tags": col.notes[nid]["tags"],
                }
                if nid in col.notes
                else {}
                for nid in params["notes"]
            ]
        elif action == "findCards":
            result = [nid * 10 for nid in col.search(params["query"])]
        elif action == "cardsInfo":
            result = [
                {"cardId": cid, "interval": col.notes[cid // 10]["interval"]}
                for cid in params["cards"]
            ]
        else:
            raise AssertionError(f"неожиданный вызов AnkiConnect: {action}")
        return {"result": result, "error": None}


# ───────────── push ─────────────


async def test_push_routes_each_card_to_its_deck(tmp_path: Path, db: Database) -> None:
    cfg = _make_config(tmp_path)
    picture = _card("ugle", source="bildetema:V0042", topic="dyr::fugler")
    chapter = _card("å spise", source="topic-gen", topic="kap2")
    food = _card("brød", source="topic-gen", topic="mat")
    for card in (picture, chapter, food):
        db.insert_card(card)

    col = _Collection()
    pushed = await push_approved(db, _FakeAnkiServer(cfg, col), cfg)

    assert pushed == 3
    by_word = {n["fields"]["Word"]: n["deck"] for n in col.notes.values()}
    assert by_word == {
        "ugle": "Bildetema",
        "å spise": "Norsk::Læreboka",
        "brød": DEFAULT_DECK,
    }
    # недостающие колоды созданы, по одному разу; существующая не пересоздаётся
    assert sorted(col.created) == ["Bildetema", "Norsk::Læreboka"]
    for card in (picture, chapter, food):
        saved = db.get_by_id(card.id)
        assert saved is not None
        assert saved.status == Status.PUSHED


async def test_push_deck_option_overrides_rules(tmp_path: Path, db: Database) -> None:
    cfg = _make_config(tmp_path)
    db.insert_card(_card("ugle", source="bildetema:V0042"))
    db.insert_card(_card("å spise", topic="kap2"))
    db.insert_card(_card("brød", topic="mat"))

    col = _Collection()
    pushed = await push_approved(db, _FakeAnkiServer(cfg, col, deck="Ekstra"), cfg)

    assert pushed == 3
    assert {n["deck"] for n in col.notes.values()} == {"Ekstra"}
    assert col.created == ["Ekstra"]


async def test_ensure_deck_without_arguments_creates_the_default_deck(tmp_path: Path) -> None:
    """`init` зовёт ensure_deck() без аргументов — это по-прежнему колода профиля."""
    col = _Collection(decks=[])
    await _FakeAnkiServer(_make_config(tmp_path), col).ensure_deck()

    assert col.created == [DEFAULT_DECK]


# ───────────── sync ─────────────


async def test_sync_covers_every_rule_deck_without_duplicates(tmp_path: Path, db: Database) -> None:
    """`deck:"Norsk"` в Anki находит и `Norsk::Læreboka` — заметка оттуда приходит
    из двух запросов, а в кэш и в счёт попадает один раз. Чужая колода — мимо."""
    cfg = _make_config(tmp_path)
    col = _Collection()
    col.put(DEFAULT_DECK, "brød")
    col.put("Norsk::Læreboka", "spise")
    col.put("Bildetema", "ugle")
    col.put("English", "bread")

    count = await sync_anki_to_cache(db, _FakeAnkiServer(cfg, col), cfg)

    assert count == 3
    assert sorted(word for _, word in db.all_anki_words("nb")) == ["brød", "spise", "ugle"]
    assert sorted(col.queries) == sorted(
        ['deck:"Norsk"', 'deck:"Bildetema"', 'deck:"Norsk::Læreboka"']
    )


def _pushed(db: Database, word: str, note_id: int) -> Card:
    card = _card(word, status=Status.PUSHED)
    db.insert_card(card)
    with db.connect() as conn:
        conn.execute("UPDATE cards SET anki_note_id = ? WHERE id = ?", (note_id, card.id))
    return card


async def test_sync_keeps_card_whose_note_only_left_the_synced_decks(
    tmp_path: Path, db: Database
) -> None:
    """Правило убрали — его колода выпала из sync, но заметка в Anki жива: это не
    удаление, карточка и её номер остаются. Действительно удалённая — удаляется."""
    with_rules = _make_config(tmp_path)
    col = _Collection()
    moved_note = col.put("Bildetema", "ugle")
    deleted_note = col.put(DEFAULT_DECK, "brød")
    moved = _pushed(db, "ugle", moved_note)
    deleted = _pushed(db, "brød", deleted_note)
    await sync_anki_to_cache(db, _FakeAnkiServer(with_rules, col), with_rules)

    del col.notes[deleted_note]
    without_rules = _make_config(tmp_path, rules=[])
    await sync_anki_to_cache(db, _FakeAnkiServer(without_rules, col), without_rules)

    assert db.get_by_id(moved.id) is not None
    assert db.get_by_id(deleted.id) is None
    # из кэша дедупликации ушла: sync эту колоду больше не обходит
    assert db.all_anki_words("nb") == []


# ───────────── check_level_progress ─────────────


def _level_ingest(min_cards: int, ratio: float) -> IngestConfig:
    return IngestConfig(
        level_progress_min_cards={"a1": min_cards},
        level_progress_mature_ratio=ratio,
        level_progress_mature_interval_days=21,
    )


async def test_level_progress_counts_across_all_decks(tmp_path: Path, db: Database) -> None:
    cfg = _make_config(tmp_path, ingest=_level_ingest(3, 0.6))
    for word in ("brød", "spise", "ugle"):
        db.insert_card(_card(word, status=Status.PUSHED, level=Level.A1))
    col = _Collection()
    col.put(DEFAULT_DECK, "brød", tags=["level::a1"], interval=30)
    col.put("Norsk::Læreboka", "spise", tags=["level::a1"], interval=30)
    col.put("Bildetema", "ugle", tags=["level::a1"], interval=1)
    col.put("English", "bread", tags=["level::a1"], interval=30)

    hints = await check_level_progress(db, _FakeAnkiServer(cfg, col), cfg)

    # три карточки из трёх колод языка: подколода не задвоена, чужая колода не в счёт
    assert hints == [
        {"level": "a1", "next_level": "a2", "total": 3, "mature": 2, "mature_ratio": 0.67}
    ]


async def test_level_progress_sees_cards_routed_to_rule_decks(tmp_path: Path, db: Database) -> None:
    """Раньше считалась одна колода профиля (с подколодами): карточки, разложенные
    правилами в отдельную колоду верхнего уровня, в подсчёт не попадали."""
    ingest = _level_ingest(3, 0.5)
    for word in ("brød", "spise", "ugle"):
        db.insert_card(_card(word, status=Status.PUSHED, level=Level.A1))
    col = _Collection()
    col.put(DEFAULT_DECK, "brød", tags=["level::a1"], interval=30)
    col.put("Norsk::Læreboka", "spise", tags=["level::a1"], interval=30)
    col.put("Bildetema", "ugle", tags=["level::a1"], interval=30)

    no_rules = _make_config(tmp_path, rules=[], ingest=ingest)
    assert await check_level_progress(db, _FakeAnkiServer(no_rules, col), no_rules) == []

    with_rules = _make_config(tmp_path, ingest=ingest)
    hints = await check_level_progress(db, _FakeAnkiServer(with_rules, col), with_rules)
    assert [h["total"] for h in hints] == [3]
