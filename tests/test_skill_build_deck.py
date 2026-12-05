"""Tests for the agent skill's deck builder, skills/ankiforgeai/scripts/build_deck.py.

The script ships without the rest of the repo, so it re-implements the CLI's note
rendering; the equivalence tests below are what keeps the two from drifting apart.
No network: edge-tts and AnkiConnect are faked.
"""

from __future__ import annotations

import ast
import asyncio
import hashlib
import importlib.util
import io
import json
import sqlite3
import subprocess
import sys
import tempfile
import types
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

import genanki
import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "skills" / "ankiforgeai" / "scripts" / "build_deck.py"
LANGUAGES = ("nb", "de", "en", "es")


def _load_script() -> types.ModuleType:
    spec = importlib.util.spec_from_file_location("ankiforgeai_skill_build_deck", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # dataclasses resolve string annotations through sys.modules[cls.__module__]
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


bd = _load_script()


# ───────────── helpers ─────────────


def write_cards(tmp_path: Path, cards: Any, name: str = "cards.json") -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(cards, ensure_ascii=False), encoding="utf-8")
    return path


def run(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, dict | None, str]:
    """main(args) → (exit code, parsed stdout summary or None, stderr)."""
    code = bd.main(list(args))
    captured = capsys.readouterr()
    summary = json.loads(captured.out) if code == 0 else None
    return code, summary, captured.err


def read_apkg(path: Path) -> dict[str, Any]:
    """The parts of an .apkg the tests look at."""
    with zipfile.ZipFile(path) as archive:
        names = set(archive.namelist())
        media = json.loads(archive.read("media"))
        media_bytes = {name: archive.read(idx) for idx, name in media.items()}
        db_path = path.with_suffix(".anki2")
        db_path.write_bytes(archive.read("collection.anki2"))
    conn = sqlite3.connect(db_path)
    try:
        models_json, decks_json = conn.execute("SELECT models, decks FROM col").fetchone()
        notes = [
            {"guid": guid, "mid": mid, "tags": tags.split(), "fields": flds.split("\x1f")}
            for guid, mid, tags, flds in conn.execute(
                "SELECT guid, mid, tags, flds FROM notes ORDER BY id"
            )
        ]
        card_decks = {did for (did,) in conn.execute("SELECT did FROM cards")}
    finally:
        conn.close()
    return {
        "names": names,
        "media": media,
        "media_bytes": media_bytes,
        "models": json.loads(models_json),
        "decks": json.loads(decks_json),
        "notes": notes,
        "card_decks": card_decks,
    }


def field_names(code: str) -> list[str]:
    return [f["name"] for f in bd.load_language(code)["note_type"]["fields"]]


def note_field(note: dict, code: str, name: str) -> str:
    return note["fields"][field_names(code).index(name)]


# ───────────── self-containment ─────────────


def test_script_imports_only_stdlib_and_genanki() -> None:
    source = SCRIPT.read_text(encoding="utf-8")
    assert source.splitlines()[1] == "# /// script"
    assert '# dependencies = ["genanki>=0.13.1"]' in source
    roots = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            roots |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            roots.add(node.module.split(".")[0])
    third_party = roots - set(sys.stdlib_module_names) - {"__future__"}
    assert third_party == {"genanki", "edge_tts"}


# ───────────── equivalence with the CLI ─────────────

TRICKY = "<b>x</b> & \"dq\" 'sq'"


@pytest.fixture
def cli_language():
    """Point the CLI's config at config.yaml.example with a given language, then reset."""
    from ankicards import config as cfgmod

    cfgmod.clear_config_override()
    base = cfgmod.get_config(REPO / "config.yaml.example")

    def activate(code: str) -> None:
        cfgmod.set_config_override(base.model_copy(update={"language": code}))

    try:
        yield activate
    finally:
        cfgmod.clear_config_override()


def _forms(lang: dict, pos: str, gender: str | None = None) -> dict[str, str | None]:
    forms: dict[str, str | None] = {
        d["key"]: f"{d['key']} {TRICKY}" for d in lang["forms"].get(pos, [])
    }
    if "gender" in forms:
        forms["gender"] = gender
    return forms


