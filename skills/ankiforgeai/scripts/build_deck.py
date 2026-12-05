#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["genanki>=0.13.1"]
# ///
"""Build an Anki .apkg deck from a JSON array of vocabulary cards.

Part of the AnkiForgeAI agent skill. The model running the skill writes the cards itself
(format: reference/card-format.md); this script validates them, renders the note fields
exactly like the ankiforgeai CLI does, and writes a package with genanki. Optionally it
adds edge-tts pronunciation audio and asks a running Anki (AnkiConnect) to import it.

    build_deck.py CARDS.json --language CODE [--deck NAME] [--out PATH.apkg]
                  [--audio] [--voice {female,male}] [--anki-connect [URL]]

Self-contained on purpose: the skill folder is installed without the rest of the repo, so
only the standard library and genanki are used (edge-tts is imported only with --audio).
Language data comes from assets/languages/{code}.json, generated from the CLI's language
profiles and note type by scripts/export_skill_assets.py in the repository.

On success one JSON object is printed to stdout; problems go to stderr, exit code 1.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import difflib
import hashlib
import http.client
import json
import shutil
import sys
import tempfile
import urllib.error
import urllib.request
import zlib
from dataclasses import dataclass, field
from html import escape
from pathlib import Path
from typing import Any

try:
    import genanki
except ImportError:  # reported by main() with an install hint
    genanki = None

ASSETS_DIR = Path(__file__).resolve().parents[1] / "assets" / "languages"

POS_VALUES = (
    "noun",
    "verb",
    "adj",
    "adv",
    "pron",
    "prep",
    "conj",
    "interj",
    "num",
    "phrase",
    "other",
)
LEVELS = ("a1", "a2", "b1", "b2", "c1", "c2")
KNOWN_KEYS = (
    "word",
    "translation",
    "pos",
    "pronunciation",
    "example",
    "example_translation",
    "forms",
    "level",
    "topic",
    "tags",
    "image",
    "id",
)
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".bmp", ".avif"}

# Same prefixes as the CLI's default `tags:` section (config.yaml.example).
TOPIC_TAG_PREFIX = "topic"
LEVEL_TAG_PREFIX = "level"
POS_TAG_PREFIX = "pos"

GUID_NAMESPACE = "ankiforgeai"
DEFAULT_ANKI_CONNECT_URL = "http://127.0.0.1:8765"
ANKI_CONNECT_TIMEOUT = 30
TTS_CONCURRENCY = 4
TTS_TIMEOUT = 60.0
EDGE_TTS_HINT = (
    "--audio needs the edge-tts package: run with "
    '"uv run --with edge-tts build_deck.py ..." or install it with "pip install edge-tts"'
)
GENANKI_HINT = (
    "this script needs the genanki package: run it with "
    '"uv run build_deck.py ..." or install it with "pip install genanki"'
)


class BuildError(Exception):
    """Input that cannot be built. `problems` holds one line per problem."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("\n".join(problems))
        self.problems = problems


@dataclass
class Card:
    """One validated card. `index` is its 1-based position in CARDS.json."""

    index: int
    word: str
    translation: str
    pos: str
    pronunciation: str | None = None
    example: str | None = None
    example_translation: str | None = None
    forms: dict[str, str | None] | None = None
    level: str | None = None
    topic: str | None = None
    tags: list[str] = field(default_factory=list)
    image: Path | None = None
    id: str | None = None

    @property
    def label(self) -> str:
        return f"card {self.index} ({_show(self.word)})"


# ───────────── language data ─────────────


def available_languages() -> list[str]:
    return sorted(p.stem for p in ASSETS_DIR.glob("*.json"))


def load_language(code: str) -> dict[str, Any]:
    """The language asset: POS labels, form keys, gender labels, voices, note type."""
    path = ASSETS_DIR / f"{code}.json"
    if not path.is_file():
        known = ", ".join(available_languages()) or "none"
        raise BuildError([f'unknown language "{code}"; available: {known}'])
    lang = json.loads(path.read_text(encoding="utf-8"))
    unknown = [f["source"] for f in lang["note_type"]["fields"] if f["source"] not in _RESOLVERS]
    if unknown:
        raise BuildError([f"{path.name}: unknown field sources {unknown}; update this script"])
    return lang


