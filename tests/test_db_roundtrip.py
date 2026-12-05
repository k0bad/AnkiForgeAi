"""Круговорот Card → SQLite → Card (issue #81).

Каждое поле модели заполняется непустым значением, отличным от его дефолта, и обязано
вернуться из базы тем же. Список полей берётся из Card.model_fields, а не пишется
руками: поле, добавленное в Card, попадает под тест само, и тест падает, пока
insert_card / update_card / _row_to_card его не сохраняют. Именно так трижды
терялись pos, topic и image_query — их дописывает поздняя стадия, а UPDATE про них
не знал.
"""

from __future__ import annotations

import types
import typing
from datetime import date
from enum import Enum
from pathlib import Path

import pytest

from ankicards.db import Database
from ankicards.models import Card

# Поля, которые update_card не переписывает намеренно — они фиксируются при создании
# карточки (см. db._IMMUTABLE_ON_UPDATE):
#   id         — ключ WHERE, а не данные;
#   language   — по нему разведены dedupe/review/push (issue #63) и суффикс аудиофайла;
#   source     — происхождение карточки, а не её состояние;
#   date_added — дата создания, по ней сортирует get_by_status.
# Для них тест проверяет обратное: UPDATE их НЕ тронул.
IMMUTABLE_ON_UPDATE = frozenset({"id", "language", "source", "date_added"})


@pytest.fixture
def db(tmp_path: Path) -> Database:
    return Database(tmp_path / "cards.db")


def _default(name: str) -> object:
    field = Card.model_fields[name]
    return None if field.is_required() else field.get_default(call_default_factory=True)


def _sample(name: str, annotation: object, variant: int) -> object:
    """Непустое значение поля `name`; разные variant дают разные значения."""
    if typing.get_origin(annotation) in (typing.Union, types.UnionType):
        (inner,) = [a for a in typing.get_args(annotation) if a is not type(None)]
        return _sample(name, inner, variant)
    if typing.get_origin(annotation) is list:
        return [f"{name}::{variant}::a", f"{name}::{variant}::b"]
    if annotation is dict or typing.get_origin(annotation) is dict:
        return {"key": f"{name} {variant}", "nested": {"list": [variant, "æøå"]}}
    if isinstance(annotation, type) and issubclass(annotation, Enum):
        candidates = [m for m in annotation if m != _default(name)]
        return candidates[(variant + 1) % len(candidates)]
    if annotation is bool:
        return not _default(name)
    if annotation is int:
        return 1_700_000_000_000 + variant
    if annotation is float:
        return 1.5 + variant
    if annotation is str:
        return f"{name} {variant} — æøå"
    if annotation is date:
        return date(2001, 2, 3 + variant)
    raise TypeError(
        f"Card.{name}: {annotation!r} — тест не умеет придумать значение для этого типа, "
        "добавь его в _sample()"
    )


def _filled_card(variant: int = 1) -> Card:
    """Card, где каждое поле заполнено и отличается от своего дефолта."""
    values = {
        name: _sample(name, field.annotation, variant) for name, field in Card.model_fields.items()
    }
    card = Card(**values)
    for name in Card.model_fields:
        value = getattr(card, name)
        assert value not in (None, "", [], {}), f"Card.{name} осталось пустым"
        assert value != _default(name), f"Card.{name} совпадает с дефолтом: {value!r}"
    return card


def _minimal_card() -> Card:
    """Card только с обязательными полями — остальное по дефолту."""
    return Card(
        **{
            name: _sample(name, field.annotation, variant=0)
            for name, field in Card.model_fields.items()
            if field.is_required()
        }
    )


def _mismatches(actual: Card, expected: Card, fields: typing.Iterable[str]) -> list[str]:
    return [
        f"{name}: из базы {getattr(actual, name)!r}, ожидалось {getattr(expected, name)!r}"
        for name in fields
        if getattr(actual, name) != getattr(expected, name)
    ]


def test_insert_card_round_trips_every_field(db: Database) -> None:
    card = _filled_card()
    expected = card.model_copy(deep=True)

    db.insert_card(card)
    assert card.id is not None
    expected.id = card.id  # insert_card выделяет номер сам, присланный не сохраняет

    stored = db.get_by_id(card.id)

    assert stored is not None
    assert _mismatches(stored, expected, Card.model_fields) == []


def test_update_card_round_trips_every_mutable_field(db: Database) -> None:
    original = _minimal_card()
    db.insert_card(original)
    assert original.id is not None

    updated = _filled_card()
    updated.id = original.id
    # Иначе совпадение «из базы == ожидалось» ничего бы не доказывало: значение
    # могло просто остаться от INSERT.
    same = [
        n for n in Card.model_fields if n != "id" and getattr(updated, n) == getattr(original, n)
    ]
    assert same == [], f"обновление не отличается от исходной карточки в полях {same}"

    db.update_card(updated)
    stored = db.get_by_id(original.id)

    assert stored is not None
    mutable = [n for n in Card.model_fields if n not in IMMUTABLE_ON_UPDATE]
    assert _mismatches(stored, updated, mutable) == []
    assert _mismatches(stored, original, sorted(IMMUTABLE_ON_UPDATE)) == []


def test_every_immutable_field_exists_on_card() -> None:
    """Опечатка в IMMUTABLE_ON_UPDATE молча вывела бы поле из-под проверки выше."""
    assert set(Card.model_fields) >= IMMUTABLE_ON_UPDATE