def _equivalence_cards(lang: dict, image: Path) -> list[dict]:
    verb_forms = _forms(lang, "verb")
    keys = list(verb_forms)
    verb_forms[keys[1]] = ""  # skipped by the grid
    verb_forms[keys[2]] = None  # skipped by the grid
    return [
        {
            "id": 1,
            "word": f"hus {TRICKY}",
            "translation": f"дом {TRICKY}",
            "pos": "noun",
            "pronunciation": f"/hʉːs/ {TRICKY}",
            "forms": _forms(lang, "noun", "n"),
            "example": f"Huset er stort. {TRICKY}",
            "example_translation": f"Дом большой. {TRICKY}",
            "level": "A1",
            "topic": "home&'x'<y>",
        },
        {
            "id": 2,
            "word": "spise",
            "translation": "есть",
            "pos": "verb",
            "forms": verb_forms,
            "level": "b2",
        },
        {
            "id": 3,
            "word": "stor",
            "translation": "большой",
            "pos": "adj",
            "forms": _forms(lang, "adj"),
        },
        {"id": 4, "word": "fort", "translation": "быстро", "pos": "adv"},
        {
            "id": 5,
            "word": "bil",
            "translation": "машина",
            "pos": "noun",
            "forms": _forms(lang, "noun", "m"),
            "image": str(image),
            "topic": "transport",
            "level": "c2",
        },
        {
            "id": 6,
            "word": "jente",
            "translation": "девочка",
            "pos": "noun",
            "forms": _forms(lang, "noun", "f"),
        },
        {
            "id": 7,
            "word": "x",
            "translation": "y",
            "pos": "noun",
            "forms": _forms(lang, "noun", "q"),
        },
        {"id": 8, "word": "og", "translation": "и", "pos": "conj", "forms": {"foo": "bar"}},
        {"id": 9, "word": "hei", "translation": "привет", "pos": "interj"},
        {"id": 10, "word": "ti", "translation": "десять", "pos": "num", "example": TRICKY},
    ]


MEDIA = {
    5: {"image": "afai_xx_0123456789ab.png", "audio": "afai_xx_0123456789ab.mp3"},
    9: {"audio": "afai_xx_ffffffffffff.mp3"},
    10: {"image": "odd & <name>.jpg"},
}


def _cli_card(raw: dict, code: str, media: dict) -> Any:
    from ankicards.models import Card as CliCard

    level = raw.get("level")
    return CliCard(
        id=raw["id"],
        language=code,
        word=raw["word"],
        translation=raw["translation"],
        pos=raw["pos"],
        pronunciation=raw.get("pronunciation"),
        example=raw.get("example"),
        example_translation=raw.get("example_translation"),
        forms=raw.get("forms"),
        level=level.lower() if level else None,
        topic=raw.get("topic"),
        image=media.get("image"),
        audio=media.get("audio"),
    )


@pytest.mark.parametrize("code", LANGUAGES)
def test_rendered_fields_match_cli(code: str, cli_language, tmp_path: Path) -> None:
    from ankicards.anki import notetype

    lang = bd.load_language(code)
    image = tmp_path / "pic.PNG"
    image.write_bytes(b"png")
    raw_cards = _equivalence_cards(lang, image)
    cards, errors, _ = bd.validate(raw_cards, lang, tmp_path)
    assert errors == []

    cli_language(code)
    assert field_names(code) == notetype.field_names()
    for raw, card in zip(raw_cards, cards, strict=True):
        media = MEDIA.get(raw["id"], {})
        expected = notetype.card_to_anki_fields(_cli_card(raw, code, media))
        got = bd.render_fields(card, lang, media)
        assert list(got) == list(expected), raw["id"]
        assert got == expected, raw["id"]

    # Guard against a vacuous pass (everything rendering as "").
    noun = bd.render_fields(cards[0], lang, {})
    assert "&lt;b&gt;x&lt;/b&gt; &amp; &quot;dq&quot; &#x27;sq&#x27;" in noun["Word"]
    assert noun["Forms"].count('class="form-cell"') == len(lang["forms"]["noun"])
    assert noun["Level"] == "A1"
    assert noun["ID"] == "1"
    if lang["gender_labels"]:
        assert lang["gender_labels"]["n"] in noun["Forms"]
    with_media = bd.render_fields(cards[4], lang, MEDIA[5])
    assert with_media["Audio"] == "[sound:afai_xx_0123456789ab.mp3]"
    assert with_media["Image"] == '<img src="afai_xx_0123456789ab.png" alt="">'