# ───────────── validation ─────────────


def _show(value: Any) -> str:
    """A value as it would appear in JSON, for messages."""
    text = json.dumps(value, ensure_ascii=False)
    return text if len(text) <= 60 else text[:57] + "..."


def _json_type(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    return "object"


def _has_space(text: str) -> bool:
    return any(ch.isspace() for ch in text)


class _Collector:
    """Errors in order; warnings merged when several cards share the same message."""

    def __init__(self) -> None:
        self.errors: list[str] = []
        self._warnings: dict[str, list[tuple[int, str]]] = {}

    def error(self, label: str, message: str) -> None:
        self.errors.append(f"{label}: {message}")

    def warn(self, index: int, label: str, message: str) -> None:
        self._warnings.setdefault(message, []).append((index, label))

    def warnings(self) -> list[str]:
        out = []
        for message, where in self._warnings.items():
            if len(where) == 1:
                out.append(f"{where[0][1]}: {message}")
            else:
                out.append(f"cards {', '.join(str(i) for i, _ in where)}: {message}")
        return out


def _required_text(item: dict, key: str, label: str, col: _Collector) -> str | None:
    value = item.get(key)
    if value is None:
        col.error(label, f'"{key}" is missing (required)')
    elif not isinstance(value, str):
        col.error(label, f'"{key}" must be a string, got {_json_type(value)}')
    elif not value.strip():
        col.error(label, f'"{key}" is empty')
    else:
        return value
    return None


def _optional_text(item: dict, key: str, label: str, col: _Collector) -> str | None:
    """null and "" both mean "not set"."""
    value = item.get(key)
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        col.error(label, f'"{key}" must be a string, got {_json_type(value)}')
        return None
    return value


def _validate_card(
    index: int, item: Any, lang: dict, base_dir: Path, col: _Collector
) -> Card | None:
    if not isinstance(item, dict):
        col.error(f"card {index}", f"must be a JSON object, got {_json_type(item)}")
        return None
    word_value = item.get("word")
    label = (
        f"card {index} ({_show(word_value)})"
        if isinstance(word_value, str) and word_value.strip()
        else f"card {index}"
    )
    before = len(col.errors)
    code = lang["code"]

    for key in item:
        if key not in KNOWN_KEYS:
            close = difflib.get_close_matches(key, KNOWN_KEYS, n=1)
            hint = f' (did you mean "{close[0]}"?)' if close else ""
            col.warn(index, label, f'unknown key "{key}" ignored{hint}')

    word = _required_text(item, "word", label, col)
    translation = _required_text(item, "translation", label, col)

    pos = item.get("pos")
    if pos is None:
        col.error(label, f'"pos" is missing (required; one of {", ".join(POS_VALUES)})')
    elif pos not in POS_VALUES:
        col.error(label, f"pos {_show(pos)} is not one of {', '.join(POS_VALUES)}")

    pronunciation = _optional_text(item, "pronunciation", label, col)
    example = _optional_text(item, "example", label, col)
    example_translation = _optional_text(item, "example_translation", label, col)

    level = _optional_text(item, "level", label, col)
    if level is not None:
        if level.lower() in LEVELS:
            level = level.lower()
        else:
            col.error(label, f"level {_show(level)} is not one of {', '.join(LEVELS)}")

    topic = _optional_text(item, "topic", label, col)
    if topic is not None and _has_space(topic):
        fixed = "-".join(topic.split())
        col.error(
            label,
            f"topic {_show(topic)} must not contain spaces (it becomes the tag "
            f'{TOPIC_TAG_PREFIX}::<topic>); use e.g. "{fixed}"',
        )

    tags: list[str] = []
    raw_tags = item.get("tags")
    if raw_tags is not None:
        if not isinstance(raw_tags, list):
            col.error(label, f'"tags" must be an array of strings, got {_json_type(raw_tags)}')
        else:
            for tag in raw_tags:
                if not isinstance(tag, str) or not tag.strip():
                    col.error(label, f"tag {_show(tag)} must be a non-empty string")
                elif _has_space(tag):
                    fixed = "-".join(tag.split())
                    col.error(
                        label, f'tag {_show(tag)} must not contain spaces; use e.g. "{fixed}"'
                    )
                else:
                    tags.append(tag)

    image: Path | None = None
    image_value = _optional_text(item, "image", label, col)
    if image_value is not None:
        path = Path(image_value).expanduser()
        if not path.is_absolute():
            path = base_dir / path
        if path.is_file():
            image = path.resolve()
            if image.suffix.lower() not in IMAGE_SUFFIXES:
                col.warn(
                    index,
                    label,
                    f"image {_show(image_value)} does not have an image file extension; "
                    "Anki may not display it",
                )
        else:
            col.error(label, f"image {_show(image_value)} not found (looked for {path})")

    card_id: str | None = None
    raw_id = item.get("id")
    if raw_id is not None and raw_id != "":
        if isinstance(raw_id, bool) or not isinstance(raw_id, (str, int)):
            col.error(label, f'"id" must be a string or an integer, got {_json_type(raw_id)}')
        else:
            card_id = str(raw_id)

    forms: dict[str, str | None] | None = None
    raw_forms = item.get("forms")
    if raw_forms is not None:
        if not isinstance(raw_forms, dict):
            col.error(label, f'"forms" must be an object, got {_json_type(raw_forms)}')
        else:
            bad = [k for k, v in raw_forms.items() if v is not None and not isinstance(v, str)]
            for key in bad:
                col.error(
                    label,
                    f"forms.{key} must be a string, got {_json_type(raw_forms[key])}",
                )
            if not bad:
                forms = dict(raw_forms)
            if pos in POS_VALUES and raw_forms:
                schema = [f["key"] for f in lang["forms"].get(pos, [])]
                if not schema:
                    col.warn(index, label, f"forms ignored: {pos} has no forms in {code}")
                else:
                    for key in raw_forms:
                        if key not in schema:
                            col.warn(
                                index,
                                label,
                                f'forms key "{key}" is not a {code} {pos} form, ignored '
                                f"(expected: {', '.join(schema)})",
                            )

    if len(col.errors) > before or word is None or translation is None:
        return None
    return Card(
        index=index,
        word=word,
        translation=translation,
        pos=pos,
        pronunciation=pronunciation,
        example=example,
        example_translation=example_translation,
        forms=forms,
        level=level,
        topic=topic,
        tags=tags,
        image=image,
        id=card_id,
    )


def validate(
    raw: Any, lang: dict, base_dir: Path | None = None
) -> tuple[list[Card], list[str], list[str]]:
    """Check the parsed CARDS.json. Returns (cards, errors, warnings); build only if no errors.

    Every problem is collected, not just the first, so one rerun can fix them all.
    """
    if not isinstance(raw, list):
        return [], [f"top level must be a JSON array of card objects, got {_json_type(raw)}"], []
    if not raw:
        return [], ["the array is empty: there are no cards to build"], []
    base_dir = base_dir or Path.cwd()
    col = _Collector()
    cards = []
    for index, item in enumerate(raw, start=1):
        card = _validate_card(index, item, lang, base_dir, col)
        if card is not None:
            cards.append(card)
    _check_identities(cards, lang["code"], col)
    return cards, col.errors, col.warnings()


def _check_identities(cards: list[Card], code: str, col: _Collector) -> None:
    """Two cards with one guid would become one note; same word+pos twice is a likely mixup."""
    by_guid: dict[str, Card] = {}
    by_word: dict[tuple[str, str], list[Card]] = {}
    for card in cards:
        guid = note_guid(card, code)
        first = by_guid.get(guid)
        if first is None:
            by_guid[guid] = card
            by_word.setdefault((card.word.strip().casefold(), card.pos), []).append(card)
        elif card.id is not None and first.id == card.id:
            col.error(
                card.label,
                f"id {_show(card.id)} is already used by {first.label}; ids must be unique "
                "within the file",
            )
        elif card.id is None and first.id is None:
            col.error(
                card.label,
                f"same word and pos as {first.label}, so both would become one note. If it is "
                "a repeat, remove it; if they are homonyms, add a short hint in the target "
                'language to "word" (e.g. "tak (innvendig)" vs "tak (på huset)"), or give '
                'each card its own "id"',
            )
        else:
            col.error(
                card.label,
                f'has the same identity as {first.label}; give each card its own "id"',
            )
    for group in by_word.values():
        if len(group) > 1:
            first = group[0]
            for card in group[1:]:
                col.warn(
                    card.index,
                    card.label,
                    f"same word and pos as {first.label}, so both fronts look the same. If it "
                    "is a repeat, remove it; if they are homonyms, add a short hint in the "
                    'target language to "word" (e.g. "tak (innvendig)")',
                )


# ───────────── identity, tags, media names ─────────────


def note_guid(card: Card, code: str) -> str:
    """Stable note identity: re-importing the same card updates the note in place."""
    if card.id is not None:
        return genanki.guid_for(GUID_NAMESPACE, code, str(card.id))
    return genanki.guid_for(GUID_NAMESPACE, code, card.word, card.pos)


def card_tags(card: Card) -> list[str]:
    """Card.auto_tags of the CLI with its default prefixes, minus the source:: tag."""
    tags = list(card.tags)
    if card.topic:
        tags.append(f"{TOPIC_TAG_PREFIX}::{card.topic}")
    if card.level:
        tags.append(f"{LEVEL_TAG_PREFIX}::{card.level}")
    tags.append(f"{POS_TAG_PREFIX}::{card.pos}")
    return list(dict.fromkeys(tags))


def deck_id(name: str) -> int:
    """Stable id in genanki's recommended range, computed like the note type ids."""
    return (1 << 30) + zlib.crc32(name.encode("utf-8")) % (1 << 30)


def media_name(code: str, guid: str, suffix: str) -> str:
    """A collection-unique media file name. Anki keeps all media of all decks in one flat
    folder, so the user's own file names (or 1.mp3) could overwrite another deck's file."""
    return f"afai_{code}_{hashlib.sha1(guid.encode('utf-8')).hexdigest()[:12]}{suffix}"


def default_out(deck_name: str) -> Path:
    name = deck_name.replace("::", " - ")
    name = "".join(ch for ch in name if ch not in '<>:"/\\|?*' and ord(ch) >= 32)
    name = name.strip(" .") or "deck"
    return Path.cwd() / f"{name}.apkg"


def pronounceable_text(card: Card) -> str:
    """The word without the Norwegian infinitive marker, as the CLI's tts does."""
    text = card.word.strip()
    if card.pos == "verb" and text.lower().startswith("å "):
        return text[2:]
    return text


# ───────────── note fields (mirror src/ankicards/anki/notetype.py) ─────────────


def _gender_label(value: Any, lang: dict) -> str:
    if not value:
        return ""
    return lang["gender_labels"].get(str(value), str(value))


def _forms_grid_html(card: Card, lang: dict) -> str:
    if not card.forms:
        return ""
    schema = lang["forms"].get(str(card.pos), [])
    if not schema:
        return ""
    cells = []
    for field_def in schema:
        key = field_def["key"]
        label = field_def["label"]
        value = card.forms.get(key)
        if value is None or value == "":
            continue
        if key == "gender":
            value = _gender_label(value, lang)
        cells.append(
            f'<div class="form-cell"><span class="fl">{escape(str(label))}</span> '
            f'<span class="fv">{escape(str(value))}</span></div>'
        )
    return "".join(cells)


def _pos_pill_html(card: Card, lang: dict) -> str:
    if not card.pos:
        return ""
    slug = escape(card.pos)
    label = escape(lang["pos_labels"].get(card.pos, card.pos))
    return f'<span class="pos-pill pos-{slug}">{label}</span>'


def _image_html(name: str | None) -> str:
    return f'<img src="{escape(name)}" alt="">' if name else ""


def _audio_html(name: str | None) -> str:
    return f"[sound:{name}]" if name else ""


_RESOLVERS: dict[str, Any] = {
    "word": lambda c, lang, m: escape(c.word),
    "pronunciation": lambda c, lang, m: escape(c.pronunciation or ""),
    "translation": lambda c, lang, m: escape(c.translation),
    "example": lambda c, lang, m: escape(c.example or ""),
    "example_translation": lambda c, lang, m: escape(c.example_translation or ""),
    "pos_pill_html": lambda c, lang, m: _pos_pill_html(c, lang),
    "forms_grid_html": lambda c, lang, m: _forms_grid_html(c, lang),
    "image_html": lambda c, lang, m: _image_html(m.get("image")),
    "audio_html": lambda c, lang, m: _audio_html(m.get("audio")),
    "level": lambda c, lang, m: escape(c.level.upper() if c.level else ""),
    "topic": lambda c, lang, m: escape(c.topic or ""),
    "id": lambda c, lang, m: str(c.id) if c.id is not None else "",
}


def render_fields(
    card: Card, lang: dict, media_names: dict[str, str | None] | None = None
) -> dict[str, str]:
    """Note fields in note-type order, byte for byte what `ankiforgeai push` sends.

    `media_names` maps "image"/"audio" to the file names inside the package. Text is
    HTML-escaped; only the POS pill, forms grid, <img> and [sound:] are markup.
    """
    media = media_names or {}
    return {
        f["name"]: _RESOLVERS[f["source"]](card, lang, media) for f in lang["note_type"]["fields"]
    }


# ───────────── audio ─────────────


def _load_edge_tts() -> Any:
    try:
        import edge_tts
    except ImportError:
        return None
    return edge_tts


def synthesize_audio(
    jobs: list[tuple[str, Path]], voice: str, edge_tts: Any
) -> list[BaseException | None]:
    """Run edge-tts for each (text, path), at most TTS_CONCURRENCY at a time.

    Returns one entry per job: None on success, the exception otherwise. A failed job
    never stops the others.
    """

    async def run() -> list[BaseException | None]:
        semaphore = asyncio.Semaphore(TTS_CONCURRENCY)

        async def one(text: str, path: Path) -> BaseException | None:
            async with semaphore:
                try:
                    communicate = edge_tts.Communicate(text, voice)
                    await asyncio.wait_for(communicate.save(str(path)), TTS_TIMEOUT)
                    if not path.is_file() or path.stat().st_size == 0:
                        raise RuntimeError("edge-tts wrote no audio")
                except Exception as exc:
                    path.unlink(missing_ok=True)
                    return exc
                return None

        return list(await asyncio.gather(*(one(text, path) for text, path in jobs)))

    return asyncio.run(run())


def _describe(exc: BaseException) -> str:
    text = str(exc)
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


# ───────────── AnkiConnect ─────────────


def import_via_anki_connect(url: str, apkg: Path) -> dict[str, Any]:
    """Ask a running Anki to import the package. Never raises; the result says what happened."""
    if "://" not in url:
        url = "http://" + url
    payload = {"action": "importPackage", "version": 6, "params": {"path": str(apkg)}}
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=ANKI_CONNECT_TIMEOUT) as response:
            body = json.loads(response.read().decode("utf-8"))
    except urllib.error.URLError as exc:
        return {"url": url, "imported": False, "error": f"cannot reach AnkiConnect: {exc.reason}"}
    except (OSError, ValueError, http.client.HTTPException) as exc:
        return {"url": url, "imported": False, "error": _describe(exc)}
    if not isinstance(body, dict) or "result" not in body:
        return {"url": url, "imported": False, "error": f"unexpected response: {_show(body)}"}
    if body.get("error"):
        return {"url": url, "imported": False, "error": str(body["error"])}
    return {"url": url, "imported": True, "error": None}


