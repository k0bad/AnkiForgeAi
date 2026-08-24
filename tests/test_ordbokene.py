"""Тесты на дозаполнение форм из Bokmålsordboka.

Покрыть:
- разбор дампа: теги словоформ → ключи схемы forms, род из тегов парадигмы
- выбор между равноправными нормами bokmål (husene, а не husa)
- род карточки перебивает словарь, пока словарь его подтверждает (jenta, не jenten)
- запись форм так, как её ждёт карточка ("å gå", "har gått")
- заголовки, которые не леммы (sokker) и композиты (labfrakk)
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from ankicards.enrich.ordbokene import Index, _build, fill_forms
from ankicards.models import POS, Card, Status


def _article(article_id: int, lemma: str, tags: list[str], inflection: list[tuple[list[str], str]]):
    return {
        "article_id": article_id,
        "lemmas": [
            {
                "lemma": lemma,
                "hgno": 0,
                "paradigm_info": [
                    {
                        "tags": tags,
                        "from": "1996-01-01",
                        "to": None,
                        "inflection": [{"tags": t, "word_form": w} for t, w in inflection],
                    }
                ],
            }
        ],
    }


def _noun(article_id, lemma, gender, definite_sg, indefinite_pl, definite_pl):
    return _article(
        article_id,
        lemma,
        ["NOUN", gender],
        [
            (["Sing", "Ind"], lemma),
            (["Sing", "Def"], definite_sg),
            (["Plur", "Ind"], indefinite_pl),
            (["Plur", "Def"], definite_pl),
        ],
    )


@pytest.fixture
def index(tmp_path: Path) -> Index:
    dump = {}
    # hus — две действующие нормы среднего рода, husa и husene
    dump["1"] = _noun(1, "hus", "Neuter", "huset", "hus", "husa")
    dump["2"] = _noun(2, "hus", "Neuter", "huset", "hus", "husene")
    # jente — мужской и женский варианты одной леммы
    dump["3"] = _noun(3, "jente", "Masc", "jenten", "jenter", "jentene")
    dump["4"] = _noun(4, "jente", "Fem", "jenta", "jenter", "jentene")
    dump["5"] = _noun(5, "sokk", "Masc", "sokken", "sokker", "sokkene")
    # ert: первая парадигма вырожденная — одна лемма, ни одной словоформы
    dump["11"] = _article(11, "ert", ["NOUN", "Masc"], [(["Sing", "Ind"], "ert")])
    dump["12"] = _noun(12, "ert", "Masc", "erten", "erter", "ertene")
    # два разных слова с общей словоформой brillene
    dump["13"] = _noun(13, "brille", "Masc", "brillen", "briller", "brillene")
    dump["14"] = _noun(14, "brill", "Masc", "brillen", "briller", "brillene")
    dump["6"] = _noun(6, "frakk", "Masc", "frakken", "frakker", "frakkene")
    # устаревшая парадигма (есть `to`) — в индекс попасть не должна
    dump["7"] = {
        "article_id": 7,
        "lemmas": [
            {
                "lemma": "sokk",
                "hgno": 0,
                "paradigm_info": [
                    {
                        "tags": ["NOUN", "Fem"],
                        "from": "1938-01-01",
                        "to": "1996-01-01",
                        "inflection": [{"tags": ["Sing", "Def"], "word_form": "sokka"}],
                    }
                ],
            }
        ],
    }
    dump["8"] = _article(
        8,
        "gå",
        ["VERB"],
        [
            (["Inf"], "gå"),
            (["Pres"], "går"),
            (["Past"], "gikk"),
            (["<PerfPart>"], "gått"),
            (["Adj", "<PerfPart>", "Plur"], "gåtte"),
        ],
    )
    dump["9"] = _article(
        9,
        "finne",
        ["VERB"],
        [(["Pres"], "finner"), (["Past"], "fant"), (["<PerfPart>"], "funnet")],
    )
    dump["10"] = _article(
        10,
        "stor",
        ["ADJ"],
        [
            (["Pos", "Masc/Fem", "Ind", "Sing"], "stor"),
            (["Pos", "Plur"], "store"),
            (["Pos", "Neuter", "Ind", "Sing"], "stort"),
            (["Cmp"], "større"),
            (["Sup", "Ind"], "størst"),
        ],
    )
    path = tmp_path / "bm.sqlite"
    _build(dump, path)
    return Index(path)


def _card(word: str, pos: POS, forms: dict | None = None, card_id: int = 1) -> Card:
    return Card(
        id=card_id,
        language="nb",
        word=word,
        translation="—",
        pos=pos,
        forms=forms,
        status=Status.REVIEW,
    )


def test_noun_paradigm_prefers_moderate_norm(index: Index) -> None:
    """Из husa/husene берётся husene — та норма, в которой сделаны прочие карточки."""
    match = index.lookup("hus", POS.NOUN, gender="n")
    assert match is not None
    assert match.forms == {
        "gender": "n",
        "indefinite_singular": "hus",
        "definite_singular": "huset",
        "indefinite_plural": "hus",
        "definite_plural": "husene",
    }
    assert match.ambiguous is False


def test_known_gender_picks_its_paradigm(index: Index) -> None:
    """Род с карточки (из статьи Bildetema) выбирает парадигму, а не переписывается."""
    feminine = index.lookup("jente", POS.NOUN, gender="f")
    masculine = index.lookup("jente", POS.NOUN, gender="m")
    assert feminine is not None and masculine is not None
    assert feminine.forms["definite_singular"] == "jenta"
    assert masculine.forms["definite_singular"] == "jenten"
    assert feminine.gender_changed is None


def test_gender_not_in_dictionary_is_replaced(index: Index) -> None:
    """Если словарь такого рода не знает, парадигма берётся с его родом — и это видно."""
    match = index.lookup("frakk", POS.NOUN, gender="n")
    assert match is not None
    assert match.gender_changed == "m"
    assert match.forms["gender"] == "m"
    assert match.forms["definite_singular"] == "frakken"


def test_obsolete_paradigm_is_ignored(index: Index) -> None:
    """Парадигма с датой окончания (`to`) — не норма, в индекс не идёт."""
    match = index.lookup("sokk", POS.NOUN)
    assert match is not None
    assert match.forms["definite_singular"] == "sokken"


def test_degenerate_paradigm_loses_to_a_full_one(index: Index) -> None:
    """У части статей дампа есть парадигма из одной леммы без словоформ."""
    match = index.lookup("ert", POS.NOUN)
    assert match is not None
    assert match.forms["definite_singular"] == "erten"
    assert match.forms["definite_plural"] == "ertene"


def test_inflected_headword_can_take_its_lemma_paradigm(index: Index) -> None:
    """С флагом заголовок-словоформа получает парадигму леммы, но не переименовывается."""
    card = _card("sokker", POS.NOUN)
    report = fill_forms([card], index, inflected_headwords=True)
    assert card.word == "sokker"
    assert card.forms is not None
    assert card.forms["indefinite_singular"] == "sokk"
    assert report.filled[0]["method"] == "inflected"


def test_ambiguous_lemma_is_never_guessed(index: Index) -> None:
    """bønner — и «молитвы», и «бобы»; выбирать за человека тут нечего."""
    card = _card("brillene", POS.NOUN)
    report = fill_forms([card], index, inflected_headwords=True)
    assert card.forms is None
    assert [e["word"] for e in report.not_a_lemma] == ["brillene"]


def test_verb_forms_use_card_convention(index: Index) -> None:
    """Инфинитив с å, перфект с har — как их ждёт шаблон карточки."""
    match = index.lookup("å gå", POS.VERB)
    assert match is not None
    assert match.forms == {
        "infinitive": "å gå",
        "present": "går",
        "past": "gikk",
        "perfect": "har gått",
    }


def test_particle_verb_keeps_its_particle(index: Index) -> None:
    match = index.lookup("å finne på", POS.VERB)
    assert match is not None
    assert match.forms["infinitive"] == "å finne på"
    assert match.forms["past"] == "fant på"


def test_adjective_forms(index: Index) -> None:
    match = index.lookup("stor", POS.ADJECTIVE)
    assert match is not None
    assert match.forms["positive_neuter"] == "stort"
    assert match.forms["positive_plural"] == "store"
    assert match.forms["comparative"] == "større"


def test_compound_inflects_by_last_root(index: Index) -> None:
    """labfrakk нет в словаре, но склоняется он как frakk."""
    match = index.lookup("labfrakk", POS.NOUN)
    assert match is not None
    assert match.method == "compound"
    assert match.forms["definite_singular"] == "labfrakken"
    assert match.forms["indefinite_plural"] == "labfrakker"


def test_spelling_variants_are_tried(index: Index) -> None:
    """«tak (innvendig)» и «is / iskrem» — заголовки карточки, а не леммы."""
    match = index.lookup("hus (utvendig)", POS.NOUN, gender="n")
    assert match is not None
    assert match.method == "variant"
    assert match.forms["definite_singular"] == "huset"


def test_inflected_headword_gets_no_forms(index: Index) -> None:
    """sokker — множественное от sokk; парадигма противоречила бы заголовку."""
    card = _card("sokker", POS.NOUN)
    report = fill_forms([card], index)
    assert card.forms is None
    assert report.not_a_lemma == [{"id": 1, "word": "sokker", "pos": "noun", "lemmas": ["sokk"]}]


def test_fill_forms_writes_and_tags(index: Index) -> None:
    card = _card("hus", POS.NOUN, forms={"gender": "n"})
    report = fill_forms([card], index)
    assert card.forms is not None
    assert card.forms["definite_plural"] == "husene"
    assert "forms::ordbokene" in card.tags
    assert report.counts()["filled"] == 1


def test_complete_card_is_left_alone(index: Index) -> None:
    forms = {
        "gender": "n",
        "indefinite_singular": "hus",
        "definite_singular": "huset",
        "indefinite_plural": "hus",
        "definite_plural": "husa",
    }
    card = _card("hus", POS.NOUN, forms=dict(forms))
    report = fill_forms([card], index)
    assert card.forms == forms
    assert report.counts()["filled"] == 0


def test_unknown_word_is_reported(index: Index) -> None:
    card = _card("plastelina", POS.NOUN)
    report = fill_forms([card], index)
    assert card.forms is None
    assert [e["word"] for e in report.missing] == ["plastelina"]


def test_index_records_attribution(tmp_path: Path) -> None:
    """Лицензия CC BY 4.0 требует указания источника — оно лежит в самом индексе."""
    path = tmp_path / "bm.sqlite"
    _build({"1": _noun(1, "bil", "Masc", "bilen", "biler", "bilene")}, path)
    with sqlite3.connect(path) as conn:
        meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
    assert "CC BY 4.0" in meta["source"]
