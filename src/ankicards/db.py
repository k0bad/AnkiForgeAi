"""SQLite layer: staging кандидатов, audit log, кэш заметок Anki.

Три основные таблицы:
- cards         — все карточки (pending / review / approved / pushed / ...)
- audit_log     — каждое действие (create / merge / skip / push / ...)
- anki_cache    — снимок заметок из Anki (для быстрой дедупликации)

Все операции выполняются в транзакциях через контекстный менеджер.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime
from enum import Enum
from pathlib import Path

import structlog

from .log import get_logger
from .models import Card, Status

logger = get_logger(__name__)


class IdMigrationRequiredError(RuntimeError):
    """cards.id всё ещё TEXT (старые UUID) — нужно запустить `ankiforgeai migrate-ids`
    перед тем, как эта версия сможет работать с базой (см. migrate_ids.py)."""


class DatabaseNotFoundError(FileNotFoundError):
    """Файла базы нет, а открыть её попросили без создания (Database(..., create=False))."""

    def __init__(self, path: Path) -> None:
        super().__init__(f"база не найдена: {path}")
        self.path = path


class CorruptCardError(ValueError):
    """Строку cards нельзя превратить в Card (issue #82).

    Сообщение называет id карточки и плохое значение: голый ValueError из
    date.fromisoformat не говорил ни того, ни другого, а падала на нём не одна
    карточка, а вся выборка get_by_status — и с ней stats/doctor/review/push.
    """


# Ровно YYYY-MM-DD — то, что пишет _column_value и ждёт _row_to_card. Тот же шаблон
# стоит в CHECK у cards.date_added и в doctor (Database.cards_with_malformed_date_added).
_DATE_GLOB = "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]"

# CHECK на date_added (issue #82) появляется только у новых баз: CREATE TABLE IF NOT
# EXISTS существующую таблицу не трогает, а пересобирать её ради ограничения
# незачем — плохие строки там находит `doctor`, а _row_to_card читает метку
# времени снисходительно.
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS cards (
    id                  INTEGER PRIMARY KEY,
    language            TEXT,           -- код языкового профиля (issue #63), см. Database._migrate
    word                TEXT NOT NULL,
    pronunciation       TEXT,
    translation         TEXT NOT NULL,
    image_query         TEXT,           -- англ. gloss для поиска картинок (issue #10)
    example             TEXT,
    example_translation TEXT,
    pos                 TEXT NOT NULL,
    forms               TEXT,           -- JSON
    level               TEXT,
    topic               TEXT,
    source              TEXT,
    image               TEXT,
    audio               TEXT,
    tags                TEXT,           -- JSON list
    status              TEXT NOT NULL DEFAULT 'pending',
    date_added          TEXT NOT NULL CHECK (date_added GLOB '{_DATE_GLOB}'),
    anki_note_id        INTEGER
);
CREATE INDEX IF NOT EXISTS idx_cards_word     ON cards(word);
CREATE INDEX IF NOT EXISTS idx_cards_status   ON cards(status);
CREATE INDEX IF NOT EXISTS idx_cards_topic    ON cards(topic);
-- idx_cards_language НЕ здесь: на БД до issue #63 колонка cards.language ещё не
-- существует на момент этого executescript (её добавляет ALTER TABLE в _migrate(),
-- который выполняется позже) — индекс создаётся там же, уже после ALTER.

CREATE TABLE IF NOT EXISTS audit_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp   TEXT NOT NULL,
    action      TEXT NOT NULL,          -- create / merge / skip / push / sync / ...
    card_id     INTEGER,
    details     TEXT,                   -- JSON
    run_id      TEXT                    -- одна CLI-команда = один run_id (см. log.bound_run)
);
CREATE INDEX IF NOT EXISTS idx_audit_card ON audit_log(card_id);
CREATE INDEX IF NOT EXISTS idx_audit_ts   ON audit_log(timestamp);

CREATE TABLE IF NOT EXISTS anki_cache (
    note_id     INTEGER PRIMARY KEY,
    language    TEXT,                   -- код языкового профиля (issue #63), см. Database._migrate
    word        TEXT NOT NULL,
    fields      TEXT NOT NULL,          -- JSON всех полей
    tags        TEXT,                   -- JSON list
    synced_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_anki_word ON anki_cache(word);
"""

# Колонки cards выводятся из модели, а не перечисляются руками (issue #81): рукописный
# список в UPDATE трижды отставал от Card — pos, topic, image_query (а до них tags)
# дописывает поздняя стадия, а не импортёр, и каждый раз значение жило в объекте до
# конца процесса, на диск не попадало, и обнаруживалось это неделями позже. Теперь
# поле, добавленное в Card, пишется само; если колонки под него нет, INSERT упадёт
# сразу и громко, а не потеряет данные молча.
_CARD_COLUMNS: tuple[str, ...] = tuple(Card.model_fields)

# Что update_card не переписывает — фиксируется при создании карточки, и объект в
# памяти не вправе это менять:
#   id         — ключ WHERE, а не данные;
#   language   — по нему разведены dedupe, review и push (issue #63), из него же
#                суффикс имени аудиофайла: другой язык — это другая карточка;
#   source     — откуда карточка пришла: происхождение, а не состояние;
#   date_added — когда она создана; по нему сортирует get_by_status.
# Всё остальное, включая word/level/anki_note_id, update_card сохраняет как есть.
_IMMUTABLE_ON_UPDATE: frozenset[str] = frozenset({"id", "language", "source", "date_added"})
_UPDATE_COLUMNS: tuple[str, ...] = tuple(c for c in _CARD_COLUMNS if c not in _IMMUTABLE_ON_UPDATE)

_INSERT_SQL = (
    f"INSERT INTO cards ({', '.join(_CARD_COLUMNS)}) "
    f"VALUES ({', '.join('?' for _ in _CARD_COLUMNS)})"
)
_UPDATE_SQL = f"UPDATE cards SET {', '.join(f'{c} = ?' for c in _UPDATE_COLUMNS)} WHERE id = ?"


class Database:
    """Тонкая обёртка над sqlite3 с явными транзакциями."""

    def __init__(self, path: Path, default_language: str = "nb", *, create: bool = True) -> None:
        """create=False — только открыть существующую базу, а при её отсутствии
        поднять DatabaseNotFoundError, ничего не создав на диске (ни файла, ни
        каталога). Так открывают базу CLI-команды кроме init/setup (issue #83):
        молча созданная пустая база по неверному пути выглядит как «0 карточек»."""
        if not create and not path.exists():
            raise DatabaseNotFoundError(path)
        self.path = path
        self.default_language = default_language
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _init_schema(self) -> None:
        with self.connect() as conn:
            conn.executescript(SCHEMA)
            self._migrate(conn)

    def _migrate(self, conn: sqlite3.Connection) -> None:
        """Догнать схему существующих БД, созданных до текущей версии SCHEMA."""
        card_info = {row["name"]: row for row in conn.execute("PRAGMA table_info(cards)")}
        id_col = card_info.get("id")
        if id_col is not None and str(id_col["type"]).upper() == "TEXT":
            raise IdMigrationRequiredError(
                "cards.id ещё TEXT (старые UUID-идентификаторы) — запусти "
                "`ankiforgeai migrate-ids`, чтобы перенумеровать карточки в "
                "последовательные целые числа, и повтори команду."
            )

        cols = {row["name"] for row in conn.execute("PRAGMA table_info(audit_log)")}
        if "run_id" not in cols:
            conn.execute("ALTER TABLE audit_log ADD COLUMN run_id TEXT")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_run ON audit_log(run_id)")

        if "image_query" not in card_info:
            conn.execute("ALTER TABLE cards ADD COLUMN image_query TEXT")

        # language (issue #63) — бэкафилл на карточках, созданных до мультиязычности:
        # лучшая доступная догадка — язык, активный на момент первого запуска после
        # апгрейда (self.default_language). Если пользователь раньше вручную переключал
        # language: в config.yaml между прогонами, старые карточки другого языка будут
        # помечены неверно — restore невозможен, поэтому логируем факт бэкафилла, а не
        # тихо молчим (см. план issue #63).
        if "language" not in card_info:
            conn.execute("ALTER TABLE cards ADD COLUMN language TEXT")
        cur = conn.execute(
            "UPDATE cards SET language = ? WHERE language IS NULL", (self.default_language,)
        )
        if cur.rowcount:
            logger.info(
                "db.language_backfilled",
                table="cards",
                count=cur.rowcount,
                assumed_language=self.default_language,
            )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_cards_language ON cards(language)")

        anki_cache_cols = {row["name"] for row in conn.execute("PRAGMA table_info(anki_cache)")}
        if "language" not in anki_cache_cols:
            conn.execute("ALTER TABLE anki_cache ADD COLUMN language TEXT")
        cur = conn.execute(
            "UPDATE anki_cache SET language = ? WHERE language IS NULL", (self.default_language,)
        )
        if cur.rowcount:
            logger.info(
                "db.language_backfilled",
                table="anki_cache",
                count=cur.rowcount,
                assumed_language=self.default_language,
            )

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        """Соединение с авто-commit/rollback и Row factory."""
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    # ───────────── Cards ─────────────

    def _next_free_id(self, conn: sqlite3.Connection) -> int:
        """Наименьший свободный положительный int — переиспользует "дыры",
        оставшиеся после delete_card(), вместо бесконечного роста номера."""
        row = conn.execute(
            """SELECT MIN(t.id) + 1 AS next_free
               FROM (SELECT 0 AS id UNION SELECT id FROM cards) t
               WHERE NOT EXISTS (SELECT 1 FROM cards t2 WHERE t2.id = t.id + 1)"""
        ).fetchone()
        return int(row["next_free"])

    def insert_card(self, card: Card) -> None:
        """Вставить новую карточку, выделив ей наименьший свободный номер (мутирует card.id)."""
        # Сериализуем до выделения номера: карточка с негодной датой (issue #82) должна
        # отвалиться, не получив id и не оставив его в объекте.
        values = {c: _column_value(card, c) for c in _CARD_COLUMNS}
        with self.connect() as conn:
            card.id = values["id"] = self._next_free_id(conn)
            conn.execute(_INSERT_SQL, list(values.values()))

    def update_status(self, card_id: int, status: Status) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE cards SET status = ? WHERE id = ?",
                (status.value, card_id),
            )

    def update_card(self, card: Card) -> None:
        """Сохранить карточку, уже существующую в БД, целиком — кроме _IMMUTABLE_ON_UPDATE.

        Зовут после enrichment/media (review → accept, см. issue #11), после выбора
        картинки, из backfill-команд — insert_card() тут не годится, он INSERT, а не
        UPDATE. Колонки берутся из модели (см. _CARD_COLUMNS), так что поле, которое
        дописывает поздняя стадия, сохраняется без правки этого метода (issue #81).

        date_added в их число не входит, так что и метка времени, оказавшаяся в
        объекте, через UPDATE на диск не попадёт — проверка даты (issue #82)
        срабатывает при INSERT, где значение пишется.
        """
        with self.connect() as conn:
            conn.execute(_UPDATE_SQL, [*(_column_value(card, c) for c in _UPDATE_COLUMNS), card.id])

    def get_by_status(self, status: Status, language: str | None = None) -> list[Card]:
        """Все карточки с заданным статусом. language=None — без фильтра по языку
        (см. issue #63: review/push/sync-семейство фильтрует явным cfg.language,
        stats/doctor по умолчанию хотят сводный вид по всем языкам)."""
        query = "SELECT * FROM cards WHERE status = ?"
        params: list[str] = [status.value]
        if language is not None:
            query += " AND language = ?"
            params.append(language)
        query += " ORDER BY date_added"
        with self.connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [_row_to_card(r) for r in rows]

    def cards_with_malformed_date_added(
        self, language: str | None = None
    ) -> list[tuple[int, str, str]]:
        """(id, word, date_added) карточек любого статуса, где date_added — не
        YYYY-MM-DD (issue #82): метка времени или что похуже. Для `doctor`.

        Шаблон тот же, что в CHECK новых баз, — значит, это ровно те строки, которые
        новая база не приняла бы; в их числе все с length(date_added) <> 10. Читает
        сырые значения, не через _row_to_card: неразборчивая дата там бросает
        CorruptCardError, а здесь её как раз надо показать.
        """
        query = f"SELECT id, word, date_added FROM cards WHERE NOT (date_added GLOB '{_DATE_GLOB}')"
        params: list[str] = []
        if language is not None:
            query += " AND language = ?"
            params.append(language)
        query += " ORDER BY id"
        with self.connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [(r["id"], r["word"], r["date_added"]) for r in rows]

    def count_by_level(self, language: str | None = None) -> dict[str, dict[str, int]]:
        """{level: {status: count}} по всем карточкам с непустым level — для отчёта
        по уровням после ingest и для подсказки о переходе на следующий уровень.
        language=None — без фильтра (см. get_by_status)."""
        query = "SELECT level, status, COUNT(*) as n FROM cards WHERE level IS NOT NULL"
        params: list[str] = []
        if language is not None:
            query += " AND language = ?"
            params.append(language)
        query += " GROUP BY level, status"
        with self.connect() as conn:
            rows = conn.execute(query, params).fetchall()
        result: dict[str, dict[str, int]] = {}
        for row in rows:
            result.setdefault(row["level"], {})[row["status"]] = row["n"]
        return result

    def count_pushed_by_date(self) -> dict[str, int]:
        """{'YYYY-MM-DD': N} — сколько карточек запушено в Anki в этот день, по
        audit_log (action='push', см. pipeline.push_approved -> _record). Основа для
        стрика в `stats` — считаем по факту доставки в Anki (source of truth, см.
        CLAUDE.md принцип 1), а не по date_added (когда карточка просто создана
        локально, но ещё не обязательно запушена)."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT substr(timestamp, 1, 10) AS day, COUNT(*) AS n "
                "FROM audit_log WHERE action = 'push' GROUP BY day ORDER BY day"
            ).fetchall()
        return {row["day"]: row["n"] for row in rows}

    def get_by_id(self, card_id: int) -> Card | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
        return _row_to_card(row) if row else None

    def get_by_anki_note_id(self, note_id: int) -> Card | None:
        """Найти карточку по anki_note_id — используется sync.py, чтобы понять,
        какая (если вообще) наша карточка стоит за исчезнувшей заметкой Anki."""
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM cards WHERE anki_note_id = ?", (note_id,)).fetchone()
        return _row_to_card(row) if row else None

    def count_cards_with_anki_note_id(self, language: str | None = None) -> int:
        """Сколько карточек вообще привязаны к заметке в Anki — знаменатель для
        guard'а против массового ложного удаления в sync.py (см. _handle_vanished_notes).

        language=None — без фильтра. sync.py всегда передаёт конкретный язык: иначе
        (issue #63) массовое удаление ноутов одного языка размывается знаменателем
        по ВСЕМ языкам и guard может не сработать, когда должен."""
        query = "SELECT COUNT(*) AS n FROM cards WHERE anki_note_id IS NOT NULL"
        params: list[str] = []
        if language is not None:
            query += " AND language = ?"
            params.append(language)
        with self.connect() as conn:
            row = conn.execute(query, params).fetchone()
        return int(row["n"])

    def delete_card(self, card_id: int) -> None:
        """Удалить карточку насовсем — освобождает её номер для переиспользования
        (см. review/actions.py::delete_cards и anki/sync.py — вызывается либо по
        явной команде `ankiforgeai delete`, либо когда sync обнаружит, что
        соответствующая заметка исчезла из Anki)."""
        with self.connect() as conn:
            conn.execute("DELETE FROM cards WHERE id = ?", (card_id,))

    def all_words(self, language: str | None = None) -> list[tuple[str, str]]:
        """Список (id, word) всех карточек — для быстрой дедупликации.

        id приводится к str() здесь же: dedupe.py уже работает со строковыми id
        вперемешку с note_id из Anki (другое пространство id, тоже str) — так
        переход card.id на int не требует никаких изменений в dedupe.py.

        language=None — без фильтра. dedupe.py всегда передаёт card.language:
        иначе (issue #63) fuzzy-match сравнивал бы слова разных языков между собой.
        """
        query = "SELECT id, word FROM cards"
        params: list[str] = []
        if language is not None:
            query += " WHERE language = ?"
            params.append(language)
        with self.connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [(str(r["id"]), r["word"]) for r in rows]

    # ───────────── Audit ─────────────

    def log_action(self, action: str, card_id: int | None, details: dict) -> None:
        run_id = structlog.contextvars.get_contextvars().get("run_id")
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO audit_log (timestamp, action, card_id, details, run_id) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    datetime.now(UTC).isoformat(timespec="seconds"),
                    action,
                    card_id,
                    json.dumps(details, ensure_ascii=False),
                    run_id,
                ),
            )

    # ───────────── Anki cache ─────────────

    def upsert_anki_note(
        self, note_id: int, language: str, word: str, fields: dict, tags: list[str]
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """INSERT INTO anki_cache (note_id, language, word, fields, tags, synced_at)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(note_id) DO UPDATE SET
                       language=excluded.language,
                       word=excluded.word,
                       fields=excluded.fields,
                       tags=excluded.tags,
                       synced_at=excluded.synced_at""",
                (
                    note_id,
                    language,
                    word,
                    json.dumps(fields, ensure_ascii=False),
                    json.dumps(tags),
                    datetime.now(UTC).isoformat(timespec="seconds"),
                ),
            )

    def all_anki_words(self, language: str | None = None) -> list[tuple[int, str]]:
        """Список (note_id, word) из кэша Anki. language=None — без фильтра
        (см. all_words — тот же issue #63 резон: sync.py и dedupe.py всегда
        передают конкретный язык, иначе заметки других языков либо считаются
        "исчезнувшими" при sync, либо загрязняют dedupe)."""
        query = "SELECT note_id, word FROM anki_cache"
        params: list[str] = []
        if language is not None:
            query += " WHERE language = ?"
            params.append(language)
        with self.connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [(r["note_id"], r["word"]) for r in rows]

    def purge_anki_cache(self, note_ids: list[int]) -> None:
        """Убрать из кэша заметки, которых больше нет в Anki (см. anki/sync.py —
        upsert_anki_note никогда не чистит записи для исчезнувших заметок сам)."""
        if not note_ids:
            return
        with self.connect() as conn:
            conn.executemany(
                "DELETE FROM anki_cache WHERE note_id = ?", [(nid,) for nid in note_ids]
            )


def _column_value(card: Card, name: str) -> object:
    """Значение поля Card в том виде, в каком оно лежит в колонке cards.<name>.

    Единственное место, где модель становится строкой таблицы: его зовут и
    insert_card, и update_card, поэтому enum'ы, JSON для forms/tags и даты
    сериализуются в обоих путях одинаково. _row_to_card — обратная операция.
    """
    value = getattr(card, name)
    # Дата — и по значению, и по объявленному типу поля: присваивание модель не
    # проверяет, так что в поле date может оказаться строка — её тоже надо разобрать.
    if isinstance(value, date) or Card.model_fields[name].annotation is date:
        return _as_iso_date(card, name, value)
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dict):
        # Пустой dict хранится как NULL (forms: «ещё не сгенерированы»), читается как None.
        return json.dumps(value) if value else None
    if isinstance(value, list):
        return json.dumps(value)
    return value


def _as_iso_date(card: Card, name: str, value: object) -> str:
    """Дата для TEXT-колонки — строго YYYY-MM-DD, как ждёт _row_to_card (issue #82).

    Поле объявлено как date, но модель не проверяет присваивание, а datetime —
    подкласс date: `card.date_added = datetime.now(UTC)` проходит молча, и
    isoformat() записал бы метку времени, на которой потом падает чтение — у другой
    команды, без указания, какая карточка виновата. Метку времени (объектом или
    строкой ISO 8601) приводим к её дате; всё прочее — ошибка здесь, у причины.
    """
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value).date().isoformat()
        except ValueError:
            pass
    who = f"«{card.word}»" + (f" (id={card.id})" if card.id is not None else "")
    raise ValueError(
        f"Карточка {who}: {name}={value!r} — не дата. Ожидается date или строка "
        "ISO 8601 (YYYY-MM-DD либо метка времени)."
    )


def _parse_stored_date(row: sqlite3.Row, name: str) -> date:
    """Прочитать дату из колонки снисходительно: datetime.fromisoformat разбирает и
    YYYY-MM-DD, и метку времени, которую могла оставить старая запись (issue #82).
    Не разобралось и так — CorruptCardError с id карточки и самим значением."""
    raw = row[name]
    try:
        return datetime.fromisoformat(raw).date()
    except (TypeError, ValueError) as e:
        raise CorruptCardError(
            f"Карточка id={row['id']}: {name}={raw!r} — не дата, строку не прочитать. "
            f"Исправь её в базе: UPDATE cards SET {name} = 'YYYY-MM-DD' WHERE id = {row['id']}"
        ) from e


def _row_to_card(row: sqlite3.Row) -> Card:
    """Восстановить Card из строки SQLite."""
    return Card(
        id=row["id"],
        language=row["language"],
        word=row["word"],
        pronunciation=row["pronunciation"],
        translation=row["translation"],
        image_query=row["image_query"],
        example=row["example"],
        example_translation=row["example_translation"],
        pos=row["pos"],
        forms=json.loads(row["forms"]) if row["forms"] else None,
        level=row["level"],
        topic=row["topic"],
        source=row["source"],
        image=row["image"],
        audio=row["audio"],
        tags=json.loads(row["tags"]) if row["tags"] else [],
        status=row["status"],
        date_added=_parse_stored_date(row, "date_added"),
        anki_note_id=row["anki_note_id"],
    )
