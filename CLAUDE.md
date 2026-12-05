# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project

**AnkiForgeAI** — multilingual vocabulary pipeline: ingest words → enrich with grammar → generate media → push to Anki. Target language is configurable via `language:` in `config.yaml` and `languages/{code}/language.yaml` profiles (built-in: `nb` Norwegian Bokmål, `de` German, `en` English, `es` Spanish — see `languages/`). Three names, on purpose: PyPI/distribution name `ankiforgeai`, CLI command `ankiforgeai`, Python import package `ankicards` (kept for backwards compat, predates the rename).

Primary workflow: user speaks Russian in VS Code chat, Claude invokes CLI commands and shows results. Example: «сгенерируй 20 слов по теме одежда A2» → `ankiforgeai ingest topic "одежда" --count 20 --level A2`.

## Commands

```bash
# Install
uv pip install -e ".[dev]"

# CLI entry point (script name is `ankiforgeai`, package/import name is `ankicards`)
ankiforgeai ingest topic "еда" --count 20 --level A2
ankiforgeai ingest url https://...
ankiforgeai review
ankiforgeai review html     # страница ревью со всеми фото и аудио одним файлом
ankiforgeai review html --status approved   # перечитать уже принятое, статус не меняя
                            # (open — дефолт: review+pending; ещё pushed/skipped/suspended/all)
ankiforgeai review accept --verified <id>...   # + тег verified::<дата>, «проверил лично»;
                            # флаг, а не дефолт — accept зовут и скрипты. Интерактивный
                            # `review` и страница `review html` ставят его сами
ankiforgeai enrich topics  # разложить по темам слова, пришедшие без неё или с
                           # придуманной на ходу («еда-и-напитки» рядом с
                           # mat-og-drikke). Справочник = темы, уже встречающиеся
                           # в базе + extra_topics из languages/{code}/language.yaml
                           # (там же пояснения к ним для модели). Тема не из
                           # справочника отбрасывается, null оставляет как было
ankiforgeai enrich pronunciation   # догон транскрипции по всей накопленной базе
ankiforgeai enrich examples        # догон примера с переводом
                           # Обе — LLM, но батчами с записью после каждого куска:
                           # обрыв не отменяет сделанное, повторный запуск
                           # продолжает с того же места. --chunk N (размер батча),
                           # --limit N (пробный прогон), --status, --dry-run.
                           # Статус карточки не меняют — это дозаполнение полей
                           # (для уже отправленных: --status pushed, потом update)
ankiforgeai push            # итог делит не отправленное на «в колоде уже есть заметка с таким Word»
                            # (омонимы, #84; audit-действие push_duplicate) и прочие ошибки (push_failed);
                            # --json: + duplicates / failures. Карточки остаются approved
ankiforgeai update          # дописать в уже отправленные заметки то, что появилось в
                            # базе после push (enrich по pushed-карточкам). Пишет только
                            # пустые в заметке поля (непустое не трогает — его могли
                            # поправить в Anki) и недостающие теги (addTags, ничего не
                            # снимает). Тема, расходящаяся с базой (`topic::` тег или
                            # поле Topic), только в отчёт. Аудио/фото заливает как push
                            # и пишет имя, которое вернул Anki; нет файла — поле пустое,
                            # в отчёт. Пропавшие из Anki заметки — в отчёт. Статус не
                            # меняет, audit_log `anki_update` на карточку.
                            # --dry-run, --limit N (заметок с изменениями), --json
ankiforgeai sync            # только Anki → база (anki_cache), в Anki не пишет
ankiforgeai stats           # also prints the DB path (`db_path` in --json)
ankiforgeai doctor          # consistency check: enrich/images config toggles vs actual card data;
                            # also flags cards of any status whose date_added isn't YYYY-MM-DD
                            # (issue #82; the reason carries a ready UPDATE). New bases refuse
                            # such a value via CHECK, existing ones are not rebuilt; reads accept
                            # a timestamp, an unparseable value raises db.CorruptCardError
ankiforgeai duplicates      # read-only: cards sharing a word inside one language (issue #86), split into
                            # "merge" (translations match after normalisation / share a `,`-`;` meaning)
                            # and "homonym"; skipped excluded; --language/-l (default all), --json; exit 0
ankiforgeai delete <id> [<id> ...]  # permanently delete cards, frees their id for reuse (irreversible)
ankiforgeai setup           # interactive wizard: pick language, provider, Anki URL → writes config.yaml

# Setup (run after install; safe to re-run)
ankiforgeai init                    # creates the SQLite schema + the LanguageCard note type in Anki
                                     # (the only command that creates a missing DB — see Config)
                                     # (name comes from languages/{language}/language.yaml anki.note_type,
                                     #  must match anki.note_type in config.yaml; requires Anki running
                                     #  with AnkiConnect for the note-type half). If the note type already
                                     # exists, re-running pushes the current front/back templates + CSS
                                     # (updateModelTemplates/updateModelStyling) instead of a no-op — rerun
                                     # after editing anki/notetype.py to sync the card design. Field-list
                                     # changes (anki.fields in language.yaml) are NOT synced this way —
                                     # init only warns on drift (notetype.diff_fields); renaming/removing
                                     # a field in an existing Note Type is a manual Anki Browse operation
                                     # (data loss risk), never done automatically.

# Dev
ruff check src/
ruff format src/
mypy src/
pytest tests/
pytest tests/test_dedupe.py::test_exact_match_returns_merge  # single test
```

