"""Повторы, уже сидящие в базе (issue #86): одно слово — несколько карточек.

`dedupe.check_card` работает только на входе ingest. Всё, что пришло мимо него
(слияние двух баз, прямой импорт, заметка из Anki, подхваченная `sync`), остаётся
в базе незамеченным. Здесь база сверяется сама с собой — только чтение: ничего не
сливается, не удаляется и не меняет статус, решает человек.

Правила:
- слова нормализуются тем же `dedupe._normalize` с `lemma_prefixes` профиля
  языка карточки: «ei/en seng» и «seng» встречаются, регистр не важен;
- группируем внутри одного языка — `en` и `nb` друг другу не мешают;
- карточки со статусом skipped не участвуют;
- группа — «merge» (кандидат на слияние), если у каких-то двух её карточек
  переводы совпадают после нормализации (регистр, пробелы, конечная пунктуация)
  или имеют общее значение при делении по `,`/`;`; иначе — «homonym». Fuzzy-
  сравнения нет: перевод «дом» и «домик» — разные.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass, field
from functools import cache
from itertools import combinations
from typing import Literal

from .config import get_language
from .dedupe import _normalize
from .models import Card, Status

Kind = Literal["merge", "homonym"]

_TRAILING_PUNCT = " .,;:!?…"
_MEANING_SPLIT = re.compile(r"[,;]")


@cache
def _profile_prefixes(language: str) -> tuple[str, ...]:
    return tuple(get_language(language).lemma_prefixes)


def normalize_translation(text: str) -> str:
    """lower + схлопнуть пробелы + срезать конечную пунктуацию."""
    return " ".join(text.lower().split()).rstrip(_TRAILING_PUNCT)


def _meanings(text: str) -> set[str]:
    parts = (normalize_translation(p) for p in _MEANING_SPLIT.split(text))
    return {p for p in parts if p}


def translations_match(a: str, b: str) -> bool:
    """Переводы совпадают целиком или делят хотя бы одно значение (`,`/`;`)."""
    if normalize_translation(a) == normalize_translation(b):
        return True
    return bool(_meanings(a) & _meanings(b))


@dataclass
class DuplicateGroup:
    language: str
    word: str  # нормализованное слово, по которому сошлись
    kind: Kind
    cards: list[Card] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "language": self.language,
            "word": self.word,
            "kind": self.kind,
            "cards": [
                {
                    "id": c.id,
                    "word": c.word,
                    "translation": c.translation,
                    "topic": c.topic,
                    "status": c.status.value,
                    "source": c.source,
                    "anki_note_id": c.anki_note_id,
                }
                for c in self.cards
            ],
        }


def classify(cards: list[Card]) -> Kind:
    for a, b in combinations(cards, 2):
        if translations_match(a.translation, b.translation):
            return "merge"
    return "homonym"


def _by_id(card: Card) -> int:
    return card.id if card.id is not None else 0


def find_duplicates(
    cards: Iterable[Card],
    prefixes_for: Callable[[str], Collection[str]] = _profile_prefixes,
) -> list[DuplicateGroup]:
    """Сгруппировать карточки с одним словом внутри языка; одиночные отбросить.

    Порядок стабилен: по языку, затем по слову; карточки в группе — по id.
    """
    buckets: dict[tuple[str, str], list[Card]] = defaultdict(list)
    for card in cards:
        if card.status == Status.SKIPPED:
            continue
        key = _normalize(card.word, prefixes_for(card.language))
        if key:
            buckets[(card.language, key)].append(card)

    groups: list[DuplicateGroup] = []
    for (language, word), members in sorted(buckets.items()):
        if len(members) < 2:
            continue
        members = sorted(members, key=_by_id)
        groups.append(DuplicateGroup(language, word, classify(members), members))
    return groups


def summarize(groups: list[DuplicateGroup]) -> dict[str, int]:
    return {
        "words": len(groups),
        "cards": sum(len(g.cards) for g in groups),
        "merge": sum(1 for g in groups if g.kind == "merge"),
        "homonym": sum(1 for g in groups if g.kind == "homonym"),
    }