def test_string_id_renders_verbatim_and_missing_id_renders_empty() -> None:
    lang = bd.load_language("nb")
    cards, errors, _ = bd.validate(
        [
            {"id": "nb-food-001", "word": "melk", "translation": "молоко", "pos": "noun"},
            {"word": "brød", "translation": "хлеб", "pos": "noun"},
        ],
        lang,
    )
    assert errors == []
    assert bd.render_fields(cards[0], lang)["ID"] == "nb-food-001"
    assert bd.render_fields(cards[1], lang)["ID"] == ""


# ───────────── validation ─────────────

VALID = {"word": "bil", "translation": "машина", "pos": "noun"}


@pytest.mark.parametrize(
    ("card", "expected"),
    [
        ({"translation": "x", "pos": "noun"}, 'card 2: "word" is missing'),
        ({"word": "  ", "translation": "x", "pos": "noun"}, 'card 2: "word" is empty'),
        ({"word": 5, "translation": "x", "pos": "noun"}, 'card 2: "word" must be a string'),
        ({"word": "hus", "pos": "noun"}, 'card 2 ("hus"): "translation" is missing'),
        (
            {"word": "hus", "translation": "", "pos": "noun"},
            'card 2 ("hus"): "translation" is empty',
        ),
        ({"word": "hus", "translation": "дом"}, 'card 2 ("hus"): "pos" is missing'),
        (
            {"word": "hus", "translation": "дом", "pos": "nown"},
            'card 2 ("hus"): pos "nown" is not one of noun, verb, adj, adv,',
        ),
        (
            {**VALID, "word": "hus", "level": "d1"},
            'card 2 ("hus"): level "d1" is not one of a1, a2, b1, b2, c1, c2',
        ),
        (
            {**VALID, "word": "hus", "topic": "body parts"},
            'card 2 ("hus"): topic "body parts" must not contain spaces',
        ),
        ({**VALID, "word": "hus", "tags": "food"}, 'card 2 ("hus"): "tags" must be an array'),
        ({**VALID, "word": "hus", "tags": ["a b"]}, 'card 2 ("hus"): tag "a b" must not contain'),
        ({**VALID, "word": "hus", "tags": [""]}, 'card 2 ("hus"): tag "" must be a non-empty'),
        (
            {**VALID, "word": "hus", "image": "nope.png"},
            'card 2 ("hus"): image "nope.png" not found',
        ),
        (
            {**VALID, "word": "hus", "id": 1.5},
            'card 2 ("hus"): "id" must be a string or an integer',
        ),
        (
            {**VALID, "word": "hus", "id": True},
            'card 2 ("hus"): "id" must be a string or an integer',
        ),
        ({**VALID, "word": "hus", "forms": ["x"]}, 'card 2 ("hus"): "forms" must be an object'),
        (
            {**VALID, "word": "hus", "forms": {"gender": 1}},
            'card 2 ("hus"): forms.gender must be a',
        ),
        ({**VALID, "word": "hus", "example": 3}, 'card 2 ("hus"): "example" must be a string'),
        ("hus", "card 2: must be a JSON object, got string"),
    ],
)
def test_validation_error_names_card_and_word(card: Any, expected: str, tmp_path: Path) -> None:
    cards, errors, _ = bd.validate([VALID, card], bd.load_language("nb"), tmp_path)
    assert any(e.startswith(expected) for e in errors), errors
    assert [c.index for c in cards] == [1]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ({"word": "x"}, "top level must be a JSON array of card objects, got object"),
        ([], "the array is empty"),
    ],
)
def test_validation_top_level(raw: Any, expected: str) -> None:
    cards, errors, _ = bd.validate(raw, bd.load_language("nb"))
    assert cards == []
    assert errors and errors[0].startswith(expected)


