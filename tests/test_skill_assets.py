"""The skill's generated copies (skills/ankiforgeai/assets, reference/prompts) match their sources.

The skill is installed without the rest of the repo, so it carries copies of the language
profiles, the note type and the prompts. Editing languages/, prompts/ or anki/notetype.py
without rerunning scripts/export_skill_assets.py would ship a skill that builds cards
differently from the CLI — this test turns that into a red CI run.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load_exporter():
    spec = importlib.util.spec_from_file_location(
        "export_skill_assets", ROOT / "scripts" / "export_skill_assets.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_generated_skill_files_are_up_to_date() -> None:
    exporter = _load_exporter()
    problems = exporter.check(exporter.render())
    assert problems == [], "\n".join([*problems, "Run: python scripts/export_skill_assets.py"])


def test_every_language_profile_ships_with_the_skill() -> None:
    exporter = _load_exporter()
    shipped = sorted(p.stem for p in exporter.ASSETS_DIR.glob("*.json"))
    assert shipped == exporter.language_codes()


def test_note_type_ids_are_distinct_and_in_genanki_range() -> None:
    exporter = _load_exporter()
    ids = []
    for path in exporter.ASSETS_DIR.glob("*.json"):
        note_type = json.loads(path.read_text(encoding="utf-8"))["note_type"]
        assert (1 << 30) <= note_type["model_id"] < (1 << 31)
        ids.append(note_type["model_id"])
    assert len(ids) == len(set(ids))