## Architecture

Data flows through stages; each stage produces `list[Card]` with increasingly populated fields:

```
Ingest (url / topic)          → Card(status=pending, word, pos, translation)
   ↓
Dedupe (rapidfuzz)            → Decision(new | review | merge | skip)
   ↓                            review/merge → status=review, waits for Review
Enrich (grammar/example)      → Card + forms, example, example_translation
   ↓
Media (edge-tts / image provider) → Card + audio, image (filenames only)
   ↓
DB save                       → status=approved
   ↓
Push → AnkiConnect addNote    → status=pushed, anki_note_id filled
   ↓  (later: enrich on pushed cards fills more fields in SQLite only)
Update → notesInfo + multi    → empty note fields / missing tags filled; status unchanged
```

Review can interrupt at any stage — user sees pending/review cards and accepts/edits/rejects.

`push` creates a note once and never revisits it. `sync` goes the other way only
(Anki → `anki_cache` + detection of notes deleted in Anki) and never writes to Anki.
So anything an `enrich` command fills in for an already-pushed card stays in SQLite
until `update` carries it over — and `update` only adds (empty fields, missing tags),
never overwrites or removes, since the note may have been edited in Anki (principle 1).

## Implementation status

**Fully implemented.** All modules contain real code, not stubs. See each module's docstring for details.

## Key modules

