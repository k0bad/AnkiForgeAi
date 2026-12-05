"""Тесты для anki.update.update_pushed_notes (`ankiforgeai update`, issue #80):
дописать в уже отправленные заметки то, что появилось в базе после push.

Покрыть правила:
- поле пишется, только если в заметке пустое, а в базе заполнено; непустое не
  перезаписывается никогда;
- теги только дописываются; тема, расходящаяся с базой, — в отчёт, не в заметку;
- медиа заливается с deleteExisting=False, в поле идёт имя, которое вернул Anki;
  нет файла на диске — поле пустое, отсутствие в отчёте;
- заметки, которых в Anki нет, — в отчёт, ничего не меняется;
- --dry-run ничего не пишет; статус не меняется; audit_log — по записи на карточку;
- запросы к AnkiConnect идут пачками, а не по одному на поле.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from ankicards import cli
from ankicards.anki.connect import AnkiConnect, AnkiConnectError
from ankicards.anki.notetype import card_to_anki_fields, field_names
from ankicards.anki.update import field_is_empty, update_pushed_notes
from ankicards.config import (
    AnkiConfig,
    Config,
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
    clear_config_override,
    set_config_override,
)
from ankicards.db import Database
from ankicards.models import POS, Card, Level, Status


def _make_config(tmp_path: Path) -> Config:
    return Config(
        language="nb",
        paths=PathsConfig(
            db=tmp_path / "test.db",
            logs_dir=tmp_path / "logs",
            audio_dir=tmp_path / "audio",
            images_dir=tmp_path / "images",
            prompts_dir=tmp_path / "prompts",
        ),
        anki=AnkiConfig(),
        dedupe=DedupeConfig(),
        ingest=IngestConfig(),
        llm=LLMConfig(),
        tts=TTSConfig(),
        images=ImagesConfig(enabled=False),
        review=ReviewConfig(),
        enrich=EnrichConfig(grammar=False, examples=False, pronunciation=False),
        logging=LoggingConfig(),
        tags=TagsConfig(),
    )


@pytest.fixture
def cfg(tmp_path: Path) -> Iterator[Config]:
    # card_to_anki_fields читает язык через get_config() сам — без override тест
    # зависел бы от того, какой language: стоит в локальном config.yaml
    config = _make_config(tmp_path)
    set_config_override(config)
    try:
        yield config
    finally:
        clear_config_override()


@pytest.fixture
def db(cfg: Config) -> Database:
    return Database(cfg.paths.db)


class _FakeAnki:
    """Двойник AnkiConnect: notesInfo/storeMediaFile/multi по словарю заметок.

    notes: note_id -> {"fields": {name: value}, "tags": [...]}. Записи через
    multi применяются к этому же словарю, так что тест видит итог в «Anki»."""

    def __init__(
        self,
        notes: dict[int, dict[str, Any]],
        rename_media: bool = False,
        failing_notes: set[int] | None = None,
        media_fails: bool = False,
    ) -> None:
        self.notes = notes
        self.info_calls: list[list[int]] = []
        self.multi_calls: list[list[tuple[str, dict]]] = []
        self.stored: list[str] = []
        self._rename_media = rename_media
        self._failing = failing_notes or set()
        self._media_fails = media_fails

    async def notes_info(self, note_ids: list[int]) -> list[dict]:
        self.info_calls.append(list(note_ids))
        result: list[dict] = []
        for nid in note_ids:
            note = self.notes.get(nid)
            if note is None:
                result.append({})  # так AnkiConnect отвечает на удалённую заметку
                continue
            result.append(
                {
                    "noteId": nid,
                    "modelName": "LanguageCard",
                    "tags": list(note["tags"]),
                    "fields": {
                        name: {"value": value, "order": i}
                        for i, (name, value) in enumerate(note["fields"].items())
                    },
                }
            )
        return result

    async def store_media(self, filename: str, file_path: Path) -> str:
        assert file_path.exists()
        if self._media_fails:
            raise AnkiConnectError("AnkiConnect error on storeMediaFile: disk full")
        self.stored.append(filename)
        if not self._rename_media:
            return filename
        stem, _, ext = filename.rpartition(".")
        return f"{stem}-deadbeef.{ext}"

    async def multi(self, actions: list[tuple[str, dict]]) -> list[tuple[Any, str | None]]:
        self.multi_calls.append(actions)
        results: list[tuple[Any, str | None]] = []
        for action, params in actions:
            if action == "updateNoteFields":
                nid = params["note"]["id"]
                if nid in self._failing:
                    results.append((None, "note was not found"))
                    continue
                self.notes[nid]["fields"].update(params["note"]["fields"])
            elif action == "addTags":
                for nid in params["notes"]:
                    self.notes[nid]["tags"].extend(params["tags"].split())
            else:
                raise AssertionError(f"unexpected action {action}")
            results.append((None, None))
        return results


def _pushed_card(db: Database, note_id: int, **overrides: Any) -> Card:
    data: dict[str, Any] = {
        "language": "nb",
        "word": "hus",
        "pos": POS.NOUN,
        "translation": "дом",
        "status": Status.PUSHED,
        "anki_note_id": note_id,
    }
    data.update(overrides)
    card = Card(**data)
    db.insert_card(card)
    return card


def _note_like_push(card: Card, **fields: str) -> dict[str, Any]:
    """Заметка такой, какой её создал бы push для `card`, с правками `fields`."""
    values = card_to_anki_fields(card)
    values.update(fields)
    return {"fields": values, "tags": card.auto_tags()}


def _empty_note(tags: list[str] | None = None, **fields: str) -> dict[str, Any]:
    values = dict.fromkeys(field_names(), "")
    values.update(fields)
    return {"fields": values, "tags": list(tags or [])}


def _audit(db: Database, action: str) -> list[dict]:
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT card_id, details FROM audit_log WHERE action = ? ORDER BY id", (action,)
        ).fetchall()
    return [{"card_id": r["card_id"], **json.loads(r["details"])} for r in rows]


# ───────────── Поля ─────────────


async def test_fills_empty_field_and_keeps_edited_one(cfg: Config, db: Database) -> None:
    """Формы появились в базе после push — поле Forms пустое, его заполняем. А
    перевод человек поправил прямо в Anki — он расходится с базой, но не пустой,
    и остаётся как есть."""
    card = _pushed_card(db, 101)
    note = _note_like_push(card, Translation="дом, здание")
    card.forms = {"gender": "n", "indefinite_singular": "et hus", "definite_singular": "huset"}
    db.update_card(card)
    anki = _FakeAnki({101: note})

    report = await update_pushed_notes(db, anki, cfg)  # type: ignore[arg-type]

    written = anki.notes[101]["fields"]
    assert "huset" in written["Forms"]
    assert written["Translation"] == "дом, здание"
    assert report.counts()["updated"] == 1
    assert report.notes[0].fields.keys() == {"Forms"}


async def test_field_cleared_in_editor_counts_as_empty(cfg: Config, db: Database) -> None:
    """Очищенное в редакторе Anki поле нередко хранит `<br>` — Anki считает его
    пустым (и шаблон тоже), значит и мы."""
    card = _pushed_card(db, 102, example="Huset er stort.")
    note = _note_like_push(card, Example="<br>", ExampleTranslation=" <div></div> ")
    card.example_translation = "Дом большой."
    db.update_card(card)
    anki = _FakeAnki({102: note})

    await update_pushed_notes(db, anki, cfg)  # type: ignore[arg-type]

    assert anki.notes[102]["fields"]["Example"] == "Huset er stort."
    assert anki.notes[102]["fields"]["ExampleTranslation"] == "Дом большой."
    assert field_is_empty("<BR/>") and not field_is_empty("<b></b>")


async def test_note_already_in_sync_is_left_alone(cfg: Config, db: Database) -> None:
    card = _pushed_card(db, 103, topic="hjem", level=Level.A1)
    anki = _FakeAnki({103: _note_like_push(card)})

    report = await update_pushed_notes(db, anki, cfg)  # type: ignore[arg-type]

    assert anki.multi_calls == []
    assert report.notes == []
    assert report.counts()["checked"] == 1
    assert _audit(db, "anki_update") == []


# ───────────── Теги ─────────────


async def test_adds_missing_tags_without_removing_any(cfg: Config, db: Database) -> None:
    """Тему разложили после push (`enrich topics`) — тег topic:: дописывается;
    чужой тег, поставленный руками в Anki, остаётся."""
    card = _pushed_card(db, 104, level=Level.A2)
    note = _note_like_push(card)
    note["tags"].append("leech")
    card.topic = "hjem"
    db.update_card(card)
    anki = _FakeAnki({104: note})

    report = await update_pushed_notes(db, anki, cfg)  # type: ignore[arg-type]

    assert report.notes[0].tags == ["topic::hjem"]
    assert "topic::hjem" in anki.notes[104]["tags"]
    assert "leech" in anki.notes[104]["tags"]
    assert anki.notes[104]["fields"]["Topic"] == "hjem"
    actions = [a for call in anki.multi_calls for a, _ in call]
    assert "removeTags" not in actions


async def test_tag_comparison_ignores_case(cfg: Config, db: Database) -> None:
    """Теги в Anki регистронезависимы: `Level::A2` и `level::a2` — один тег."""
    card = _pushed_card(db, 105, level=Level.A2)
    note = _note_like_push(card)
    note["tags"] = [t.upper() for t in note["tags"]]
    anki = _FakeAnki({105: note})

    report = await update_pushed_notes(db, anki, cfg)  # type: ignore[arg-type]

    assert report.notes == []
    assert anki.multi_calls == []


async def test_topic_mismatch_is_reported_not_fixed(cfg: Config, db: Database) -> None:
    """В Anki у заметки уже другая тема — её выбрал человек. Ни тег, ни пустое
    поле Topic не трогаем (иначе у заметки стало бы две темы), но расхождение
    показываем. Остальное — как обычно."""
    card = _pushed_card(db, 106, topic="transport", level=Level.A1)
    note = _empty_note(
        tags=["topic::reise", "pos::noun"], Word="bil", Translation="машина", ID=str(card.id)
    )
    anki = _FakeAnki({106: note})

    report = await update_pushed_notes(db, anki, cfg)  # type: ignore[arg-type]

    update = report.notes[0]
    assert update.topic_mismatch == {
        "card": "transport",
        "anki_tags": ["topic::reise"],
        "anki_field": None,
    }
    assert "topic::transport" not in anki.notes[106]["tags"]
    assert anki.notes[106]["fields"]["Topic"] == ""
    assert "level::a1" in anki.notes[106]["tags"]
    assert anki.notes[106]["fields"]["Level"] == "A1"
    assert report.counts()["topic_mismatch"] == 1


async def test_topic_field_edited_in_anki_is_a_mismatch_too(cfg: Config, db: Database) -> None:
    card = _pushed_card(db, 107, topic="transport")
    note = _note_like_push(card, Topic="reise")
    note["tags"] = [t for t in note["tags"] if not t.startswith("topic::")]
    anki = _FakeAnki({107: note})

    report = await update_pushed_notes(db, anki, cfg)  # type: ignore[arg-type]

    assert report.notes[0].topic_mismatch == {
        "card": "transport",
        "anki_tags": [],
        "anki_field": "reise",
    }
    assert anki.multi_calls == []


# ───────────── Медиа ─────────────


async def test_uploads_media_and_writes_the_name_anki_returned(cfg: Config, db: Database) -> None:
    """Аудио появилось после push. collection.media общая на всю коллекцию, имя
    может быть занято чужим файлом — тогда Anki кладёт наш под другим именем, и
    сослаться надо именно на него (CLAUDE.md, принцип 6)."""
    card = _pushed_card(db, 108)
    note = _note_like_push(card)
    card.audio = f"{card.id}_nb.mp3"
    db.update_card(card)
    cfg.paths.audio_dir.mkdir(parents=True)
    (cfg.paths.audio_dir / card.audio).write_bytes(b"lyd")
    anki = _FakeAnki({108: note}, rename_media=True)

    report = await update_pushed_notes(db, anki, cfg)  # type: ignore[arg-type]

    assert anki.stored == [card.audio]
    assert anki.notes[108]["fields"]["Audio"] == f"[sound:{card.id}_nb-deadbeef.mp3]"
    assert report.notes[0].media[0].stored == f"{card.id}_nb-deadbeef.mp3"
    # локальное имя остаётся детерминированным
    saved = db.get_by_id(card.id)  # type: ignore[arg-type]
    assert saved is not None and saved.audio == f"{card.id}_nb.mp3"


async def test_missing_local_media_leaves_field_empty(cfg: Config, db: Database) -> None:
    card = _pushed_card(db, 109)
    note = _note_like_push(card)
    card.image = f"{card.id}.jpg"  # имя в базе есть, файла на диске нет
    card.pronunciation = "hus"
    db.update_card(card)
    anki = _FakeAnki({109: note})

    report = await update_pushed_notes(db, anki, cfg)  # type: ignore[arg-type]

    assert anki.stored == []
    assert anki.notes[109]["fields"]["Image"] == ""
    assert anki.notes[109]["fields"]["Pronunciation"] == "hus"
    assert report.notes[0].missing_media == [
        {"field": "Image", "file": f"{card.id}.jpg", "kind": "image"}
    ]
    assert report.counts()["missing_media"] == 1


async def test_media_is_not_uploaded_when_field_already_filled(cfg: Config, db: Database) -> None:
    card = _pushed_card(db, 110, audio="110_nb.mp3")
    cfg.paths.audio_dir.mkdir(parents=True)
    (cfg.paths.audio_dir / "110_nb.mp3").write_bytes(b"lyd")
    anki = _FakeAnki({110: _note_like_push(card)})

    await update_pushed_notes(db, anki, cfg)  # type: ignore[arg-type]

    assert anki.stored == []


async def test_failed_upload_leaves_field_empty_but_writes_the_rest(
    cfg: Config, db: Database
) -> None:
    """Файл не залился — ссылаться на него из заметки нельзя (в Anki его нет), а
    остальное, что для заметки нашлось, записывается как обычно."""
    card = _pushed_card(db, 121)
    note = _note_like_push(card)
    card.audio = f"{card.id}_nb.mp3"
    card.example = "Huset er stort."
    db.update_card(card)
    cfg.paths.audio_dir.mkdir(parents=True)
    (cfg.paths.audio_dir / card.audio).write_bytes(b"lyd")
    anki = _FakeAnki({121: note}, media_fails=True)

    report = await update_pushed_notes(db, anki, cfg)  # type: ignore[arg-type]

    assert anki.notes[121]["fields"]["Audio"] == ""
    assert anki.notes[121]["fields"]["Example"] == "Huset er stort."
    update = report.notes[0]
    assert update.written and update.media == [] and "disk full" in update.errors[0]
    assert _audit(db, "anki_update")[0]["fields"] == ["Example"]
    assert report.counts()["failed"] == 1


# ───────────── Пропавшие заметки, dry-run, статус, audit ─────────────


async def test_missing_note_is_reported_and_nothing_changes(cfg: Config, db: Database) -> None:
    gone = _pushed_card(db, 111, word="borte", example="Den er borte.")
    alive = _pushed_card(db, 112, word="her")
    note = _note_like_push(alive)
    alive.example = "Jeg er her."
    db.update_card(alive)
    anki = _FakeAnki({112: note})

    report = await update_pushed_notes(db, anki, cfg)  # type: ignore[arg-type]

    assert report.missing_notes == [{"card_id": gone.id, "note_id": 111, "word": "borte"}]
    assert 111 not in anki.notes
    written_ids = {p["note"]["id"] for call in anki.multi_calls for a, p in call if "note" in p}
    assert written_ids == {112}
    saved = db.get_by_id(gone.id)  # type: ignore[arg-type]
    assert saved is not None and saved.status == Status.PUSHED and saved.anki_note_id == 111


async def test_dry_run_writes_nothing(cfg: Config, db: Database) -> None:
    card = _pushed_card(db, 113)
    note = _note_like_push(card)
    before = json.loads(json.dumps(note))
    card.topic = "hjem"
    card.audio = f"{card.id}_nb.mp3"
    db.update_card(card)
    cfg.paths.audio_dir.mkdir(parents=True)
    (cfg.paths.audio_dir / card.audio).write_bytes(b"lyd")
    anki = _FakeAnki({113: note})

    report = await update_pushed_notes(db, anki, cfg, dry_run=True)  # type: ignore[arg-type]

    assert anki.multi_calls == []
    assert anki.stored == []
    assert anki.notes[113] == before
    assert _audit(db, "anki_update") == []
    # но показывает, что было бы сделано
    assert report.notes[0].fields.keys() == {"Topic", "Audio"}
    assert report.notes[0].tags == ["topic::hjem"]
    assert report.counts()["updated"] == 1
    assert report.counts()["media"] == 1


async def test_status_kept_and_one_audit_entry_per_updated_card(cfg: Config, db: Database) -> None:
    first = _pushed_card(db, 114, word="en")
    second = _pushed_card(db, 115, word="to")
    untouched = _pushed_card(db, 116, word="tre")
    notes = {114: _note_like_push(first), 115: _note_like_push(second)}
    notes[116] = _note_like_push(untouched)
    first.example = "En, to, tre."
    first.topic = "tall"
    second.pronunciation = "to"
    db.update_card(first)
    db.update_card(second)
    anki = _FakeAnki(notes)

    await update_pushed_notes(db, anki, cfg)  # type: ignore[arg-type]

    entries = _audit(db, "anki_update")
    assert [e["card_id"] for e in entries] == [first.id, second.id]
    assert entries[0]["note_id"] == 114
    assert set(entries[0]["fields"]) == {"Example", "Topic"}
    assert entries[0]["tags"] == ["topic::tall"]
    for card in (first, second, untouched):
        saved = db.get_by_id(card.id)  # type: ignore[arg-type]
        assert saved is not None and saved.status == Status.PUSHED


async def test_failed_write_is_reported_and_not_audited(cfg: Config, db: Database) -> None:
    ok = _pushed_card(db, 117, word="ok")
    bad = _pushed_card(db, 118, word="feil")
    notes = {117: _note_like_push(ok), 118: _note_like_push(bad)}
    ok.example = "Det er ok."
    bad.example = "Det er feil."
    db.update_card(ok)
    db.update_card(bad)
    anki = _FakeAnki(notes, failing_notes={118})

    report = await update_pushed_notes(db, anki, cfg)  # type: ignore[arg-type]

    assert [e["card_id"] for e in _audit(db, "anki_update")] == [ok.id]
    failed = next(n for n in report.notes if n.note_id == 118)
    assert failed.errors and not failed.written
    assert report.counts()["updated"] == 1
    assert report.counts()["failed"] == 1


async def test_only_pushed_cards_of_active_language(cfg: Config, db: Database) -> None:
    """approved с anki_note_id (не должно быть, но), pushed другого языка и pushed
    без привязки к заметке — не цели: в Anki за ними не ходим вовсе."""
    _pushed_card(db, 119, status=Status.APPROVED)
    _pushed_card(db, 120, language="de", word="Haus")
    _pushed_card(db, None, word="uten")
    anki = _FakeAnki({119: _empty_note(), 120: _empty_note()})

    report = await update_pushed_notes(db, anki, cfg)  # type: ignore[arg-type]

    assert anki.info_calls == []
    assert report.counts()["checked"] == 0


# ───────────── Пачки и --limit ─────────────


async def test_batches_reads_and_writes(cfg: Config, db: Database) -> None:
    """notesInfo — один запрос на кусок заметок, записи куска — один multi, а не
    по HTTP-запросу на каждое поле."""
    notes = {}
    for i in range(5):
        card = _pushed_card(db, 200 + i, word=f"ord{i}")
        notes[200 + i] = _note_like_push(card)
        card.example = f"Eksempel {i}."
        card.topic = "tall"
        db.update_card(card)
    anki = _FakeAnki(notes)

    report = await update_pushed_notes(db, anki, cfg, chunk_size=3)  # type: ignore[arg-type]

    assert anki.info_calls == [[200, 201, 202], [203, 204]]
    assert len(anki.multi_calls) == 2
    assert report.counts()["updated"] == 5
    assert report.counts()["fields"] == 10


async def test_limit_counts_notes_that_change(cfg: Config, db: Database) -> None:
    """--limit считает заметки с изменениями, а не просмотренные: иначе пробный
    прогон по колоде, где первые заметки уже в порядке, не показал бы ничего."""
    notes = {}
    for i in range(4):
        card = _pushed_card(db, 300 + i, word=f"ord{i}")
        notes[300 + i] = _note_like_push(card)
        if i >= 1:
            card.example = f"Eksempel {i}."
            db.update_card(card)
    anki = _FakeAnki(notes)

    report = await update_pushed_notes(db, anki, cfg, limit=2)  # type: ignore[arg-type]

    assert [n.note_id for n in report.changed()] == [301, 302]
    assert anki.notes[303]["fields"]["Example"] == ""


# ───────────── AnkiConnect.multi ─────────────


async def test_multi_sends_versioned_actions_and_splits_errors(cfg: Config) -> None:
    sent: dict = {}

    class _Recording(AnkiConnect):
        async def _post(self, payload: dict) -> dict:  # type: ignore[override]
            sent.update(payload)
            return {
                "error": None,
                "result": [{"result": None, "error": None}, {"result": None, "error": "boom"}],
            }

    results = await _Recording(cfg).multi(
        [
            ("updateNoteFields", {"note": {"id": 1, "fields": {"Forms": "x"}}}),
            ("addTags", {"notes": [1], "tags": "topic::hjem"}),
        ]
    )

    assert sent["action"] == "multi"
    assert all(a["version"] == 6 for a in sent["params"]["actions"])
    assert results == [(None, None), (None, "boom")]


# ───────────── CLI ─────────────


def test_cli_update_json(cfg: Config, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    card = _pushed_card(db, 400)
    note = _note_like_push(card)
    card.example = "Huset er stort."
    db.update_card(card)
    fake = _FakeAnki({400: note, 401: _empty_note()})
    _pushed_card(db, 999, word="borte")
    monkeypatch.setattr(cli, "AnkiConnect", lambda *a, **k: fake)

    result = CliRunner().invoke(cli.app, ["update", "--dry-run", "--json"])

    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["dry_run"] is True
    assert data["summary"]["updated"] == 1
    assert data["summary"]["missing_notes"] == 1
    assert data["notes"][0]["fields"] == ["Example"]
    assert fake.multi_calls == []


def test_cli_update_human_output(
    cfg: Config, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    card = _pushed_card(db, 500)
    note = _note_like_push(card)
    card.example = "Huset er stort."
    db.update_card(card)
    fake = _FakeAnki({500: note})
    monkeypatch.setattr(cli, "AnkiConnect", lambda *a, **k: fake)

    result = CliRunner().invoke(cli.app, ["update"])

    assert result.exit_code == 0, result.output
    assert "Example" in result.stdout
    assert "обновлено: 1" in result.stdout
    assert fake.notes[500]["fields"]["Example"] == "Huset er stort."
