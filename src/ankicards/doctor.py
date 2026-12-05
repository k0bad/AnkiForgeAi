"""Consistency check ("doctor"): сверяет включённые enrichment-тумблеры
конфига с фактически заполненными полями карточки.

Смотрит только на конечное состояние в SQLite, а не на логи (см. log.py /
run_id-трассировку из #8) — поэтому не может быть обмануто вызывающим
(человеком, скриптом или AI-агентом), который пропустил стадию pipeline, не
оставив следа. См. issue #9.

Проверяются только карточки со status in (approved, pushed) — pending/review
ещё не прошли pipeline целиком, пустые поля там ожидаемы и не являются багом.
Исключение — find_malformed_dates: кривая date_added — порча строки, а не
незавершённый enrichment, и ломает чтение карточек любого статуса (issue #82).
"""

from __future__ import annotations

from datetime import datetime

from .config import Config
from .db import Database
from .enrich.grammar import _INFLECTED_POS
from .models import Card, Inconsistency, Status

# (тумблер cfg.enrich.<toggle>, поле card.<field>) — 1:1 соответствие полям Card,
# которые заполняет enrich/*.py при включённом тумблере. grammar сюда не входит:
# forms заполняются только для _INFLECTED_POS (см. enrich/grammar.py), у остальных
# частей речи forms=None — это корректное состояние, а не незавершённый enrichment.
_ENRICH_CHECKS: tuple[tuple[str, str], ...] = (
    ("examples", "example"),
    ("pronunciation", "pronunciation"),
)

_CHECKED_STATUSES = (Status.APPROVED, Status.PUSHED)


def find_inconsistencies(cards: list[Card], cfg: Config) -> list[Inconsistency]:
    """Найти карточки, где включённый тумблер enrichment не оставил следа в данных."""
    problems: list[Inconsistency] = []
    for card in cards:
        if card.status not in _CHECKED_STATUSES:
            continue
        problems.extend(_check_card(card, cfg))
    return problems


def _check_card(card: Card, cfg: Config) -> list[Inconsistency]:
    # _CHECKED_STATUSES (approved/pushed) — карточка уже прошла insert_card(), id есть.
    assert card.id is not None
    problems: list[Inconsistency] = []

    if cfg.enrich.grammar and card.pos in _INFLECTED_POS and not card.forms:
        problems.append(
            Inconsistency(
                card_id=card.id,
                word=card.word,
                check="enrich.grammar",
                reason=(
                    f"enrich.grammar=true, pos={card.pos.value!r} требует forms, "
                    "но card.forms пусто"
                ),
            )
        )

    for toggle_name, field_name in _ENRICH_CHECKS:
        if not getattr(cfg.enrich, toggle_name) or getattr(card, field_name):
            continue
        problems.append(
            Inconsistency(
                card_id=card.id,
                word=card.word,
                check=f"enrich.{toggle_name}",
                reason=f"enrich.{toggle_name}=true, но card.{field_name} пусто",
            )
        )

    if cfg.images.enabled and card.pos.value in cfg.images.only_for_pos and not card.image:
        problems.append(
            Inconsistency(
                card_id=card.id,
                word=card.word,
                check="images.enabled",
                reason=(
                    f"images.enabled=true и pos={card.pos.value!r} в images.only_for_pos, "
                    "но card.image пусто"
                ),
            )
        )

    if card.status == Status.PUSHED and card.anki_note_id is None:
        problems.append(
            Inconsistency(
                card_id=card.id,
                word=card.word,
                check="anki_note_id",
                reason="status=pushed, но anki_note_id пусто",
            )
        )

    return problems


def find_malformed_dates(db: Database, language: str | None = None) -> list[Inconsistency]:
    """Карточки любого статуса, где cards.date_added — не YYYY-MM-DD (issue #82).

    Метку времени `2026-08-17T19:10:51+00:00` чтение уже переживает, но такая строка
    всё равно порча: новая база её не приняла бы (CHECK в db.SCHEMA), а настоящий
    мусор роняет get_by_status целиком. В reason — готовый UPDATE, когда из значения
    дату ещё можно извлечь.
    """
    problems: list[Inconsistency] = []
    for card_id, word, raw in db.cards_with_malformed_date_added(language):
        try:
            fixed = datetime.fromisoformat(raw).date().isoformat()
        except (TypeError, ValueError):
            fix = (
                "не разбирается вовсе — карточка не читается; поставь дату руками: "
                f"UPDATE cards SET date_added = 'YYYY-MM-DD' WHERE id = {card_id}"
            )
        else:
            fix = f"исправить: UPDATE cards SET date_added = '{fixed}' WHERE id = {card_id}"
        problems.append(
            Inconsistency(
                card_id=card_id,
                word=word,
                check="date_added",
                reason=f"date_added={raw!r} — не YYYY-MM-DD; {fix}",
            )
        )
    return problems


def count_images_skipped_not_noun(cards: list[Card], cfg: Config) -> int:
    """Карточки без картинки, у которых это ожидаемо: pos не входит в
    images.only_for_pos, значит картинка и не должна была появиться (issue #54).

    Намеренно не Inconsistency — это не расхождение, а справочное число для
    вывода CLI-команды doctor, чтобы отличать "нормально, не тот POS" от
    check="images.enabled" выше (провайдер не нашёл — уже флагуется как проблема).
    """
    if not cfg.images.enabled:
        return 0
    return sum(
        1
        for card in cards
        if card.status in _CHECKED_STATUSES
        and card.pos.value not in cfg.images.only_for_pos
        and not card.image
    )


def count_images_found(cards: list[Card], cfg: Config) -> int:
    """Карточки нужного pos (images.only_for_pos) с уже скачанной картинкой (issue #73).

    Справочное число для вывода doctor — сколько картинок реально нашлось,
    а не только сколько не нашлось (count_images_skipped_not_noun / check="images.enabled").
    """
    if not cfg.images.enabled:
        return 0
    return sum(
        1
        for card in cards
        if card.status in _CHECKED_STATUSES
        and card.pos.value in cfg.images.only_for_pos
        and card.image
    )


def count_images_failed_no_result(cards: list[Card], cfg: Config) -> int:
    """Карточки нужного pos, для которых провайдер картинку не нашёл (issue #73).

    То же множество карточек, что даёт check="images.enabled" в find_inconsistencies —
    отдельная функция просто даёт это число без похода за полным списком Inconsistency,
    для сводки в CLI-команде doctor.
    """
    if not cfg.images.enabled:
        return 0
    return sum(
        1
        for card in cards
        if card.status in _CHECKED_STATUSES
        and card.pos.value in cfg.images.only_for_pos
        and not card.image
    )
