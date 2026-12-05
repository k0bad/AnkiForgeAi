"""Issue #83: корень проекта и отсутствующая база.

Корень (config.yaml, .env, data/, media/) выводился только из расположения пакета,
а `Database(path)` молча заводила пустую схему по любому пути. Вместе это давало
«0 карточек» без единого намёка, какую базу команда открыла. Здесь проверяется:
ANKIFORGEAI_ROOT главнее догадок, команды кроме init не создают базу, путь к базе
виден в stats/doctor/--dry-run, а чужой config.yaml в cwd вызывает предупреждение.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

import ankicards
from ankicards import cli
from ankicards import config as config_module
from ankicards.anki.connect import AnkiConnectError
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
)
from ankicards.db import Database, DatabaseNotFoundError
from ankicards.models import POS, Card, Status

runner = CliRunner()


def _flat(text: str) -> str:
    """Rich переносит длинные строки по ширине терминала — путь может разъехаться."""
    return "".join(text.split())


def _make_config(tmp_path: Path) -> Config:
    data = tmp_path / "data"
    return Config(
        language="nb",
        paths=PathsConfig(
            db=data / "ankicards.db",
            logs_dir=data / "logs",
            audio_dir=tmp_path / "media" / "audio",
            images_dir=tmp_path / "media" / "images",
            prompts_dir=tmp_path / "prompts",
        ),
        anki=AnkiConfig(),
        dedupe=DedupeConfig(ai_adjudication=False),
        ingest=IngestConfig(),
        llm=LLMConfig(),
        tts=TTSConfig(),
        images=ImagesConfig(enabled=False),
        review=ReviewConfig(),
        enrich=EnrichConfig(),
        logging=LoggingConfig(),
        tags=TagsConfig(),
    )


@pytest.fixture
def cfg(tmp_path: Path) -> Iterator[Config]:
    """Config с базой в tmp_path, видимый всем get_config() — и в cli, и глубже."""
    cfg = _make_config(tmp_path)
    config_module.set_config_override(cfg)
    try:
        yield cfg
    finally:
        config_module.clear_config_override()


# ─── 1. ANKIFORGEAI_ROOT ───


def test_env_var_wins_over_package_checkout(tmp_path: Path) -> None:
    checkout = tmp_path / "checkout"
    (checkout / "languages").mkdir(parents=True)
    data_root = tmp_path / "data-root"

    root, source = config_module.resolve_project_root(
        env={"ANKIFORGEAI_ROOT": str(data_root)}, source_root=checkout, cwd=tmp_path
    )

    assert root == data_root.resolve()
    assert source == "env"


def test_relative_env_var_is_resolved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)

    root, _ = config_module.resolve_project_root(
        env={"ANKIFORGEAI_ROOT": "."}, source_root=tmp_path / "nowhere"
    )

    assert root == tmp_path.resolve()
    assert root.is_absolute()


def test_blank_env_var_falls_back_to_package_checkout(tmp_path: Path) -> None:
    checkout = tmp_path / "checkout"
    (checkout / "languages").mkdir(parents=True)

    root, source = config_module.resolve_project_root(
        env={"ANKIFORGEAI_ROOT": "  "}, source_root=checkout, cwd=tmp_path
    )

    assert (root, source) == (checkout, "package")


def test_no_checkout_falls_back_to_cwd(tmp_path: Path) -> None:
    """Установка из PyPI: рядом с пакетом нет languages/ — корень в cwd, как и было."""
    root, source = config_module.resolve_project_root(
        env={}, source_root=tmp_path / "site-packages", cwd=tmp_path
    )

    assert (root, source) == (tmp_path, "cwd")


def test_env_var_sets_project_root_at_import(tmp_path: Path) -> None:
    """Сквозная проверка: PROJECT_ROOT вычисляется при импорте, поэтому — отдельный
    процесс. PYTHONPATH на тот же пакет, что импортирован здесь, а не на venv."""
    package_parent = Path(ankicards.__file__).resolve().parents[1]
    env = {
        **os.environ,
        "ANKIFORGEAI_ROOT": str(tmp_path),
        "PYTHONPATH": str(package_parent),
    }
    code = (
        "from ankicards import config\n"
        "print(config.PROJECT_ROOT)\n"
        "print(config.PROJECT_ROOT_SOURCE)\n"
        "print(config.DEFAULT_CONFIG_PATH)\n"
    )

    proc = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", code],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )

    root, source, config_path = proc.stdout.splitlines()
    assert Path(root) == tmp_path.resolve()
    assert source == "env"
    assert Path(config_path) == tmp_path.resolve() / "config.yaml"


def test_shipped_language_profiles_are_found_without_checkout_root() -> None:
    """ANKIFORGEAI_ROOT может указывать на каталог с одними данными — профили языков
    тогда берутся из копии, приехавшей с кодом (wheel или корень checkout'а)."""
    assert (config_module.BUNDLED_LANGUAGES_DIR / "nb" / "language.yaml").is_file()
    assert config_module.BUNDLED_PROMPTS_DIR.is_dir()


# ─── 2. Отсутствующая база не создаётся ───


def test_database_without_create_refuses_missing_file(tmp_path: Path) -> None:
    path = tmp_path / "data" / "ankicards.db"

    with pytest.raises(DatabaseNotFoundError) as excinfo:
        Database(path, create=False)

    assert excinfo.value.path == path
    assert not path.exists()
    assert not path.parent.exists()  # и каталог data/ не заводится


def test_database_without_create_opens_existing_file(tmp_path: Path) -> None:
    path = tmp_path / "cards.db"
    Database(path)  # по умолчанию create=True — как было

    db = Database(path, create=False)

    assert db.get_by_status(Status.PENDING) == []


@pytest.mark.parametrize(
    "args",
    [
        ["stats"],
        ["stats", "--json"],
        ["doctor"],
        ["review", "list"],
        ["review", "skip", "1"],
        ["enrich", "examples", "--dry-run"],
        ["push"],
        ["migrate-ids"],
    ],
)
def test_data_commands_stop_on_missing_db(cfg: Config, args: list[str]) -> None:
    result = runner.invoke(cli.app, args)

    assert result.exit_code == 1, result.output
    assert _flat(str(cfg.paths.db)) in _flat(result.output)
    assert "ankiforgeaiinit" in _flat(result.output)
    assert not cfg.paths.db.exists()
    assert not cfg.paths.db.parent.exists()


class _OfflineAnki:
    def __init__(self, cfg: Any, deck: str | None = None) -> None:
        pass

    async def ensure_deck(self) -> None:
        raise AnkiConnectError("offline")


def test_init_still_creates_missing_db(cfg: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "AnkiConnect", _OfflineAnki)

    result = runner.invoke(cli.app, ["init"])

    assert result.exit_code == 0, result.output
    assert cfg.paths.db.is_file()


# ─── 3. Путь к базе виден ───


def test_stats_json_adds_db_path_and_keeps_existing_keys(cfg: Config) -> None:
    db = Database(cfg.paths.db)
    db.insert_card(Card(language="nb", word="hus", pos=POS.NOUN, translation="дом"))

    result = runner.invoke(cli.app, ["stats", "--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    for key in [s.value for s in Status] + ["anki_cache", "streak_days", "total_words"]:
        assert key in payload
    assert payload["pending"] == 1
    assert payload["db_path"] == str(cfg.paths.db)


def test_stats_and_doctor_print_db_path(cfg: Config) -> None:
    Database(cfg.paths.db)

    for args in (["stats"], ["doctor"]):
        result = runner.invoke(cli.app, args)
        assert result.exit_code == 0, result.output
        assert _flat(str(cfg.paths.db)) in _flat(result.stdout)


def test_doctor_json_adds_db_path(cfg: Config) -> None:
    Database(cfg.paths.db)

    result = runner.invoke(cli.app, ["doctor", "--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["problems"] == []
    assert payload["db_path"] == str(cfg.paths.db)


def test_enrich_dry_run_prints_db_path(cfg: Config) -> None:
    Database(cfg.paths.db)

    result = runner.invoke(cli.app, ["enrich", "examples", "--dry-run"])

    assert result.exit_code == 0, result.output
    assert _flat(str(cfg.paths.db)) in _flat(result.stdout)


# ─── 4. Предупреждение о config.yaml в cwd ───


def test_shadowed_cwd_config_detects_other_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config_module, "PROJECT_ROOT", tmp_path / "elsewhere")
    (tmp_path / "config.yaml").write_text("language: nb\n", encoding="utf-8")

    assert config_module.shadowed_cwd_config(tmp_path) == tmp_path / "config.yaml"


def test_shadowed_cwd_config_quiet_when_cwd_is_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config_module, "PROJECT_ROOT", tmp_path)
    (tmp_path / "config.yaml").write_text("language: nb\n", encoding="utf-8")

    assert config_module.shadowed_cwd_config(tmp_path) is None


def test_shadowed_cwd_config_quiet_without_cwd_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config_module, "PROJECT_ROOT", tmp_path / "elsewhere")

    assert config_module.shadowed_cwd_config(tmp_path) is None


def test_cli_warns_on_stderr_when_cwd_config_is_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cwd = tmp_path / "other-checkout"
    cwd.mkdir()
    (cwd / "config.yaml").write_text("language: nb\n", encoding="utf-8")
    monkeypatch.setattr(config_module, "PROJECT_ROOT", tmp_path / "package-root")
    monkeypatch.chdir(cwd)

    # Колбэк приложения срабатывает до разбора аргументов подкоманды — значит, и на
    # --help; базу и конфиг такой вызов не трогает.
    result = runner.invoke(cli.app, ["stats", "--help"])

    assert result.exit_code == 0, result.output
    assert "ANKIFORGEAI_ROOT" in result.stderr
    assert _flat(str(cwd / "config.yaml")) in _flat(result.stderr)
    assert "ANKIFORGEAI_ROOT" not in result.stdout


def test_cli_warning_keeps_json_stdout_clean(
    cfg: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    Database(cfg.paths.db)
    cwd = tmp_path / "other-checkout"
    cwd.mkdir()
    (cwd / "config.yaml").write_text("language: nb\n", encoding="utf-8")
    monkeypatch.setattr(config_module, "PROJECT_ROOT", tmp_path / "package-root")
    monkeypatch.chdir(cwd)

    result = runner.invoke(cli.app, ["stats", "--json"])

    assert result.exit_code == 0, result.output
    assert "ANKIFORGEAI_ROOT" in result.stderr
    assert json.loads(result.stdout)["db_path"] == str(cfg.paths.db)


def test_cli_quiet_when_cwd_is_project_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "config.yaml").write_text("language: nb\n", encoding="utf-8")
    monkeypatch.setattr(config_module, "PROJECT_ROOT", tmp_path)
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(cli.app, ["stats", "--help"])

    assert result.exit_code == 0, result.output
    assert "ANKIFORGEAI_ROOT" not in result.output
