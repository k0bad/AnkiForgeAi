"""Дозаполнение уже отправленных заметок из локальной базы: SQLite → Anki.

Запускается командой `ankiforgeai update` (issue #80).

`push` создаёт заметку один раз, `sync` ходит только в обратную сторону (Anki →
кэш). А enrich-команды намеренно не меняют статус — это дозаполнение полей, а не
движение по пайплайну, — так что всё, что они находят для карточки со статусом
pushed (формы, тема, транскрипция, пример), оседало в SQLite и в колоду не
доезжало. Здесь обратный путь, но осторожный: заметку могли поправить прямо в
Anki, а источник истины — Anki (CLAUDE.md, принцип 1).

Правила:
- поле пишется, только если в заметке оно пустое, а в базе — нет. Непустое поле
  не перезаписывается никогда, даже если расходится с базой;
- теги из Card.auto_tags() только дописываются (addTags) — ни один не снимается;
- тема, расходящаяся с базой (тег `topic::` или поле с source=topic), не
  исправляется, а попадает в отчёт: кто-то выбрал её в Anki сам. Тогда не
  трогается ни тег, ни пустое поле темы — иначе заметка получила бы две темы
  или поле, спорящее с тегом;
- аудио и картинка заливаются так же, как в push (deleteExisting=False), и в
  поле идёт имя, которое вернул Anki, а не запрошенное (CLAUDE.md, принцип 6).
  Нет файла на диске — поле остаётся пустым, а отсутствие попадает в отчёт;
- заметки, которых в Anki больше нет, только перечисляются: ни заметку, ни
  карточку это не трогает (исчезнувшими заметками занимается `sync`);
- статус карточек не меняется; на каждую обновлённую — одна запись audit_log.

Запросы к AnkiConnect идут кусками: notesInfo на CHUNK_SIZE заметок разом и
один multi на все записи этого куска. Файлы заливаются по одному на запрос, как
в push: тело такого запроса — сам файл, склеивание ничего не экономит.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from html import unescape
from pathlib import Path
from typing import Any

from ..config import Config
from ..db import Database
from ..log import get_logger
from ..models import Card, Status
from .connect import AnkiConnect, AnkiConnectError
from .notetype import card_to_anki_fields, field_sources

logger = get_logger(__name__)

CHUNK_SIZE = 100

# Пустое поле — ровно по правилу самого Anki (rslib, field_is_empty): по нему же
# решают условные блоки {{#Field}} в шаблоне. Поле, очищенное в редакторе, часто
# хранит `<br>` или `<div></div>`, и строгое `== ""` сочло бы его заполненным.
_EMPTY_FIELD_RE = re.compile(r"^(?:\s|</?(?:br|div) ?/?>)*$", re.IGNORECASE | re.DOTALL)

# source поля (NoteFieldDef.source) → атрибут Card с именем файла
_MEDIA_SOURCES = {"audio_html": "audio", "image_html": "image"}


def field_is_empty(value: str | None) -> bool:
    return value is None or bool(_EMPTY_FIELD_RE.match(value))


@dataclass
class MediaUpload:
    field: str
    kind: str  # "audio" | "image" — атрибут Card с именем файла
    file: str  # локальное имя (card.audio / card.image)
    stored: str | None = None  # имя, под которым файл лёг в Anki; None — не заливался


@dataclass
class NoteUpdate:
    """Что надо (или надо было бы при --dry-run) поменять в одной заметке."""

    card_id: int
    word: str
    note_id: int
    fields: dict[str, str] = field(default_factory=dict)  # имя поля → что в него пишется
    tags: list[str] = field(default_factory=list)
    media: list[MediaUpload] = field(default_factory=list)
    # {"field", "file", "kind": "audio" | "image"} — файла нет на диске, поле не пишется
    missing_media: list[dict[str, str]] = field(default_factory=list)
    topic_mismatch: dict[str, Any] | None = None
    errors: list[str] = field(default_factory=list)
    written: bool = False

    @property
    def has_changes(self) -> bool:
        return bool(self.fields or self.tags)

    def is_worth_reporting(self) -> bool:
        return bool(self.has_changes or self.missing_media or self.topic_mismatch or self.errors)

    def to_dict(self) -> dict[str, Any]:
        return {
            "card_id": self.card_id,
            "note_id": self.note_id,
            "word": self.word,
            "fields": list(self.fields),
            "tags": self.tags,
            "media": [{"field": m.field, "file": m.file, "stored": m.stored} for m in self.media],
            "missing_media": self.missing_media,
            "topic_mismatch": self.topic_mismatch,
            "errors": self.errors,
            "written": self.written,
        }


@dataclass
class UpdateReport:
    dry_run: bool
    checked: int = 0  # заметок, найденных в Anki и сверенных с базой
    notes: list[NoteUpdate] = field(default_factory=list)  # только те, о ком есть что сказать
    missing_notes: list[dict[str, Any]] = field(default_factory=list)

    def changed(self) -> list[NoteUpdate]:
        """Заметки, которые обновлены (а при --dry-run — были бы обновлены)."""
        if self.dry_run:
            return [n for n in self.notes if n.has_changes]
        return [n for n in self.notes if n.written]

    def counts(self) -> dict[str, int]:
        changed = self.changed()
        return {
            "checked": self.checked,
            "updated": len(changed),
            "fields": sum(len(n.fields) for n in changed),
            "tags": sum(len(n.tags) for n in changed),
            "media": sum(len(n.media) for n in changed),
            "missing_media": sum(len(n.missing_media) for n in self.notes),
            "topic_mismatch": sum(1 for n in self.notes if n.topic_mismatch),
            "missing_notes": len(self.missing_notes),
            "failed": sum(1 for n in self.notes if n.errors),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "summary": self.counts(),
            "notes": [n.to_dict() for n in self.notes],
            "missing_notes": self.missing_notes,
        }


def _media_path(cfg: Config, attr: str, filename: str) -> Path:
    directory = cfg.paths.audio_dir if attr == "audio" else cfg.paths.images_dir
    return directory / filename


def _topic_mismatch(
    card: Card,
    note_fields: dict[str, str],
    note_tags: list[str],
    topic_fields: list[str],
    cfg: Config,
) -> dict[str, Any] | None:
    """Тема в заметке, которая расходится с базой, или None.

    Сравнивать есть с чем, только когда тема есть в базе: заметка с темой при
    пустой карточке — не расхождение, базе просто нечего предложить."""
    if not card.topic:
        return None
    prefix = f"{cfg.tags.topic_prefix}::".lower()
    card_tag = f"{cfg.tags.topic_prefix}::{card.topic}".lower()
    anki_tags = [t for t in note_tags if t.lower().startswith(prefix)]
    tag_differs = bool(anki_tags) and card_tag not in {t.lower() for t in anki_tags}

    anki_field: str | None = None
    for name in topic_fields:
        value = note_fields.get(name)
        if not field_is_empty(value) and unescape(value or "").strip() != card.topic:
            anki_field = unescape(value or "").strip()
            break

    if not tag_differs and anki_field is None:
        return None
    return {"card": card.topic, "anki_tags": anki_tags, "anki_field": anki_field}


def plan_note_update(card: Card, info: dict[str, Any], cfg: Config) -> NoteUpdate:
    """Сверить карточку с её заметкой (ответ notesInfo) и решить, что дописать.

    Ничего не пишет. Значения медиаполей здесь — с локальным именем файла;
    настоящее имя в Anki известно только после заливки (см. _upload_media).
    """
    assert card.id is not None and card.anki_note_id is not None
    update = NoteUpdate(card_id=card.id, word=card.word, note_id=card.anki_note_id)

    raw_fields = info.get("fields") or {}
    note_fields = {name: (entry or {}).get("value", "") for name, entry in raw_fields.items()}
    note_tags = list(info.get("tags") or [])
    sources = field_sources()
    topic_fields = [name for name, source in sources.items() if source == "topic"]

    update.topic_mismatch = _topic_mismatch(card, note_fields, note_tags, topic_fields, cfg)

    for name, value in card_to_anki_fields(card).items():
        # Поля, которого нет у заметки (другой Note Type, поле переименовали в
        # Anki), — не наше дело: updateNoteFields его всё равно бы проигнорировал.
        if name not in note_fields or field_is_empty(value):
            continue
        if not field_is_empty(note_fields[name]):
            continue
        source = sources.get(name, "")
        if update.topic_mismatch and source == "topic":
            continue
        attr = _MEDIA_SOURCES.get(source)
        if attr is not None:
            filename = getattr(card, attr)
            if not _media_path(cfg, attr, filename).exists():
                update.missing_media.append({"field": name, "file": filename, "kind": attr})
                continue
            update.media.append(MediaUpload(field=name, kind=attr, file=filename))
        update.fields[name] = value

    have = {t.lower() for t in note_tags}
    topic_tag = f"{cfg.tags.topic_prefix}::{card.topic}".lower() if card.topic else None
    for tag in card.auto_tags(cfg.tags):
        key = tag.lower()
        if key in have:
            continue
        if update.topic_mismatch and key == topic_tag:
            continue
        update.tags.append(tag)
        have.add(key)
    return update


async def _upload_media(card: Card, update: NoteUpdate, anki: AnkiConnect, cfg: Config) -> None:
    """Залить файлы для медиаполей и подставить в поле имя, которое вернул Anki.

    collection.media — одна папка на всю коллекцию, и `{id}_nb.mp3` может быть
    занято файлом соседней базы: тогда наш ляжет под другим именем, и сослаться
    надо на него (как в push_approved). Не залился — поле не пишется вовсе:
    ссылка на файл, которого в Anki нет, хуже пустого поля."""
    for media in update.media:
        path = _media_path(cfg, media.kind, media.file)
        try:
            # delete_existing по умолчанию False: чужой файл с тем же именем цел
            media.stored = await anki.store_media(media.file, path)
        except AnkiConnectError as e:
            update.errors.append(f"{media.field}: {e}")
            update.fields.pop(media.field, None)
            continue
        renamed = card.model_copy(update={media.kind: media.stored})
        update.fields[media.field] = card_to_anki_fields(renamed)[media.field]
    update.media = [m for m in update.media if m.stored is not None]


async def _write_chunk(
    pairs: list[tuple[Card, NoteUpdate]], db: Database, anki: AnkiConnect, cfg: Config
) -> None:
    """Залить медиа и записать поля/теги одного куска одним multi-запросом."""
    for card, update in pairs:
        if update.media:
            await _upload_media(card, update, anki, cfg)

    actions: list[tuple[str, dict[str, Any]]] = []
    owners: list[NoteUpdate] = []
    for _, update in pairs:
        if update.fields:
            actions.append(
                ("updateNoteFields", {"note": {"id": update.note_id, "fields": update.fields}})
            )
            owners.append(update)
        if update.tags:
            # addTags только дописывает; теги — одной строкой через пробел, как
            # их и хранит Anki
            actions.append(("addTags", {"notes": [update.note_id], "tags": " ".join(update.tags)}))
            owners.append(update)
    if not actions:
        return

    results = await anki.multi(actions)
    # В отчёте и audit_log остаётся только то, что действительно легло: не
    # записались поля — не считаем и их, и залитые под них файлы (на них ничто
    # не ссылается); не легли теги — не считаем теги.
    for (action, _), update, (_, error) in zip(actions, owners, results, strict=True):
        if error is None:
            continue
        update.errors.append(f"{action}: {error}")
        if action == "updateNoteFields":
            update.fields = {}
            update.media = []
        else:
            update.tags = []

    for _, update in pairs:
        if update.errors:
            logger.warning(
                "anki_update.failed",
                card_id=update.card_id,
                note_id=update.note_id,
                errors=update.errors,
            )
        if not update.has_changes:
            continue
        update.written = True
        details = {
            "note_id": update.note_id,
            "fields": list(update.fields),
            "tags": update.tags,
            "media": [m.stored for m in update.media],
        }
        db.log_action("anki_update", card_id=update.card_id, details=details)
        logger.info("anki_update", card_id=update.card_id, **details)


def _targets(db: Database, cfg: Config) -> list[Card]:
    cards = [c for c in db.get_by_status(Status.PUSHED, cfg.language) if c.anki_note_id]
    cards.sort(key=lambda c: c.id or 0)
    return cards


async def update_pushed_notes(
    db: Database,
    anki: AnkiConnect,
    cfg: Config,
    *,
    dry_run: bool = False,
    limit: int = 0,
    chunk_size: int = CHUNK_SIZE,
) -> UpdateReport:
    """Дописать в заметки Anki то, что появилось в базе после push.

    Карточки — pushed с заполненным anki_note_id, только активного языка
    (cfg.language). limit — не больше N заметок с изменениями (0 — без
    ограничения): счёт идёт по тем, что действительно меняются, а не по
    просмотренным, иначе пробный прогон на уже приведённой в порядок колоде не
    показал бы ничего.
    """
    report = UpdateReport(dry_run=dry_run)
    cards = _targets(db, cfg)
    logger.info("anki_update.start", count=len(cards), dry_run=dry_run, limit=limit)

    planned = 0
    for start in range(0, len(cards), chunk_size):
        if limit and planned >= limit:
            break
        chunk = cards[start : start + chunk_size]
        infos = await anki.notes_info([c.anki_note_id for c in chunk if c.anki_note_id])
        by_id = {
            int(info["noteId"]): info for info in infos if info and info.get("noteId") is not None
        }

        pairs: list[tuple[Card, NoteUpdate]] = []
        for card in chunk:
            if limit and planned >= limit:
                break
            assert card.anki_note_id is not None
            info = by_id.get(card.anki_note_id)
            if info is None:
                report.missing_notes.append(
                    {"card_id": card.id, "note_id": card.anki_note_id, "word": card.word}
                )
                logger.warning(
                    "anki_update.note_missing", card_id=card.id, note_id=card.anki_note_id
                )
                continue
            report.checked += 1
            update = plan_note_update(card, info, cfg)
            if update.has_changes:
                planned += 1
                pairs.append((card, update))
            if update.is_worth_reporting():
                report.notes.append(update)

        if pairs and not dry_run:
            await _write_chunk(pairs, db, anki, cfg)

    logger.info("anki_update.done", dry_run=dry_run, **report.counts())
    return report
