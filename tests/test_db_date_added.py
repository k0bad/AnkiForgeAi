"""cards.date_added: на диск — только YYYY-MM-DD, старые метки времени читаются (issue #82).

Метка времени вида `2026-08-17T19:10:51.318000+00:00` писалась молча (модель не
проверяет присваивание, а datetime — подкласс date), а падала при чтении — в
get_by_status, то есть в stats/doctor/review/push разом, и без указания, какая
карточка виновата.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from ankicards.db import CorruptCardError, Database
from ankicards.models import POS, Card, Status

TIMESTAMP = "2026-08-17T19:10:51.318000+00:00"


@pytest.fixture
def db(tmp_path: Path) -> Database:
    return Database(tmp_path / "cards.db")


def _card(word: str = "hus") -> Card:
    return Card(language="nb", word=word, pos=POS.NOUN, translation="дом")


def _raw_date(db: Database, card_id: int | None) -> str:
    with db.connect() as conn:
        row = conn.execute("SELECT date_added FROM cards WHERE id = ?", (card_id,)).fetchone()
    return str(row["date_added"])


def _force_date_added(db: Database, card_id: int | None, raw: str) -> None:
    """Записать date_added в обход CHECK — как это делалось в базах до issue #82."""
    with db.connect() as conn:
        conn.execute("PRAGMA ignore_check_constraints = ON")
        conn.execute("UPDATE cards SET date_added = ? WHERE id = ?", (raw, card_id))


# ───────────── запись ─────────────


def test_insert_writes_a_datetime_as_its_date(db: Database) -> None:
    card = _card()
    # Присваивание модель не проверяет, и datetime — подкласс date: так это и проскакивало.
    card.date_added = datetime(2026, 8, 17, 19, 10, 51, 318000, tzinfo=UTC)

    db.insert_card(card)

    assert _raw_date(db, card.id) == "2026-08-17"
    stored = db.get_by_id(card.id)  # type: ignore[arg-type]
    assert stored is not None
    assert stored.date_added == date(2026, 8, 17)


def test_insert_writes_a_timestamp_string_as_its_date(db: Database) -> None:
    card = _card()
    card.date_added = TIMESTAMP  # type: ignore[assignment]

    db.insert_card(card)

    assert _raw_date(db, card.id) == "2026-08-17"


def test_insert_rejects_an_unparseable_date_naming_the_card(db: Database) -> None:
    card = _card("sokk")
    card.date_added = "вчера"  # type: ignore[assignment]

    with pytest.raises(ValueError, match=r"«sokk».*'вчера'"):
        db.insert_card(card)

    assert card.id is None  # номер не выделен — карточка отвалилась до INSERT
    assert db.all_words() == []


def test_update_card_does_not_write_date_added(db: Database) -> None:
    """date_added неизменяем при UPDATE (db._IMMUTABLE_ON_UPDATE) — метка времени,
    оказавшаяся в объекте, через update_card на диск не попадает."""
    card = _card()
    db.insert_card(card)
    written = _raw_date(db, card.id)

    card.date_added = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)
    card.translation = "дом, здание"
    db.update_card(card)

    assert _raw_date(db, card.id) == written
    stored = db.get_by_id(card.id)  # type: ignore[arg-type]
    assert stored is not None
    assert stored.translation == "дом, здание"


# ───────────── чтение ─────────────


def test_read_tolerates_a_timestamp_left_by_an_old_write(db: Database) -> None:
    good, bad = _card("hus"), _card("bil")
    db.insert_card(good)
    db.insert_card(bad)
    _force_date_added(db, bad.id, TIMESTAMP)

    cards = {c.word: c for c in db.get_by_status(Status.PENDING)}

    assert set(cards) == {"hus", "bil"}  # одна старая строка не роняет всю выборку
    assert cards["bil"].date_added == date(2026, 8, 17)


def test_unreadable_date_names_the_card_and_the_value(db: Database) -> None:
    card = _card()
    db.insert_card(card)
    _force_date_added(db, card.id, "вчера")

    with pytest.raises(CorruptCardError) as excinfo:
        db.get_by_status(Status.PENDING)

    message = str(excinfo.value)
    assert f"id={card.id}" in message
    assert "'вчера'" in message
    assert isinstance(excinfo.value, ValueError)  # кто ловил ValueError, ловит и это


# ───────────── схема ─────────────


def test_new_base_refuses_a_timestamp_in_date_added(db: Database) -> None:
    card = _card()
    db.insert_card(card)

    with pytest.raises(sqlite3.IntegrityError, match="CHECK"), db.connect() as conn:
        conn.execute("UPDATE cards SET date_added = ? WHERE id = ?", (TIMESTAMP, card.id))

    assert _raw_date(db, card.id) == date.today().isoformat()


# Таблица cards в том виде, в каком её создавали до issue #82: без CHECK на date_added.
_PRE_CHECK_CARDS = """
CREATE TABLE cards (
    id                  INTEGER PRIMARY KEY,
    language            TEXT,
    word                TEXT NOT NULL,
    pronunciation       TEXT,
    translation         TEXT NOT NULL,
    image_query         TEXT,
    example             TEXT,
    example_translation TEXT,
    pos                 TEXT NOT NULL,
    forms               TEXT,
    level               TEXT,
    topic               TEXT,
    source              TEXT,
    image               TEXT,
    audio               TEXT,
    tags                TEXT,
    status              TEXT NOT NULL DEFAULT 'pending',
    date_added          TEXT NOT NULL,
    anki_note_id        INTEGER
);
"""


def test_existing_base_is_not_rebuilt_and_its_timestamps_still_read(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    try:
        conn.executescript(_PRE_CHECK_CARDS)
        conn.execute(
            "INSERT INTO cards (id, language, word, translation, pos, status, date_added) "
            "VALUES (1, 'nb', 'hus', 'дом', 'noun', 'pending', ?)",
            (TIMESTAMP,),
        )
        conn.commit()
    finally:
        conn.close()

    db = Database(path)

    with db.connect() as c:
        ddl = c.execute("SELECT sql FROM sqlite_master WHERE name = 'cards'").fetchone()["sql"]
    assert "GLOB" not in ddl  # CHECK только у новых баз, существующую таблицу не пересобираем
    assert _raw_date(db, 1) == TIMESTAMP  # и данные в ней не тронуты
    [card] = db.get_by_status(Status.PENDING)
    assert card.date_added == date(2026, 8, 17)