def test_validation_collects_every_problem() -> None:
    raw = [
        {"word": "a", "translation": "", "pos": "nown", "level": "x"},
        VALID,
        {"word": "c", "translation": "c", "pos": "verb", "topic": "a b"},
    ]
    _, errors, _ = bd.validate(raw, bd.load_language("nb"))
    assert [e.split(":")[0] for e in errors] == ['card 1 ("a")'] * 3 + ['card 3 ("c")']


def test_optional_values_normalised(tmp_path: Path) -> None:
    (tmp_path / "img").mkdir()
    (tmp_path / "img" / "Pic.JPG").write_bytes(b"jpg")
    raw = [
        {
            **VALID,
            "level": "B1",
            "pronunciation": None,
            "example": "",
            "topic": None,
            "image": "img/Pic.JPG",
            "id": 12,
            "forms": {"gender": "m", "definite_plural": None},
        }
    ]
    cards, errors, warnings = bd.validate(raw, bd.load_language("nb"), tmp_path)
    assert errors == [] and warnings == []
    card = cards[0]
    assert card.level == "b1"
    assert card.pronunciation is None and card.example is None and card.topic is None
    assert card.image == (tmp_path / "img" / "Pic.JPG").resolve()
    assert card.id == "12"


def test_warnings_for_ignored_keys() -> None:
    raw = [
        {**VALID, "translaton": "x", "audio": "a.mp3"},
        {**VALID, "word": "hus", "translaton": "x"},
        {**VALID, "word": "gå", "pos": "verb", "forms": {"present": "går", "imperfect": "gikk"}},
        {**VALID, "word": "fort", "pos": "adv", "forms": {"comparative": "fortere"}},
    ]
    cards, errors, warnings = bd.validate(raw, bd.load_language("nb"))
    assert errors == []
    assert len(cards) == 4
    assert 'cards 1, 2: unknown key "translaton" ignored (did you mean "translation"?)' in warnings
    assert 'card 1 ("bil"): unknown key "audio" ignored' in warnings
    assert any(
        w.startswith('card 3 ("gå"): forms key "imperfect" is not a nb verb form, ignored')
        and "infinitive, present, past, perfect" in w
        for w in warnings
    ), warnings
    assert 'card 4 ("fort"): forms ignored: adv has no forms in nb' in warnings


def test_duplicate_word_and_pos_without_id_is_an_error() -> None:
    raw = [
        {"word": "tak", "translation": "крыша", "pos": "noun"},
        {"word": "tak", "translation": "потолок", "pos": "noun"},
        {"word": "tak", "translation": "хватка", "pos": "verb"},  # other pos: fine
    ]
    _, errors, _ = bd.validate(raw, bd.load_language("nb"))
    assert len(errors) == 1
    assert errors[0].startswith('card 2 ("tak"): same word and pos as card 1 ("tak")')
    assert '"id"' in errors[0] and "tak (innvendig)" in errors[0]


def test_duplicate_id_is_an_error_even_across_types() -> None:
    raw = [
        {**VALID, "word": "a", "id": 7},
        {**VALID, "word": "b", "id": "7"},
        {**VALID, "word": "c", "id": "8"},
    ]
    _, errors, _ = bd.validate(raw, bd.load_language("nb"))
    assert errors == [
        'card 2 ("b"): id "7" is already used by card 1 ("a"); ids must be unique within the file'
    ]


def test_same_word_with_different_ids_only_warns() -> None:
    raw = [
        {"id": "t1", "word": "tak", "translation": "крыша", "pos": "noun"},
        {"id": "t2", "word": "tak", "translation": "потолок", "pos": "noun"},
    ]
    cards, errors, warnings = bd.validate(raw, bd.load_language("nb"))
    assert errors == [] and len(cards) == 2
    assert len(warnings) == 1
    assert warnings[0].startswith('card 2 ("tak"): same word and pos as card 1 ("tak")')


