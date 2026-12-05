"""Полная синхронизация кэша заметок из Anki в локальную SQLite.

Запускается командой `ankiforgeai sync`.
Не источник истины — только для быстрой дедупликации.

Дополнительно ловит заметки, удалённые прямо в Anki (не через `ankiforgeai
delete`): если note_id, который раньше был в anki_cache и совпадает с чьей-то
cards.anki_note_id, пропадает из свежего findNotes() и Anki его больше не знает
вовсе — карточка считается удалённой, и её номер освобождается для
переиспользования (см. pipeline.delete_card_record). Заметки, которые просто
ушли из обходимых колод (сменился deck_name, убрали правило deck_rules), не
трогаются; остальные ложные срабатывания гасит _MASS_DELETE_GUARD_RATIO — см.
_handle_vanished_notes.
"""

from __future__ import annotations

from ..config import Config, resolve_anki_profile
from ..db import Database
from ..log import get_logger
from ..pipeline import delete_card_record
from .connect import AnkiConnect, search_decks

logger = get_logger(__name__)

BATCH_SIZE = 200

# Guard срабатывает, только если пропало ХОТЯ БЫ _MASS_DELETE_MIN_COUNT
# привязанных заметок И это больше _MASS_DELETE_GUARD_RATIO от всех карточек
# с anki_note_id — порог по количеству нужен отдельно от доли, иначе при 1-2
# отслеживаемых карточках обычное единичное удаление (100% от такой мелкой
# базы) само выглядело бы как "массовое" и блокировалось бы ложно.
_MASS_DELETE_GUARD_RATIO = 0.5
_MASS_DELETE_MIN_COUNT = 3


async def sync_anki_to_cache(db: Database, anki: AnkiConnect, cfg: Config) -> int:
    """Скачать в anki_cache все заметки из колод активного языка. Вернуть количество.

    Колоды — колода профиля и колоды правил anki.deck_rules (AnkiConfig.decks): без
    них sync не видел бы карточек, разложенных правилами по другим колодам, — ни для
    дедупликации, ни для обнаружения удалённых. Заметка из подколоды приходит и по
    родительской колоде (`deck:Norsk` матчит `Norsk::Læreboka`), считается один раз.
    """
    decks = resolve_anki_profile(cfg).decks(cfg.language)
    logger.info("anki_sync.start", decks=decks)

    # Фильтр по языку (issue #63) — иначе кэш других языков виделся бы здесь как
    # "исчезнувший" на каждом sync: fresh_note_ids ограничен колодами этого языка,
    # а без фильтра previous_note_ids тянет ноуты вообще всех языков.
    previous_note_ids = {note_id for note_id, _ in db.all_anki_words(cfg.language)}
    note_ids = await search_decks(anki.find_notes, decks)
    fresh_note_ids = set(note_ids)

    total = 0
    for start in range(0, len(note_ids), BATCH_SIZE):
        chunk = note_ids[start : start + BATCH_SIZE]
        infos = await anki.notes_info(chunk)
        for info in infos:
            note_id = info.get("noteId")
            if note_id is None:
                logger.warning("anki_sync.note_missing_id", info=info)
                continue
            raw_fields = info.get("fields", {})
            fields = {name: entry.get("value", "") for name, entry in raw_fields.items()}
            word = fields.get("Word", "").strip()
            tags = info.get("tags", []) or []
            db.upsert_anki_note(
                note_id=int(note_id),
                language=cfg.language,
                word=word,
                fields=fields,
                tags=list(tags),
            )
            total += 1

    await _handle_vanished_notes(
        previous_note_ids - fresh_note_ids, db, anki, language=cfg.language
    )

    logger.info("anki_sync.done", decks=decks, count=total)
    return total


async def _handle_vanished_notes(
    vanished: set[int], db: Database, anki: AnkiConnect, language: str
) -> None:
    """note_id, которые раньше были в кэше и пропали из свежего findNotes().

    Кэш для них чистится всегда. Если пропавший note_id привязан к одной из
    наших карточек (cards.anki_note_id) — это, вероятно, значит, что заметку
    удалили прямо в Anki; карточка удаляется локально и её номер освобождается,
    если это не выглядит как массовая (скорее всего ложная) волна удалений.

    «Пропала из поиска» ещё не значит «удалена»: заметка могла уйти из колод,
    которые обходит sync, — правило anki.deck_rules убрали или переименовали
    колоду, карточку перенесли в Anki руками. Поэтому привязанные note_id сперва
    сверяются с самой Anki (notesInfo отдаёт пустой объект на несуществующую
    заметку), и удаляются только те, которых там действительно нет. Без этого
    удалённое правило с колодой в пару сотен карточек проходило бы под порогом
    массового удаления и стирало их локально.
    """
    if not vanished:
        return

    for note_id in vanished:
        db.purge_anki_cache([note_id])

    linked = {nid: card for nid in vanished if (card := db.get_by_anki_note_id(nid)) is not None}
    if not linked:
        return

    still_in_anki: set[int] = set()
    linked_ids = list(linked)
    for start in range(0, len(linked_ids), BATCH_SIZE):
        infos = await anki.notes_info(linked_ids[start : start + BATCH_SIZE])
        still_in_anki.update(int(i["noteId"]) for i in infos if i.get("noteId") is not None)
    for note_id in still_in_anki & linked.keys():
        logger.info(
            "anki_sync.note_outside_synced_decks", card_id=linked[note_id].id, note_id=note_id
        )
    linked_cards = [card for nid, card in linked.items() if nid not in still_in_anki]
    if not linked_cards:
        return

    # language=... (issue #63): без фильтра по языку массовое удаление ноутов
    # ОДНОГО языка размывается знаменателем по всем языкам в базе — guard может
    # не сработать, когда как раз должен (см. count_cards_with_anki_note_id).
    total_tracked = db.count_cards_with_anki_note_id(language)
    if (
        len(linked_cards) >= _MASS_DELETE_MIN_COUNT
        and total_tracked
        and len(linked_cards) > total_tracked * _MASS_DELETE_GUARD_RATIO
    ):
        logger.warning(
            "anki_sync.mass_deletion_guard",
            vanished_linked=len(linked_cards),
            total_tracked=total_tracked,
            hint="возможно открыт другой профиль Anki или удалена колода целиком — "
            "карточки НЕ удалены локально",
        )
        return

    for card in linked_cards:
        logger.info("anki_sync.note_deleted_in_anki", card_id=card.id, word=card.word)
        delete_card_record(db, card, action="delete_detected_in_anki")