| Module | Purpose |
|---|---|
| `models.py` | `Card`, `NounForms`/`VerbForms`/`AdjectiveForms`, `Decision`, `Status` enum |
| `config.py` | Loads `config.yaml` + `.env`; all config objects are Pydantic, cached |
| `db.py` | `Database` class — SQLite with `connect()` context manager. `insert_card`/`update_card` take their columns from `Card.model_fields` (issue #81; `update_card` skips `_IMMUTABLE_ON_UPDATE` = id/language/source/date_added). A new `Card` field needs a column in `SCHEMA`, an `ALTER TABLE` in `_migrate` for existing bases, and a read in `_row_to_card` — `tests/test_db_roundtrip.py` fails until the column and the read exist (it runs on a fresh base, so the `ALTER` is not covered) |
| `pipeline.py` | Orchestrator `run_ingest_pipeline()` and `push_approved()`; shared `enrich_and_generate_media()` also used by `review/interactive.py` accept path |
| `dedupe.py` | `check_card()` → fuzzy match via rapidfuzz; `judge_review()` → LLM adjudicates ambiguous matches; thresholds in `config.yaml` |
| `anki/connect.py` | Async HTTP client for AnkiConnect API (port 8765) |
| `anki/update.py` | `ankiforgeai update`: SQLite → existing Anki notes. `plan_note_update()` compares a card with its `notesInfo` (empty-field rule mirrors Anki's own `field_is_empty`), then one `multi` per chunk for `updateNoteFields`/`addTags` |
| `anki/notetype.py` | LanguageCard note type definition: 12 fields, HTML/CSS templates |
| `ingest/topic.py` | Calls Claude with `prompts/topic_words.md` → `list[Card]` |
| `enrich/grammar.py` | Calls Claude with `prompts/grammar_forms.md` → populates `card.forms` |
| `enrich/pos.py` | Доопределение части речи у карточек, которым её не дал источник (`prompts/pos_classify.md`): от неё зависят и формы (INFLECTED_POS), и картинки (`images.only_for_pos`), и тег `pos::` в Anki |
| `enrich/topics.py` | Раскладка по темам (тег `topic::` в Anki): справочник = темы из базы + `extra_topics` профиля, ничего не выдумывает — тему вне справочника отбрасывает |
| `enrich/backfill.py` | Догон одной enrich-стадии по всей базе: режет карточки на куски, шлёт по одному LLM-вызову на кусок и пишет результат сразу — в отличие от `pipeline._run_enrich_stage`, где вся пачка идёт одним вызовом и обрыв теряет всё |
| `media/tts.py` | edge-tts → `{card.id}_{card.language}.mp3` in `media/audio/` |
| `media/images.py` | Provider from `images.provider` (unsplash/pexels/pixabay/openverse) → `{card.id}.jpg` in `media/images/` (nouns only) |
| `duplicates.py` | Read-only scan of the base against itself: groups cards by normalised word per language (reuses `dedupe._normalize` + `lemma_prefixes`), classifies merge candidate vs likely homonym |
| `review/html_report.py` | Самодостаточная HTML-страница ревью: фото и mp3 вшиты как data: URI, на выходе — готовые `review skip/accept` для терминала |

## Public agent skill (`skills/ankiforgeai/`)

A second, self-contained way to make cards, published for other people (`npx skills add
k0bad/AnkiForgeAi`, Claude Code `/plugin` via `.claude-plugin/marketplace.json`). Not the
same thing as `.claude/skills/ankiforgeai-cli/`, which drives this checkout's CLI and is marked
`metadata.internal: true`. The two need different `name`s: agentskill.sh scans every SKILL.md
in the repo, ignores `internal` and merges same-named skills into one listing. In the public skill the agent writes the cards JSON itself and
`skills/ankiforgeai/scripts/build_deck.py` (stdlib + genanki, no `ankicards` import) builds
the `.apkg`. Installers copy only the skill folder, so:

- `assets/languages/*.json` and `prompts/` are **generated** from `languages/`,
  `prompts/` and `anki/notetype.py` by `scripts/export_skill_assets.py`. Never edit them by
  hand; after changing a source, rerun the script. `tests/test_skill_assets.py` fails while
  they are stale. Keep the skill's files at most two levels below its folder
  (`prompts/{code}/x.md`): agentskill.sh drops deeper ones.
- `build_deck.py` re-implements `card_to_anki_fields`; `tests/test_skill_build_deck.py`
  compares the two for every language, so a change to a resolver in `notetype.py` needs the
  same change in the script.
- Note type and deck ids are hashes of their names, and note guids come from the card's
  `id` (else language + word + pos), so re-importing a deck updates notes in place.
| `review/interactive.py` | rich + questionary terminal UI; `accept` batches enrich/media via `pipeline.enrich_and_generate_media()` at session end |

## Principles

1. **Source of truth is Anki**, not SQLite. SQLite is staging + audit + dedup cache.
2. **Card ID** is stored in the Anki note field `ID` and in `anki_note_id` in SQLite.
3. **All LLM calls go through `llm.py`**, provider selected by `llm.provider` in `config.yaml`: `openrouter` (OpenAI-compatible SDK, default), `anthropic` (Claude SDK), or `claude_cli` (headless `claude -p` subprocess, no key needed — reuses the local `claude login`; shares that login's rate limit/quota with interactive Claude Code usage, so it's for occasional manual generation, not high-volume cron). No local models — "no local models" means no local *inference* (Ollama/llama.cpp etc.); `claude_cli` still calls the real first-party Claude service, just through a different local transport/auth than the other two providers.
4. **Prompts in `languages/{code}/prompts/*.md`**, falling back to top-level `prompts/*.md` — edit them to improve card quality without touching Python. No hardcoded per-language prompt text in Python (see `enrich/translation.py` for the pattern).
5. **All DB operations in transactions** via `Database.connect()` context manager.
6. **Media filenames are deterministic**: `{card.id}_{card.language}.mp3`, `{card.id}.jpg`. Store filename only, not path. But `card.id` is unique only *within one SQLite base*, while Anki's `collection.media` is a single flat folder for the whole collection — two bases give two different files named `1_nb.mp3`. So `store_media` uploads with `deleteExisting: false` and `push` puts the **returned** name into the note; never assume the name you asked for is the name Anki used. (Before the `--language` flag, the suffix was hardcoded `_nb` for every language — cards pushed before that fix keep their old filename regardless of their actual language; only new audio uses the real language code.)
7. **Target language is per-profile**, not hardcoded. Currently `nb`/`de`/`en`/`es`; Nynorsk not supported within `nb`.

## Config

`config.yaml` is the main config; `.env` holds secrets (see `.env.example`).

Where they are looked up — `config.PROJECT_ROOT`, which also anchors the relative `paths:` (`data/`, `media/`) — is decided at import (issue #83), first match wins:
1. `ANKIFORGEAI_ROOT` environment variable, if set (relative values resolve against cwd);
2. the checkout the package was imported from (a `languages/` dir next to `src/`);
3. cwd — a PyPI install, no checkout around the package.

Case 2 ties the data to the *source*, not to cwd: under `PYTHONPATH=<worktree>/src`, or an editable install pointing at another checkout, every command silently reads that checkout's `config.yaml` and base. Set `ANKIFORGEAI_ROOT` to pin the root. Every command warns on stderr when cwd holds its own `config.yaml` that isn't being read (`config.shadowed_cwd_config`). There is no `--project-root` flag: `log.py` loads `config.yaml` at import, before a typer callback could switch roots. `languages/`/`prompts/` missing under the root fall back to the copies shipped with the code (inside the wheel, or the checkout root for an editable install).

Only `ankiforgeai init` creates a missing SQLite base (`setup` gets it through `init`). Every other command stops with exit 1, naming the path and pointing at `init` — `cli._open_db` opens with `Database(path, create=False)`, which raises `DatabaseNotFoundError` without touching the disk. A base silently created at the wrong path used to look like "0 cards". `Database()` itself still defaults to `create=True`, so tests and `scripts/` opening a temporary or fresh base need nothing extra. `stats` and `doctor` print the DB path (`db_path` in their `--json`), and so does every `--dry-run`.

Key settings to know:
- `language: nb` — active language profile, must match a `languages/{code}/` directory. Every data-touching command (`ingest`, `review`, `enrich`, `push`, `update`, `sync`, `delete`, `stats`, `doctor`, `init`) also takes a per-invocation `--language`/`-l` override (issue #63) — cards, dedupe, review listings, and Anki push/sync are all scoped by language (via `Card.language` and a `language` column on `cards`/`anki_cache`), so `nb` and `de` vocab can coexist in one local DB without cross-contaminating dedupe or accidentally pushing the wrong language. `stats`/`doctor` default to a combined all-languages view when `--language` is omitted; everything else defaults to `cfg.language`. No single command fans out to multiple languages at once yet (`ingest topic ... --languages nb,de`) — still one language per invocation, just without hand-editing `config.yaml` between runs.
- `anki.deck_rules` — which deck each card goes to on `push` (issue #85). The default deck is the language profile's `anki.deck_name` (falling back to `config.yaml`'s); rules route sets elsewhere permanently: `- { source: "bildetema:*", deck: Bildetema }`, `- { topic: "kap*", deck: "Norsk::Læreboka" }`. `source`/`topic` are case-sensitive fnmatch globs (both given = both must match), first matching rule wins, optional `language:` scopes a rule to one profile (`config.DeckRule`, extra keys forbidden, a rule with neither `source` nor `topic` is a config error). `source` values: `topic-gen` (`ingest topic`), `url:<address>` (`ingest url`), `manual`/`lesson`/`wordlist-import`/`excel`/`excel:<sheet>` (hand imports), `bildetema:V0001` (per-record suffix) — suffixed sources need a glob, exact `bildetema` matches nothing. `push` creates missing decks; `push --deck NAME` overrides everything for one run. `sync` and `check_level_progress` cover the default deck + every rule deck for the language (`AnkiConfig.decks`), deduping by id since `deck:Norsk` also matches `Norsk::Læreboka`; sync doesn't treat a note that merely left those decks (rule removed) as deleted — it checks `notesInfo` first
- `ui_language: ru` — back-of-card label language (`ru` or `en`; see `config.EN_BACK_LABELS`)
- `transcription: practical | ipa` — pronunciation hint style: `practical` (Cyrillic respelling, default) or `ipa` (International Phonetic Alphabet); picks between `languages/{code}/prompts/russian_pronunciation.md` and `ipa_pronunciation.md`
- `llm.provider` / `llm.model`: default is `openrouter` / `deepseek/deepseek-v4-flash`; set `provider: anthropic` + a `claude-*` model to use Claude via API, or `provider: claude_cli` + a model alias (`sonnet`/`opus`/`haiku`) to use the local `claude` CLI instead — no `.env` key, see `llm.py::_call_claude_cli` and `llm.claude_cli_timeout_seconds`
- `dedupe.fuzzy_threshold_review: 85` — score ≥ 85 → mandatory review; 70–84 → semiauto. Before comparing, `dedupe._normalize` strips a leading token listed in the profile's `lemma_prefixes` (`languages/{code}/language.yaml`; `nb`: `å en ei et ei/en`) — textbook lists write `ei/en seng` / `å spise`, the base stores `seng` / `spise`
- `dedupe.ai_adjudication: true` — for fuzzy matches, ask the LLM whether it's a real duplicate before falling back to human review (`dedupe.judge_review`, `prompts/dedupe_judge.md`); `dedupe.judge_model` optionally pins a cheaper/faster model for just that call (empty = `llm.model`, same provider)
- `tts.voice_female` / `tts.voice_male` — come from the active language profile by default (`languages/{code}/language.yaml` → `tts:`); override in `config.yaml` to pin a different voice
- `images.provider: unsplash | pexels | pixabay | openverse` — search backend for `media/images.py`; matching API key goes in `.env` (`UNSPLASH_ACCESS_KEY` / `PEXELS_API_KEY` / `PIXABAY_API_KEY`), `openverse` needs none
- `images.fallback_providers: [pexels, pixabay, openverse]` — providers to try in order if `images.provider` returns nothing (empty/no key/403/429/5xx); set to `[]` to disable and use only `images.provider`
- `images.only_for_pos: [noun]` — images generated only for nouns
- `enrich.grammar` / `enrich.examples` / `enrich.pronunciation` — toggle individual enrichment stages (set by `ankiforgeai setup`)
- `concurrency: 5` — how many cards `enrich_and_generate_media` processes in parallel for the non-batched per-card stages (translation, TTS, image search/download); grammar/examples/pronunciation are already single batch LLM calls and unaffected. Raise for faster ingest, lower if an image provider's rate limit gets hit

## Code conventions

- `from __future__ import annotations` in every file.
- Async for HTTP/TTS/LLM I/O (`anki/connect.py`, `media/tts.py`, `llm.py`). `db.py` uses synchronous
  `sqlite3` directly, called blocking from async code — not a genuine async DB layer despite the
  pipeline functions calling it being `async def`.
- Pydantic v2 for models and config.
- `structlog` for logging (JSON + human-readable).
- `ruff` line-length 100, selects E/F/I/N/UP/B/SIM.
- `pytest-asyncio` with `asyncio_mode = "auto"`.

## What NOT to do

- No local model *inference* in this pipeline (no Ollama/llama.cpp/etc.). `claude_cli`
  (see Principles #3) is not an exception to this — it's a transport/auth variant of the
  real first-party Claude service, not a local model.
- No file paths in DB — filenames only.
- No MCP wrappers yet.
- No CSV export as priority — push via AnkiConnect is the main path.

## Security

- **Never read `.env` files** — do not open, cat, or display `.env` or any file containing secrets (API keys, tokens, passwords).
- **Never output secrets** — do not print, log, or include in responses any value loaded from `.env`, even partially or masked.
- `.env.example` (no real values) is the only secrets-related file that may be read or shown.
- If a task requires a secret, ask the user to confirm it is set in the environment — do not read the file to verify.