def test_main_reports_errors_on_stderr(capsys, tmp_path: Path) -> None:
    cards = write_cards(tmp_path, [VALID, {"word": "hus", "translation": "дом", "pos": "nown"}])
    out = tmp_path / "x.apkg"
    code, _, err = run(capsys, str(cards), "--language", "nb", "--out", str(out))
    assert code == 1
    assert err.splitlines() == [
        'card 2 ("hus"): pos "nown" is not one of noun, verb, adj, adv, pron, prep, conj, '
        "interj, num, phrase, other"
    ]
    assert not out.exists()


def test_main_reports_bad_json(capsys, tmp_path: Path) -> None:
    path = tmp_path / "cards.json"
    path.write_text('[{"word": "x",]', encoding="utf-8")
    code, _, err = run(capsys, str(path), "--language", "nb")
    assert code == 1
    assert "not valid JSON" in err and "line 1" in err


# ───────────── the package ─────────────


def _deck_cards(image: Path | None = None) -> list[dict]:
    cards = [
        {
            "id": "nb-food-001",
            "word": "melk",
            "translation": "молоко",
            "pos": "noun",
            "forms": {"gender": "m", "indefinite_singular": "melk"},
            "level": "A1",
            "topic": "food",
            "tags": ["textbook", "kap1"],
        },
        {"id": "nb-food-002", "word": "spise", "translation": "есть", "pos": "verb"},
        {"word": "brød", "translation": "хлеб", "pos": "noun", "topic": "food"},
    ]
    if image is not None:
        cards[0]["image"] = str(image)
    return cards


def test_package_contents(capsys, tmp_path: Path) -> None:
    image = tmp_path / "My Photo.JPEG"
    image.write_bytes(b"\xff\xd8jpeg")
    cards_path = write_cards(tmp_path, _deck_cards(image))
    out = tmp_path / "out" / "food.apkg"

    code, summary, _ = run(
        capsys, str(cards_path), "--language", "nb", "--deck", "Norsk::Mat", "--out", str(out)
    )
    assert code == 0
    lang = bd.load_language("nb")
    assert summary == {
        "apkg": str(out.resolve()),
        "deck": "Norsk::Mat",
        "note_type": "AnkiForgeAI nb",
        "notes": 3,
        "audio": 0,
        "images": 1,
        "warnings": [],
        "anki_connect": None,
    }

    pkg = read_apkg(out)
    notes = pkg["notes"]
    assert len(notes) == 3
    model_id = lang["note_type"]["model_id"]
    assert {n["mid"] for n in notes} == {model_id}
    model = pkg["models"][str(model_id)]
    assert model["name"] == "AnkiForgeAI nb"
    assert [f["name"] for f in model["flds"]] == field_names("nb")
    assert model["sortf"] == 0
    assert model["css"] == lang["note_type"]["css"]

    deck_id = bd.deck_id("Norsk::Mat")
    assert pkg["decks"][str(deck_id)]["name"] == "Norsk::Mat"
    assert pkg["card_decks"] == {deck_id}

    assert notes[0]["tags"] == ["textbook", "kap1", "topic::food", "level::a1", "pos::noun"]
    assert notes[1]["tags"] == ["pos::verb"]
    assert notes[2]["tags"] == ["topic::food", "pos::noun"]

    guid = genanki.guid_for("ankiforgeai", "nb", "nb-food-001")
    assert notes[0]["guid"] == guid
    assert notes[2]["guid"] == genanki.guid_for("ankiforgeai", "nb", "brød", "noun")

    image_name = f"afai_nb_{hashlib.sha1(guid.encode()).hexdigest()[:12]}.jpeg"
    assert list(pkg["media"].values()) == [image_name]
    assert pkg["media_bytes"][image_name] == b"\xff\xd8jpeg"
    assert note_field(notes[0], "nb", "Image") == f'<img src="{image_name}" alt="">'
    assert note_field(notes[0], "nb", "ID") == "nb-food-001"
    assert note_field(notes[2], "nb", "ID") == ""
    assert note_field(notes[1], "nb", "Word") == "spise"