# ───────────── build ─────────────


def read_cards(path: Path) -> Any:
    if not path.is_file():
        raise BuildError([f"{path}: file not found"])
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except UnicodeDecodeError as exc:
        raise BuildError([f"{path}: not UTF-8 text ({exc.reason})"]) from exc
    except json.JSONDecodeError as exc:
        raise BuildError(
            [f"{path}: not valid JSON: {exc.msg} at line {exc.lineno} column {exc.colno}"]
        ) from exc


def build(
    cards_path: Path | str,
    language: str,
    *,
    deck: str | None = None,
    out: Path | str | None = None,
    audio: bool = False,
    voice: str | None = None,
    anki_connect: str | None = None,
    log: Any = None,
) -> dict[str, Any]:
    """Validate CARDS.json, write the .apkg, optionally import it. Returns the summary.

    Raises BuildError (one line per problem) when nothing could be built.
    """
    log = log or (lambda message: print(message, file=sys.stderr))
    cards_path = Path(cards_path).expanduser().resolve()
    lang = load_language(language)
    code = lang["code"]
    note_type = lang["note_type"]

    raw = read_cards(cards_path)
    cards, errors, warnings = validate(raw, lang, cards_path.parent)

    deck_name = lang["deck_name"] if deck is None else deck
    if not deck_name.strip() or any(not part.strip() for part in deck_name.split("::")):
        errors.append(f"--deck {_show(deck_name)}: deck name (and each ::part) must not be empty")

    edge_tts = None
    if audio:
        edge_tts = _load_edge_tts()
        if edge_tts is None:
            errors.append(EDGE_TTS_HINT)
    elif voice is not None:
        warnings.append("--voice has no effect without --audio")

    if errors:
        raise BuildError(errors)

    out_path = Path(out).expanduser() if out is not None else default_out(deck_name)
    out_path = (Path.cwd() / out_path).resolve()
    if out_path.suffix.lower() != ".apkg":
        warnings.append(f"{out_path.name}: Anki imports only files ending in .apkg")

    model = genanki.Model(
        note_type["model_id"],
        note_type["name"],
        fields=[{"name": f["name"]} for f in note_type["fields"]],
        templates=[
            {"name": t["name"], "qfmt": t["qfmt"], "afmt": t["afmt"]}
            for t in note_type["templates"]
        ],
        css=note_type["css"],
        sort_field_index=0,
    )
    anki_deck = genanki.Deck(deck_id(deck_name), deck_name)
    guids = {card.index: note_guid(card, code) for card in cards}

    with tempfile.TemporaryDirectory(prefix="ankiforgeai-") as tmp:
        tmp_dir = Path(tmp)
        media: dict[int, dict[str, str | None]] = {card.index: {} for card in cards}
        media_files: list[str] = []

        for card in cards:
            if card.image is not None:
                name = media_name(code, guids[card.index], card.image.suffix.lower())
                shutil.copyfile(card.image, tmp_dir / name)
                media[card.index]["image"] = name
                media_files.append(str(tmp_dir / name))

        if audio:
            tts = lang["tts"]
            choice = (voice or tts.get("default_voice") or "female").lower()
            voice_name = tts["voice_male"] if choice == "male" else tts["voice_female"]
            log(f"Generating audio for {len(cards)} cards with {voice_name}...")
            jobs = [
                (pronounceable_text(c), tmp_dir / media_name(code, guids[c.index], ".mp3"))
                for c in cards
            ]
            results = synthesize_audio(jobs, voice_name, edge_tts)
            failed = [(c, exc) for c, exc in zip(cards, results, strict=True) if exc is not None]
            if failed and len(failed) == len(cards) and len(cards) > 1:
                warnings.append(
                    f"audio failed for all {len(cards)} cards ({_describe(failed[0][1])}); "
                    "the deck has no audio. edge-tts needs network access to Microsoft's "
                    "speech service"
                )
            else:
                for card, exc in failed:
                    warnings.append(f"{card.label}: audio failed ({_describe(exc)}); no audio")
            for card, (_, path), exc in zip(cards, jobs, results, strict=True):
                if exc is None:
                    media[card.index]["audio"] = path.name
                    media_files.append(str(path))

        for card in cards:
            fields = render_fields(card, lang, media[card.index])
            anki_deck.add_note(
                genanki.Note(
                    model=model,
                    fields=[fields[f["name"]] for f in note_type["fields"]],
                    tags=card_tags(card),
                    guid=guids[card.index],
                )
            )

        # genanki 0.13 builds collection.anki2 in tempfile.mkstemp() and never deletes it,
        # so every build would leave a file in the system temp dir. Point mkstemp at our
        # own temp dir for the call: the file then goes away with it.
        saved_tempdir = tempfile.tempdir
        try:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            tempfile.tempdir = tmp
            genanki.Package(anki_deck, media_files=media_files).write_to_file(str(out_path))
        except OSError as exc:
            raise BuildError([f"cannot write {out_path}: {_describe(exc)}"]) from exc
        finally:
            tempfile.tempdir = saved_tempdir

    n_audio = sum(1 for m in media.values() if m.get("audio"))
    n_images = sum(1 for m in media.values() if m.get("image"))
    log(f"Wrote {out_path} ({len(cards)} notes, {n_audio} audio, {n_images} images)")

    anki_result = None
    if anki_connect is not None:
        anki_result = import_via_anki_connect(anki_connect, out_path)
        if not anki_result["imported"]:
            warnings.append(
                f"AnkiConnect import at {anki_result['url']} failed ({anki_result['error']}). "
                f"The deck is still at {out_path}: import it by double-clicking it or with "
                "File > Import in Anki. AnkiConnect opens the file itself, so the path must be "
                "readable by the Anki process (same machine, not inside a sandbox)"
            )

    return {
        "apkg": str(out_path),
        "deck": deck_name,
        "note_type": note_type["name"],
        "notes": len(cards),
        "audio": n_audio,
        "images": n_images,
        "warnings": warnings,
        "anki_connect": anki_result,
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="build_deck.py",
        description="Build an Anki .apkg deck from a JSON array of AnkiForgeAI cards.",
    )
    parser.add_argument("cards", metavar="CARDS.json", help="JSON array of cards")
    parser.add_argument(
        "--language", required=True, choices=available_languages(), help="target language code"
    )
    parser.add_argument("--deck", help="deck name (default: the language's deck); A::B = subdeck")
    parser.add_argument("--out", metavar="PATH.apkg", help="output file (default: <deck>.apkg)")
    parser.add_argument("--audio", action="store_true", help="add edge-tts pronunciation audio")
    parser.add_argument("--voice", choices=("female", "male"), help="audio voice")
    parser.add_argument(
        "--anki-connect",
        nargs="?",
        const=DEFAULT_ANKI_CONNECT_URL,
        default=None,
        metavar="URL",
        help=f"import into a running Anki via AnkiConnect (default {DEFAULT_ANKI_CONNECT_URL})",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if genanki is None:
        print(GENANKI_HINT, file=sys.stderr)
        return 1
    try:
        summary = build(
            args.cards,
            args.language,
            deck=args.deck,
            out=args.out,
            audio=args.audio,
            voice=args.voice,
            anki_connect=args.anki_connect,
        )
    except BuildError as exc:
        for problem in exc.problems:
            print(problem, file=sys.stderr)
        return 1
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def _utf8_streams() -> None:
    """Card text is any script (å, ü, Cyrillic). On Windows a piped stdout/stderr uses the
    ANSI code page, which cannot encode most of it; agents read the pipes as UTF-8."""
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(AttributeError, ValueError, OSError):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")


if __name__ == "__main__":
    _utf8_streams()
    sys.exit(main())
