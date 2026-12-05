"""Тесты duplicates (issue #86): повторы слова внутри базы, только чтение."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ankicards import cli
from ankicards.db import Database
from ankicards.duplicates import (
    find_duplicates,
    normalize_translation,
    summarize,
    translations_match,
)
from ankicards.models import POS, Card, Status

_PREFIXES = {"nb": ["å", "en", "ei", "et", "ei/en"], "en": []}


def _prefixes_for(language: str) -> list[str]:
    return _PREFIXES.get(language, [])


def _card(
    word: str,
    translation: str = "кровать",
    language: str = "nb",
    status: Status = Status.APPROVED,
    **kw: object,
) -> Card:
    return Card(
        language=language, word=word, pos=POS.NOUN, translation=translation, status=status, **kw
    )


def _find(cards: list[Card]):
    return find_duplicates(cards, prefixes_for=_prefixes_for)


def test_normalize_translation_ignores_case_space_trailing_punct() -> None:
    assert normalize_translation("  Дом  большой. ") == "дом большой"
    assert normalize_translation("дом;") == "дом"


def test_translations_share_one_meaning() -> None:
    assert translations_match("дом, здание", "Здание")
    assert translations_match("дом; жильё", "жильё; кров")
    assert not translations_match("дом", "домик")


def test_lemma_prefix_and_case_group_together() -> None:
    groups = _find([_card("ei/en seng"), _card("Seng"), _card("bord")])
    assert len(groups) == 1
    assert groups[0].word == "seng"
    assert len(groups[0].cards) == 2


def test_same_translation_is_merge_different_is_homonym() -> None:
    merge = _find([_card("seng", "кровать"), _card("seng", "Кровать.")])
    homonym = _find([_card("fil", "файл"), _card("fil", "полоса")])
    assert merge[0].kind == "merge"
    assert homonym[0].kind == "homonym"
    assert summarize(merge + homonym) == {"words": 2, "cards": 4, "merge": 1, "homonym": 1}


def test_languages_do_not_group_together() -> None:
    assert _find([_card("bar", language="nb"), _card("bar", language="en")]) == []


def test_skipped_cards_are_excluded() -> None:
    assert _find([_card("seng"), _card("seng", status=Status.SKIPPED)]) == []


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Database:
    database = Database(tmp_path / "cards.db")
    monkeypatch.setattr(cli, "_cfg", lambda language: None)
    monkeypatch.setattr(cli, "_open_db", lambda cfg: database)
    return database


def test_cli_json_shape_and_exit_code(db: Database) -> None:
    db.insert_card(_card("seng", topic="mat", source="a", anki_note_id=7))
    db.insert_card(_card("ei/en seng", topic="kap2", source="b"))
    db.insert_card(_card("hus", "дом"))

    result = CliRunner().invoke(cli.app, ["duplicates", "--json"])

    assert result.exit_code == 0
    data = json.loads(result.output)
    assert len(data) == 1
    assert data[0]["kind"] == "merge"
    assert data[0]["language"] == "nb"
    first = data[0]["cards"][0]
    assert set(first) == {
        "id",
        "word",
        "translation",
        "topic",
        "status",
        "source",
        "anki_note_id",
    }
    assert first["anki_note_id"] == 7


def test_cli_exit_zero_without_duplicates(db: Database) -> None:
    db.insert_card(_card("hus", "дом"))
    result = CliRunner().invoke(cli.app, ["duplicates"])
    assert result.exit_code == 0
    result = CliRunner().invoke(cli.app, ["duplicates", "--json"])
    assert json.loads(result.output) == []


def test_cli_human_output_has_summary(db: Database) -> None:
    db.insert_card(_card("seng", "кровать"))
    db.insert_card(_card("seng", "кровать"))
    result = CliRunner().invoke(cli.app, ["duplicates"])
    assert result.exit_code == 0
    assert "кандидат на слияние" in result.output