def test_build_leaves_no_temp_files(capsys, tmp_path: Path, monkeypatch) -> None:
    """genanki 0.13 writes collection.anki2 via mkstemp() and never deletes it; the script
    points mkstemp at its own temp dir so the file goes away with it."""
    made: list[Path] = []
    real_mkstemp = tempfile.mkstemp

    def recording_mkstemp(*args: Any, **kwargs: Any) -> tuple[int, str]:
        fd, name = real_mkstemp(*args, **kwargs)
        made.append(Path(name))
        return fd, name

    monkeypatch.setattr(tempfile, "mkstemp", recording_mkstemp)
    saved_tempdir = tempfile.tempdir
    path = write_cards(tmp_path, _deck_cards())
    assert run(capsys, str(path), "--language", "nb", "--out", str(tmp_path / "d.apkg"))[0] == 0

    assert made, "genanki no longer uses mkstemp; drop the workaround in build()"
    assert [p for p in made if p.exists()] == []
    assert tempfile.tempdir == saved_tempdir


def test_rebuild_keeps_guids(capsys, tmp_path: Path) -> None:
    cards = _deck_cards()
    first = tmp_path / "a.apkg"
    second = tmp_path / "b.apkg"
    path = write_cards(tmp_path, cards)
    assert run(capsys, str(path), "--language", "nb", "--out", str(first))[0] == 0

    cards[0]["translation"] = "молоко (новый перевод)"
    path = write_cards(tmp_path, cards)
    assert run(capsys, str(path), "--language", "nb", "--out", str(second))[0] == 0

    before, after = read_apkg(first)["notes"], read_apkg(second)["notes"]
    assert [n["guid"] for n in before] == [n["guid"] for n in after]
    assert note_field(after[0], "nb", "Translation") == "молоко (новый перевод)"
    assert note_field(before[0], "nb", "Translation") == "молоко"


def test_guid_depends_on_language() -> None:
    card = bd.Card(index=1, word="hus", translation="дом", pos="noun", id="x1")
    assert bd.note_guid(card, "nb") != bd.note_guid(card, "de")


def test_default_out_is_sanitised_deck_name(capsys, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    path = write_cards(tmp_path, [VALID])
    code, summary, _ = run(capsys, str(path), "--language", "nb", "--deck", 'Norsk::Mat: "A2"?')
    assert code == 0
    assert summary["apkg"] == str((tmp_path / "Norsk - Mat A2.apkg").resolve())
    assert (tmp_path / "Norsk - Mat A2.apkg").is_file()

    code, summary, _ = run(capsys, str(path), "--language", "de")
    assert summary["deck"] == "Deutsch"
    assert summary["apkg"] == str((tmp_path / "Deutsch.apkg").resolve())


def test_empty_deck_part_is_an_error(capsys, tmp_path: Path) -> None:
    path = write_cards(tmp_path, [VALID])
    code, _, err = run(capsys, str(path), "--language", "nb", "--deck", "Norsk::")
    assert code == 1
    assert "--deck" in err


def test_voice_without_audio_warns(capsys, tmp_path: Path) -> None:
    path = write_cards(tmp_path, [VALID])
    out = tmp_path / "x.apkg"
    code, summary, _ = run(
        capsys, str(path), "--language", "nb", "--out", str(out), "--voice", "male"
    )
    assert code == 0
    assert summary["warnings"] == ["--voice has no effect without --audio"]


def test_script_runs_standalone_with_utf8_output(tmp_path: Path) -> None:
    path = write_cards(tmp_path, [{"word": "spise", "translation": "есть", "pos": "verb"}])
    result = subprocess.run(
        [sys.executable, str(SCRIPT), str(path), "--language", "nb", "--deck", "Norsk::Våren"],
        cwd=tmp_path,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    summary = json.loads(result.stdout.decode("utf-8"))
    assert summary["deck"] == "Norsk::Våren"
    assert Path(summary["apkg"]).resolve() == (tmp_path / "Norsk - Våren.apkg").resolve()


# ───────────── --audio ─────────────


class FakeEdgeTTS:
    """Stands in for the edge_tts module: records calls, fails on chosen texts."""

    def __init__(self, fail_on: tuple[str, ...] = ()) -> None:
        self.calls: list[tuple[str, str]] = []
        self.fail_on = set(fail_on)
        self.active = 0
        self.peak = 0

    def module(self) -> types.ModuleType:
        fake = self

        class Communicate:
            def __init__(self, text: str, voice: str) -> None:
                self.text = text
                fake.calls.append((text, voice))

            async def save(self, path: str) -> None:
                fake.active += 1
                fake.peak = max(fake.peak, fake.active)
                try:
                    await asyncio.sleep(0.01)
                    if self.text in fake.fail_on:
                        raise RuntimeError("synthesis failed")
                    Path(path).write_bytes(b"ID3" + self.text.encode())
                finally:
                    fake.active -= 1

        module = types.ModuleType("edge_tts")
        module.Communicate = Communicate  # type: ignore[attr-defined]
        return module


def _audio_cards() -> list[dict]:
    words = ["hus", "bil", "feil", "båt", "tog", "fly", "sko"]
    cards = [{"id": i, "word": w, "translation": "x", "pos": "noun"} for i, w in enumerate(words)]
    cards.append({"id": 99, "word": "å spise", "translation": "есть", "pos": "verb"})
    return cards


def test_audio(capsys, tmp_path: Path, monkeypatch) -> None:
    fake = FakeEdgeTTS(fail_on=("feil",))
    monkeypatch.setitem(sys.modules, "edge_tts", fake.module())
    path = write_cards(tmp_path, _audio_cards())
    out = tmp_path / "audio.apkg"

    code, summary, _ = run(
        capsys, str(path), "--language", "nb", "--out", str(out), "--audio", "--voice", "male"
    )
    assert code == 0
    assert summary["audio"] == 7
    assert summary["warnings"] == [
        'card 3 ("feil"): audio failed (RuntimeError: synthesis failed); no audio'
    ]
    assert {voice for _, voice in fake.calls} == {"nb-NO-FinnNeural"}
    assert ("spise", "nb-NO-FinnNeural") in fake.calls  # å stripped, as the CLI does
    assert 1 < fake.peak <= 4

    pkg = read_apkg(out)
    assert len(pkg["media"]) == 7
    for note in pkg["notes"]:
        audio = note_field(note, "nb", "Audio")
        word = note_field(note, "nb", "Word")
        if word == "feil":
            assert audio == ""
            continue
        name = f"afai_nb_{hashlib.sha1(note['guid'].encode()).hexdigest()[:12]}.mp3"
        assert audio == f"[sound:{name}]"
        assert name in pkg["media"].values()
        assert pkg["media_bytes"][name].startswith(b"ID3")


def test_audio_default_voice_is_from_language(capsys, tmp_path: Path, monkeypatch) -> None:
    fake = FakeEdgeTTS()
    monkeypatch.setitem(sys.modules, "edge_tts", fake.module())
    path = write_cards(tmp_path, [{"word": "Haus", "translation": "дом", "pos": "noun"}])
    code, summary, _ = run(
        capsys, str(path), "--language", "de", "--out", str(tmp_path / "x.apkg"), "--audio"
    )
    assert code == 0 and summary["audio"] == 1
    assert fake.calls == [("Haus", "de-DE-KatjaNeural")]


def test_audio_failing_everywhere_is_one_warning(capsys, tmp_path: Path, monkeypatch) -> None:
    cards = _audio_cards()
    fake = FakeEdgeTTS(fail_on=tuple(c["word"].removeprefix("å ") for c in cards))
    monkeypatch.setitem(sys.modules, "edge_tts", fake.module())
    path = write_cards(tmp_path, cards)
    out = tmp_path / "x.apkg"
    code, summary, _ = run(capsys, str(path), "--language", "nb", "--out", str(out), "--audio")
    assert code == 0
    assert summary["audio"] == 0
    assert len(summary["warnings"]) == 1
    assert summary["warnings"][0].startswith("audio failed for all 8 cards")
    assert read_apkg(out)["media"] == {}


def test_audio_without_edge_tts_exits_with_hint(capsys, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setitem(sys.modules, "edge_tts", None)  # makes `import edge_tts` fail
    path = write_cards(tmp_path, [VALID])
    out = tmp_path / "x.apkg"
    code, _, err = run(capsys, str(path), "--language", "nb", "--out", str(out), "--audio")
    assert code == 1
    assert "uv run --with edge-tts" in err and "pip install edge-tts" in err
    assert not out.exists()


# ───────────── --anki-connect ─────────────


class FakeUrlopen:
    def __init__(self, response: Any = None, error: Exception | None = None) -> None:
        self.response = response
        self.error = error
        self.requests: list[tuple[str, dict, float]] = []

    def __call__(self, request: urllib.request.Request, timeout: float) -> io.BytesIO:
        assert isinstance(request.data, bytes)
        self.requests.append((request.full_url, json.loads(request.data), timeout))
        if self.error is not None:
            raise self.error
        return io.BytesIO(json.dumps(self.response).encode())


def test_anki_connect_import(capsys, tmp_path: Path, monkeypatch) -> None:
    fake = FakeUrlopen({"result": True, "error": None})
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    path = write_cards(tmp_path, [VALID])
    out = tmp_path / "x.apkg"

    code, summary, _ = run(
        capsys, str(path), "--language", "nb", "--out", str(out), "--anki-connect"
    )
    assert code == 0
    assert summary["anki_connect"] == {
        "url": "http://127.0.0.1:8765",
        "imported": True,
        "error": None,
    }
    assert summary["warnings"] == []
    url, body, timeout = fake.requests[0]
    assert url == "http://127.0.0.1:8765"
    assert body == {"action": "importPackage", "version": 6, "params": {"path": summary["apkg"]}}
    assert Path(body["params"]["path"]).is_absolute()
    assert timeout == 30


def test_anki_connect_custom_url(capsys, tmp_path: Path, monkeypatch) -> None:
    fake = FakeUrlopen({"result": True, "error": None})
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    path = write_cards(tmp_path, [VALID])
    args = ["--language", "nb", "--out", str(tmp_path / "x.apkg")]
    code, summary, _ = run(capsys, str(path), *args, "--anki-connect", "100.64.0.5:8765")
    assert code == 0
    assert fake.requests[0][0] == "http://100.64.0.5:8765"
    assert summary["anki_connect"]["imported"] is True


def test_anki_connect_unreachable(capsys, tmp_path: Path, monkeypatch) -> None:
    fake = FakeUrlopen(error=urllib.error.URLError("connection refused"))
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    path = write_cards(tmp_path, [VALID])
    out = tmp_path / "x.apkg"

    code, summary, _ = run(
        capsys, str(path), "--language", "nb", "--out", str(out), "--anki-connect"
    )
    assert code == 0
    assert out.is_file()
    result = summary["anki_connect"]
    assert result["imported"] is False
    assert "connection refused" in result["error"]
    assert len(summary["warnings"]) == 1
    assert "readable by the Anki process" in summary["warnings"][0]
    assert str(out.resolve()) in summary["warnings"][0]


def test_anki_connect_error_result(capsys, tmp_path: Path, monkeypatch) -> None:
    fake = FakeUrlopen({"result": None, "error": "collection is not available"})
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    path = write_cards(tmp_path, [VALID])
    out = tmp_path / "x.apkg"

    code, summary, _ = run(
        capsys, str(path), "--language", "nb", "--out", str(out), "--anki-connect"
    )
    assert code == 0
    assert out.is_file()
    assert summary["anki_connect"]["error"] == "collection is not available"
    assert summary["anki_connect"]["imported"] is False
    assert len(summary["warnings"]) == 1
