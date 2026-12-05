# Changelog

All notable changes to AnkiForgeAI will be documented in this file.

## [Unreleased]

### Changed
- The agent skill's prompt copies moved from `skills/ankiforgeai/reference/prompts/{code}/`
  to `skills/ankiforgeai/prompts/{code}/`. agentskill.sh keeps only files up to two levels
  below the skill folder, so its install of the skill came without the prompts.
- The in-repo skill that drives the CLI is now `.claude/skills/ankiforgeai-cli/`, named
  `ankiforgeai-cli`. agentskill.sh reads every SKILL.md in a repo and merged the two
  same-named skills into one listing. `ankiforgeai setup` syncs the trigger phrases at the
  new path.

## [0.6.0] — 2026-12-06

### Added
- Agent Skill in `skills/ankiforgeai/`: a self-contained way to make cards without the CLI,
  a database or an LLM key. The agent running the skill (Claude Code, Codex, Cursor, …)
  writes the cards itself, and `scripts/build_deck.py` turns them into an `.apkg` deck with
  the CLI's card design, optionally with edge-tts audio and a direct import through
  AnkiConnect. Install with `npx skills add k0bad/AnkiForgeAi` or, in Claude Code,
  `/plugin marketplace add k0bad/AnkiForgeAi` (`.claude-plugin/marketplace.json`).
  Installers copy only the skill folder, so it carries generated copies of the language
  profiles, prompts and note type; `scripts/export_skill_assets.py` regenerates them and
  `tests/test_skill_assets.py` fails CI while they are stale. `genanki` joins the `dev` extra.
- `ANKIFORGEAI_ROOT` environment variable pins the project root — where `config.yaml`,
  `.env`, `data/` and `media/` are looked up — ahead of the old inference. That inference
  took the checkout the package was imported from, not the directory the command ran in,
  so worktree code (`PYTHONPATH=<worktree>/src`, or an editable install pointing at
  another checkout) silently read the worktree's config and base. Every command now also
  warns on stderr when the current directory holds a `config.yaml` it is not reading.
  `stats` and `doctor` print the DB path (`db_path` in their `--json`; existing keys
  unchanged), and so does `--dry-run`. Closes #83.
- `ankiforgeai update` — carries into already-pushed Anki notes what the DB learned
  after `push` (issue #80). `push` creates a note once and never revisits it, `sync`
  only goes Anki → DB, and the `enrich` commands deliberately keep card status — so
  forms, a topic, a pronunciation or an example found for a pushed card stayed in
  SQLite and never reached the deck, where they are actually looked at.
  The defaults are additive only, because the note may have been edited in Anki and
  Anki is the source of truth: a field is written only when it is empty in the note
  (by Anki's own definition, so a `<br>` left by the editor counts as empty) and
  filled in the DB; a filled field is never overwritten. Tags from `auto_tags()` are
  added when missing and none are removed. A note whose topic in Anki (`topic::` tag
  or Topic field) differs from the card's is listed as a mismatch and left alone,
  tag and field both — a second topic tag or a field arguing with the tag would be
  worse than either. Audio and image are uploaded the same way `push` does
  (`deleteExisting: false`) and the note gets the name Anki returned; a file missing
  on disk leaves the field empty and is reported. Notes deleted in Anki are reported
  and nothing changes for them. Card status never changes; each updated card gets one
  `anki_update` audit_log entry. Reads go `notesInfo` per chunk and writes one `multi`
  per chunk, not a request per field. `--dry-run`, `--limit N` (notes that actually
  change, so a trial run on a mostly up-to-date deck still shows something), `--json`,
  `--language`.
- `anki.deck_rules` in `config.yaml` — permanent deck routing for `push` (#85). One deck
  per language profile was not enough: a base holds sets that live in different decks
  for good (textbook chapters, a picture dictionary), and `push --deck` only separates
  them one run at a time. A rule matches a card on `source` and/or `topic` —
  case-sensitive fnmatch globs, both must match when both are given — and the first
  match wins; no match keeps the profile's deck. `{ source: "bildetema:*", deck:
  Bildetema }` needs the glob: imported sources carry a per-record suffix, so an exact
  `bildetema` matches nothing. An optional `language:` scopes a rule to one profile.
  Unknown keys and a rule with neither `source` nor `topic` are config errors. `push`
  creates every missing deck and records each card's deck in the audit log;
  `push --deck` still overrides everything for one run. `sync` and the level hint after
  `push` now cover the default deck plus every rule deck, counting a note once even
  though `deck:Norsk` also matches `Norsk::Læreboka`. And `sync` no longer takes a note
  that merely left the synced decks — a rule removed, a deck renamed — for one deleted
  in Anki: it asks `notesInfo` first, so dropping a rule cannot delete that deck's
  cards locally and free their ids.
- `ankiforgeai enrich topics` — sorts cards into topics, which is where the `topic::`
  Anki tag comes from. Cards imported from a picture dictionary get theirs for free
  (such a source keeps its own tree, `dyr::fugler`), but a word typed in from a lesson or a
  spreadsheet arrives either with no topic at all or with one invented on the spot
  (`еда-и-напитки` sitting next to the existing `mat-og-drikke`). In Anki's tag tree
  those pile up separately and cannot be sorted alongside anything.
  The catalogue is built from two sources: topics already present in the DB — that is,
  the source dictionary's own tree — plus `extra_topics` from the language profile, for
  what a picture dictionary cannot have in principle. Such a source is a dictionary of
  *nouns*: it has no topic for a verb, an adverb or a preposition, so 74 of the 162
  unsorted cards had nowhere to go. `languages/nb/language.yaml` now adds fourteen:
  `handlinger::*`, `egenskaper`, `småord::*`, `språk-og-skrift`, `butikk-og-handel`,
  `arbeid-og-yrke`, `gård-og-landbruk`, `former-og-figurer`, `bygninger-og-by`. Each
  carries a one-line hint that goes into the prompt — a bare `småord::andre` means
  nothing to a model and collected whatever happened to be left over, and adding the
  hints took accuracy on the same cards from 30 % to 98 %.
  The stage invents nothing. A topic outside the catalogue is dropped rather than
  accepted (it would create a tag-tree branch holding one card that nobody asked for),
  and a word that fits nothing gets `null` and is left exactly as it was: an empty topic
  is better than a forced one, because a person notices the empty one and never notices
  the wrong one. On the existing base it sorted 157 of 162 cards, the remaining five
  declined rather than guessed. Runs on the same chunking as the other backfills.
- `ankiforgeai enrich pronunciation` and `ankiforgeai enrich examples` — backfill a
  single enrich stage across the whole accumulated base, rather than over a fresh batch
  from ingest. The pipeline's own stage (`pipeline._run_enrich_stage`) sends everything
  handed to it in one LLM call, which is right for twenty freshly ingested words and
  wrong for a thousand stored ones: the reply is cut off at the token limit and the
  cards the model never reached stay silently empty.
  So `enrich/backfill.py` splits the work into chunks, sends one call per chunk, and
  **writes each chunk to the DB as it lands** — an interrupted run keeps what it already
  did and re-running continues from there. A failed chunk is reported and skipped
  instead of aborting the run. Neither command changes card status: this is filling in
  fields, and the decision about a card stays with the human.
  `--chunk N` (default 30), `--limit N`, `--status`, `--dry-run`. The default is 30
  rather than "as many as fit" because on `llm.provider=claude_cli` a chunk of 50
  consistently came back as `is_error` after ~180 s — the generation hits a server-side
  ceiling and never completes, and three retries turn that into nine lost minutes per
  chunk. `--limit` counts only cards that still need the stage, so a repeated run moves
  forward instead of spending the quota on cards that are already done.
  The other failure to expect on this provider is a plain `429`: `claude_cli` shares the
  rate limit of the interactive Claude Code login, so a long backfill can run the quota
  out mid-way. It surfaces as a failed chunk (visibly fast — under a second, with
  `api_error_status: 429`, unlike the slow ceiling failure above), nothing is written for
  it, and re-running the same command once the limit resets picks up exactly what is
  still missing.
- `ankiforgeai review html` — a self-contained review page for every `review`/`pending`
  card: photo, headword, forms, example, and an inline player for the audio, all
  embedded as `data:` URIs so the file works offline and can be published as-is. Cards
  are marked for rejection by clicking, and a button assembles the matching
  `review skip ...` / `review accept ...` commands — the page decides nothing itself.
  Reviewing a hundred imported picture cards one at a time in the terminal is the wrong
  shape of tool when the actual question is "does this photo match this word".
- `ankiforgeai review accept --verified` stamps a `verified::<YYYY-MM-DD>` tag on the
  cards it accepts, and that tag travels into Anki with the note — `tag:verified::*`
  then finds everything a human has actually looked at, and a specific date finds what
  was reviewed in one sitting. It is a flag rather than the default because the same
  command is what scripts and AI agents call, and a "I checked this personally" mark
  put there by an automaton would simply be false. The interactive `ankiforgeai review`
  loop passes it on its own (a person is sitting there deciding), and the `review html`
  page emits the flag in the command it assembles, since viewing that page *is* the
  review. Re-accepting a card neither duplicates the tag nor rewrites the first date.

### Changed
- Only `ankiforgeai init` (and `setup`, through it) creates a missing local DB. Every
  other command now stops with exit code 1, naming the path it looked at and pointing at
  `init`, instead of quietly creating an empty schema there — which, at the wrong path,
  reported "0 cards" and left a stray `data/ankicards.db` behind. `migrate-ids` no longer
  reports "already migrated" for a base that does not exist. `Database()` keeps creating
  by default; the CLI opens with `create=False`.
- Dedupe now strips indefinite articles as well as the infinitive marker before
  comparing words, and the list lives in the language profile (`lemma_prefixes` in
  `languages/{code}/language.yaml`; `nb`: `å en ei et ei/en`). A textbook word list
  writes `ei/en seng`, `et egg`, `en kafé`; the picture dictionary already in the base
  has `seng`, `egg`, `kafé` — and only `å ` was being cut, so every such noun sailed
  through as new and had to be caught by hand in review (31 of them in one 458-row
  import). Only a leading token followed by something else is cut, so the numeral `en`
  stays `en`. Profiles for `de`/`en`/`es` get their articles too (`der die das`,
  `to a an the`, `el la los las`); a profile without the key compares literally.
- The card image now appears only on the back. On the front it turned recall into
  recognition: the photo was understood at a glance and the word itself never got
  retrieved. The front keeps word/POS/audio; on the back the image is a real column
  next to the examples/forms panels instead of the 10%-opacity ghost it used to be.
  The "no image" placeholder is gone with it — panels take the full width, which is
  the normal state for every non-noun card. Field slot `front_image` is now `image`
  (only matters for a `language.yaml` that overrides `anki.fields`). Re-run
  `ankiforgeai init` to push the new templates to an existing Note Type.
- `ankiforgeai push --deck NAME` sends one run to a different deck than the language
  profile's. The deck came from `languages/{code}/language.yaml` → `anki.deck_name`
  alone, so material that belongs in its own deck — a picture-dictionary import, a
  textbook chapter — could only be separated by editing a file shared by every run of
  that profile. A top-level deck rather than a subdeck: Anki's `deck:Norsk` matches
  subdecks too, so `Norsk::Extra` would not be isolated from `sync`. An empty value
  means "not given" and leaves the profile's deck in place.
- `ankiforgeai review accept` now enriches in batches (`--batch-size`, default 25)
  instead of handing the whole list to one LLM call. Each enrich stage sends a single
  request covering everything passed to it, and `review html` assembles its accept
  command over the entire reviewed list — so accepting a hundred-plus cards in one go
  would have cost the whole batch its grammatical forms. A batch that fails no longer
  takes the earlier ones with it: cards are saved as each batch finishes.
- `ankiforgeai review edit` can now set `pos`. Part of speech is not always derivable —
  an importer may read it off the article and fall back to an LLM for words that have
  none, and that call can simply fail — and until now a card that came out with the
  wrong `pos` could only be fixed by deleting it and importing the topic again. The value
  is checked against the `POS` enum on the way in: a typo like `adjective` would not have
  troubled the UPDATE, but the card would have stopped loading from the DB afterwards.
  Changing `pos` also clears `forms`, since forms generated for the previous part of
  speech do not describe the new one; the next `accept` regenerates them.
- `Database.update_card()` now writes the `tags` column. It never did, so any tag added
  after ingest — the `verified` one above included — was silently dropped on the next
  save.
- `Database.insert_card()`/`update_card()` derive their column lists from
  `Card.model_fields` instead of hand-written SQL (#81). The UPDATE list had fallen
  behind the model three times — `pos`, `topic`, `image_query`, each written by a later
  enrich stage and each silently lost, with nothing failing. `update_card` now saves
  every field except `id`, `language`, `source` and `date_added`, which are fixed at
  creation; that also covers `word`, `level` and `anki_note_id`, which it never wrote.
  `tests/test_db_roundtrip.py` fills every Card field and checks it survives
  insert → read and update → read, so a field added to `Card` without a column, or
  without a read in `_row_to_card`, fails the suite by name.
- A malformed `cards.date_added` no longer takes every command down with it (#82). A
  timestamp such as `2026-08-17T19:10:51.318000+00:00` was written without complaint —
  the model does not validate assignment, and `datetime` is a subclass of `date` — and
  then `date.fromisoformat` raised inside `get_by_status`, so `stats`, `doctor`,
  `review` and `push` all failed with a bare `ValueError` naming neither the card nor
  the value. Now `insert_card` writes a datetime or timestamp string as its date and
  rejects anything unparseable with a `ValueError` naming the card; reading accepts a
  timestamp, and a truly unparseable value raises `db.CorruptCardError` with the card id
  and the value. New bases get a `CHECK` that the column matches
  `[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]`; existing tables are not rebuilt. `ankiforgeai doctor` reports such rows on any status
  (check `date_added`), with the `UPDATE` that fixes each one in the reason, and names
  an unreadable card instead of printing a traceback.
- `run_ingest_pipeline()` gained `on_accepted` (runs right after INSERT, where cards
  first have an id and therefore deterministic media filenames) and `force_review`
  (accepted cards stay in `review` instead of `approved`).
- The media stage now skips a card whose media file is already on disk, counting it as
  `media_reused` instead of regenerating it. Without this, TTS would overwrite audio a
  source recorded itself and an image search would overwrite its photograph — both
  on import and again on the `review` → `accept` path, which re-runs enrichment.
- `images.fallback_providers` now defaults to `[pexels, pixabay, openverse]` instead of
  `[]` — a noun with no results from `images.provider` (Unsplash's catalog is missing
  many common everyday nouns) now cascades through the other providers before giving up,
  instead of silently staying imageless. `search_images()` also dedupes the provider
  chain so a provider listed both as `images.provider` and in `fallback_providers` isn't
  queried twice. Set `fallback_providers: []` to restore the old single-provider
  behavior. Closes #73 (part 1).
- `ankiforgeai doctor` now reports an image summary line (`found` / `failed_no_result` /
  `skipped_not_noun`) alongside the inconsistency table, and `--json` output is now
  `{"problems": [...], "images": {...}}` instead of a bare list — so `doctor` no longer
  looks clean just because it found zero *inconsistencies* when many nouns simply never
  got a picture. Closes #73 (part 2).

### Fixed
- `ankiforgeai setup` never actually ran `init` before generating the first cards. It
  calls `init` as a plain function, bypassing typer, so the omitted `--language` arrived
  as the `typer.Option(...)` object itself; that is truthy, was taken for a language code,
  and `init` crashed before creating the DB or the Note Type. The wizard caught it and
  reported "couldn't generate cards yet". Every test stubbed `init` out, so none saw it.

## [0.5.0] — 2026-08-18

### Added
- `ankiforgeai stats` now shows a push streak and a total-words counter:
  `db.count_pushed_by_date()` groups `audit_log`'s `push` events by day, and
  `pipeline.compute_streak()` counts consecutive days up to today with >=1 card
  pushed — falling back to counting from yesterday if today's daily-automation run
  hasn't happened yet, so the streak doesn't look broken every morning. Streak is
  based on actual Anki delivery (`audit_log`), not `Card.date_added`, consistent with
  "Anki is the source of truth" (see `CLAUDE.md`). `scripts/daily_topic.py`'s report
  (and `notify/format.py`) now include the streak too. Part of #58.
- `ankiforgeai about` — prints version and links to the repo/roadmap/changelog/issues.
  README's `## Roadmap` gained a `### Coming up` list (the open items from
  `DEVELOPER_GUIDE.md` §10, snapshotted in English) since the existing checklist was
  almost entirely `[x]` and read more like a changelog than a forward-looking roadmap.
  The setup wizard's summary panel now also points to `ankiforgeai about`. Part of #58.
- `ankiforgeai setup` now offers an interactive LLM/image API key entry (written to
  `.env`, masked input via `questionary.password`) followed by an optional "generate
  your first card(s) right now?" step — creates the DB/Note Type, generates a small
  batch (capped at 5) and pushes it to Anki if reachable, all before the wizard exits.
  Best-effort throughout: any failure (bad key, Anki not running, ...) degrades to a
  plain-language status line in the summary panel instead of crashing setup, since
  `config.yaml` is already saved by that point. Previously getting a first card required
  three separate manual commands (`init`, `ingest topic`, plus adding API keys to `.env`
  by hand first). Part of #58.
- `ankiforgeai setup` now offers to register the daily-automation cycle with the OS
  scheduler on the spot (`src/ankicards/scheduler.py`): Task Scheduler on Windows via
  `Register-ScheduledTask -Force` (idempotent re-registration), cron elsewhere via a
  marker-commented `crontab` line (re-running replaces the old entry instead of
  duplicating it). Previously this required manually following `README.md` ->
  `Automated Daily Cycle`, which stays as the manual/inspectable path. Part of #58.
- Fixed dead `ingest.default_count` config: `ankiforgeai ingest topic` was ignoring it
  and always defaulting `--count` to a hardcoded 20 regardless of what `setup`'s "words
  per day" question wrote to `config.yaml`. `--count` now falls back to
  `ingest.default_count` when omitted. Part of #58.
- `llm.provider: claude_cli` — shells out to the local `claude -p` CLI instead of the
  OpenRouter/Anthropic HTTP APIs, reusing an existing `claude login` (Pro/Max
  subscription or `ANTHROPIC_API_KEY` at the Claude Code level) so users without a
  separate `.env` key can still generate cards (`llm.py::_call_claude_cli`,
  `llm.claude_cli_timeout_seconds`). Deliberately skips `--bare` (it requires its own
  `ANTHROPIC_API_KEY` and never reads OAuth, which would defeat the point), so calls
  share rate-limit/quota with interactive Claude Code usage rather than a dedicated
  budget — documented as fine for occasional manual generation, not high-volume cron.
  `ankiforgeai setup` offers it as a third provider choice (PATH check for the `claude`
  binary + a quota-sharing heads-up) and skips the "add your API keys" step when picked;
  README gained a no-subscription walkthrough.
- A themed empty-state placeholder (dashed circle badge + caption) now renders on both
  card faces when `Image` is empty, adapted from the `design_handoff_image_placeholder`
  design into the card's existing color tokens — shows for *any* card without an image,
  not just a failed search on a noun, so verbs/adjectives/adverbs (never searched, per
  `images.only_for_pos`) get a deliberate marker instead of blank space.
- `stats["images"]` (closes #54) is now a `{found, skipped_not_noun, failed_no_result}`
  breakdown instead of a single counter: `notify/format.py`'s report renders it as a
  🖼️ line, and `doctor` surfaces `skipped_not_noun` as a separate informational line
  (not an `Inconsistency` — JSON output/exit code unchanged) via
  `doctor.count_images_skipped_not_noun()`.
- `ingest topic`/`ingest url` now report card counts per CEFR level (total + pushed),
  and `push` hints when a level looks well-reviewed in Anki and it's time to move to
  the next one — thresholds derived from published CEFR vocabulary-size research,
  halved since this deck is only part of a learner's overall exposure.
- `ankiforgeai init` now warns (doesn't auto-fix) when a Note Type's actual field list
  in Anki has drifted from `anki.fields` in `language.yaml` — previously this went
  unnoticed silently since only CSS/templates were kept in sync.
- Direct Telegram backend for notifications (`notify/telegram.py`, closes #55): a
  `type: telegram` channel alongside the existing `webhook`, posting straight to the
  Telegram Bot API `sendMessage` — no n8n/Zapier relay required. Config gets `chat_id`,
  `topic_id` (optional, for forum topics) and `parse_mode` on `NotificationConfig`; the
  bot token lives in `.env` (`NOTIFY_TELEGRAM_TOKEN`, `Secrets.notify_telegram_token`),
  never in the committed `config.yaml`. Both backends can be enabled at once —
  `dispatch()` fans out to every enabled channel independently. `_BACKENDS` now maps
  each type to a `from_entry(NotificationConfig) -> Notifier | None` factory instead of
  a raw class, since construction differs per backend; `format_report()` moved from
  `notify/webhook.py` to `notify/format.py` since both backends render the same
  Telegram-flavored markdown text.
- Windows Task Scheduler support for the daily automation cycle: `scripts/daily_topic.ps1`
  mirrors `daily_topic.sh`'s full cycle (generate → dedupe/enrich → auto-push → notify) for
  environments without bash, documented in `README.md` alongside the existing cron example.
  The webhook URL also gets the same `.env` override treatment as the Telegram token above:
  `NOTIFY_WEBHOOK_URL` takes priority over `notifications[].url` in `config.yaml`, and a
  webhook channel with no URL from either source is skipped (`notify.no_url`) instead of
  failing the run — `WebhookNotifier.from_entry()` mirrors `TelegramNotifier.from_entry()`.

### Changed
- `config.yaml` moved out of git tracking (closes #52): `git pull` was overwriting local settings
  (Anki URL, n8n webhook, dedupe thresholds, image provider) with the repo's defaults. `config.yaml`
  is now in `.gitignore`; the repo ships `config.yaml.example` as the template. One-time setup:
  `cp config.yaml.example config.yaml` (also done automatically by `ankiforgeai setup`). See
  `DEVELOPER_GUIDE.md` §11 for the one-time migration steps on existing checkouts.

### Added
- `ankiforgeai review html --status <what>` — re-read cards that are already decided.
  The page only ever showed `review`/`pending`, which is right for its main job, but
  left no way to look back over accepted cards: the only route was `review resume`,
  which changes their status just to read them. `open` (review+pending) stays the
  default; `approved`, `pushed`, `skipped`, `suspended`, individual statuses and `all`
  are also accepted, and nothing in the DB is touched. Worth having — a typo
  (`холодый`) was found in a card that had already passed a manual pass and carried a
  `verified::` tag.

### Fixed
- `push` no longer lets one deck's media overwrite another's. Media filenames are
  `{card.id}_nb.mp3` / `{card.id}.jpg`, and `card.id` is unique only inside one SQLite
  base — but `collection.media` is a single flat folder shared by the whole Anki
  collection. Two bases therefore produce two different files called `1_nb.mp3`, and
  `storeMediaFile` defaults to `deleteExisting: true`, which silently replaces the one
  already there. Pushing a second base of 1223 cards overwrote the audio of all 297
  notes in the neighbouring deck: the card read `en lue` ("шапка") and played `hvit`.
  Nothing reported an error — both the note and the file existed, they had simply
  stopped belonging to each other.
  `store_media` now sends `deleteExisting: false`, so identical content still lands
  under the same name (re-pushing a card does not multiply files) while diverging
  content is stored beside it under a name carrying its hash. `push_approved` writes
  the name that came *back* into the note instead of the one it asked for — previously
  the return value was discarded, which is what made the note point at the other deck's
  file. Local filenames stay deterministic: `card.audio` / `card.image` are rewritten in
  memory only, and the `UPDATE` after the push touches just `status` and `anki_note_id`.
  The collision is not hypothetical and the fix does not repair what it already broke —
  an affected collection needs its media re-uploaded under names that do not clash.

### Fixed
- The `tags:` section of `config.yaml` now actually does something. `TagsConfig` has
  offered `topic_prefix` / `level_prefix` / `pos_prefix` / `source_prefix` all along, but
  `Card.auto_tags()` wrote `topic::` / `level::` / `pos::` / `source::` as literals and
  never read them — the setting existed with no effect, so renaming a prefix silently
  did nothing. `auto_tags()` now takes the section as an argument and falls back to the
  active config; `push_approved` passes its own `cfg.tags`, so tags are built from the
  same `Config` as the rest of the run, including one overridden by `--language`.
- `Database.update_card` now writes the `topic` column. It was missing for the same
  reason `pos` once was: topic looked like something only the importer set, so the
  UPDATE never listed it. Anything that changes a topic outside of ingest — now
  `enrich topics` — had its result live in the object and die with it, taking the
  `topic::` tag with it.
- Renaming a card's headword through `review edit` no longer leaves fields derived from
  the old word behind. Only `forms` were cleared, and only when `pos` changed — so
  editing `word` kept a paradigm belonging to a different lemma, a transcription reading
  the previous word, and an example sentence containing it. A word change now clears
  `forms`, `pronunciation`, `example` and `example_translation`, while a value passed in
  the same call (`-f word=sokk -f example=...`) still wins over the clearing.
- The audio player on the review page can be clicked again. Its CSS pinned
  `height: 32px`, but Chrome's native control is 54px and its buttons live in a shadow
  DOM that does not scale — the play button was simply clipped away. The sound itself
  was fine the whole time (`play()` from the console resolved and reported a duration),
  so from the outside this looked like missing audio rather than layout. The height is
  no longer constrained, and a test refuses any `.audio` height below the native one.
- `Database.update_card` now writes the `pos` column. It never did, so a part of
  speech worked out by enrichment lived only in the object and died with it — the
  card stayed `other` in the DB and went on losing its grammatical forms and its
  `pos::noun` tag. Manual `review edit` was unaffected: it builds its own UPDATE.
  Caught by running the new classification stage over 135 real cards, which reported
  135 resolved and left the database byte-for-byte unchanged.
- Part of speech is resolved at `review accept`, not only at import. It used to be a
  detail of a single importer, so a card brought in with `--no-enrich` stayed
  `other` forever: accept never looked at it again, and the card silently lost its
  grammatical forms (`INFLECTED_POS` skips `other`), its image eligibility
  (`images.only_for_pos`) and its `pos::noun` tag — the one Anki filters on to split a
  nouns deck from a verbs deck. The logic now lives in `enrich/pos.py` as a stage of its
  own and runs first in
  `enrich_and_generate_media`, before grammar decides who inflects. Answers are keyed
  by position rather than card id, because at import time the cards have no id yet.
  One batched call, and only for the cards whose part of speech is genuinely unknown —
  in a picture dictionary roughly one word in five, the ones with no article: plurale
  tantum (`tenner`, `druer`), mass nouns (`melk`), adjectives (`glad`, `syk`).
- A card that dedupe routes to human review keeps the photograph and audio its source
  brought with it.
  The download hook ran only for `accepted` cards, so anything sent to review as a
  possible duplicate lost both — permanently: this hook is the only place that fetches
  them, and re-running the same import will not recreate the card, because dedupe now
  sees the card itself as the duplicate. The person then adjudicated the card looking
  at an empty frame instead of the photograph the import was made for. The hook is
  renamed `on_accepted` → `on_inserted` and now runs for every card that got an id;
  those cards are also saved after it, which the review branch never did — otherwise
  the filenames it sets live only in memory, leaving files on disk and empty columns
  in the DB. Enrichment still skips them: they may yet turn out to be duplicates, and
  a photo from a CDN costs one request rather than tokens.
  Surfaced by a bulk import that hit the `claude_cli` rate limit: with LLM
  adjudication unavailable every ambiguous match fell back to human review, and 301
  of 694 cards arrived with no media at all.
- Noun gender already on a card is no longer overwritten by a guess.
  `prompts/grammar_forms.md` tells the model `"f" (ei — rare, treat as m if unsure)`,
  i.e. to round feminines down to masculine on any doubt. An importer that reads gender
  off a dictionary article knows better, so a gender already set travels into the request
  as `known_forms`, not merely over the answer: feminine declension differs (`ei jente → jenta`, not
  `jenten`), so overwriting the gender on top of a masculine paradigm would leave the
  card self-contradictory. Whatever is already on the card wins over the model's reply.
  Because a gender alone is not a paradigm, `enrich_grammar_batch` no longer decides by
  `bool(card.forms)` but by `forms_complete()`, which checks the fields that part of
  speech actually needs — otherwise such a card would look finished and never get
  declined.
- `provider: claude_cli` no longer loses a whole batch of cards to one hiccup. Two
  separate faults, both hit while accepting 170 reviewed imported cards:
  a non-zero exit from `claude -p` was raised as `RuntimeError`, which `_is_transient`
  deliberately excludes from retries — right for "no API key" or "CLI not in PATH",
  wrong for the exit code 1 with empty output the CLI returns when the service is
  busy. One such exit marked every card in the batch `enrich_incomplete` and sent them
  back to `review` without forms. Non-zero exits, unparsable envelopes, and
  `is_error` responses now raise `ClaudeCliError`, which retries; a missing binary
  stays a permanent `RuntimeError`. The error message also carries stdout, not only
  stderr: with `--output-format json` the CLI puts the reason in the envelope on
  stdout, which is why the failure logged as `завершился с кодом 1: ` with nothing
  after the colon.
  And `llm.claude_cli_timeout_seconds` went from 120 to 600. Each headless call boots
  the CLI with its full system prompt before generating, and the batch enrich stages
  ask for forms or examples covering dozens of words at once — a measured call over 25
  nouns took 130 s, of which 107 s was time-to-first-token. At 120 s that call did not
  fail fast, it burned three two-minute attempts and then dropped the batch anyway.
- `_parse_json` survives an answer the model wrote as prose plus JSON rather than
  JSON alone. Two shapes, both seen while accepting a batch of imported cards:
  a fenced block followed by commentary (the closing ``` ended up mid-text, so the
  whole answer was invalid), and an answer split across several fenced blocks with
  notes between them (`json.loads` calls that "Extra data"). 45 cards lost their
  transcription to it — and silently got no retry either, because `JSONDecodeError`
  subclasses `ValueError`, which `_is_transient` excludes on the grounds that a
  malformed answer will not fix itself. Fences are now cut at the closing marker
  wherever it is, and every JSON value in the text is collected and merged, so an
  answer split in two no longer loses the second half.
- The grammar enrich stage no longer regenerates forms a card already has. It was the
  only one of the three batch stages without that filter — `enrich_pronunciation_batch`
  and `enrich_example_batch` both ask only about what is missing. On a re-accept (a card
  bounced back to `review` because a different stage failed) it meant re-deriving every
  paradigm in the batch: minutes of extra generation, and one more chance for a
  transient failure to take the whole batch down with it. Accepting a batch of 170 imported
  cards needed forms for 25 of them and would have asked for 139. A card whose
  forms genuinely must be recomputed has them cleared explicitly — see `edit_card` on a
  part-of-speech change.
- Forms-grid labels (gender/number/tense) in the nb/de/es language profiles, and noun
  gender (masculine/feminine/neuter) rendered by `_GENDER_MAP_NB`/`_GENDER_MAP_DE` in
  `notetype.py`, were hardcoded in Russian instead of the target language — leaking
  `ui_language` text into card fields that should stay in the language being learned.
  Fixed at the source in the language profiles/`notetype.py`, and retroactively patched
  on already-pushed Norsk cards via AnkiConnect (re-scanned all 110 pushed notes across
  the English/Norsk decks for stray Cyrillic outside `Translation`/`ExampleTranslation`
  afterward — 0 hits).

## [0.4.0] — 2026-08-16

### Added
- Second card redesign — physical business-card layout (`design_handoff_language_card`, `anki/notetype.py`): fixed 85×55mm front/back template with a layered background photo (blurred ambient copy + masked subject + directional scrim), POS color pills, and a header recap of word/pronunciation/POS/audio on both sides. Back body is an interactive two-tab examples/forms panel (vanilla JS), shown per-card only when both are present. `NoteFieldDef`'s slot vocabulary (`config.py`) changed to this design's slots (`front_sub`/`pos`/`level`/`translation`/`forms`/...) instead of the previous generic `section`/`tag`/`hidden` model.
- `scripts/measure_image_quality.py` + `scripts/build_image_quality_report.py` (issue #37): reusable baseline/post-fix tooling to measure image-search match quality — samples cards straight from the LLM (no DB/Anki writes), resolves the image query and top provider candidate, and renders a click-to-score HTML report with a live match-rate breakdown per language.
- Interactive `review` now lets a human pick the card's image instead of always auto-attaching the first search result (closes #36): after batch enrichment finishes for accepted cards, `review/interactive.py` shows up to `images.per_page` candidates (author + link) per eligible card and asks which to use (default = the same first result auto-pick would have chosen, so accepting is still one keypress) or to skip entirely. `media/images.py`'s `attach_image()` is split into `find_candidates()` (search only) and `save_image()` (download the chosen one) so the picker reuses the same search call instead of querying providers twice. Only applies to the interactive terminal flow — `enrich_and_generate_media()`/`accept_cards()` gained an `auto_pick_images` flag (default `True`) so the automatic ingest pipeline and the non-interactive `review accept` (AI-agent) path keep today's auto-pick-first behavior unchanged.
- `ankiforgeai setup` now syncs `.claude/skills/ankiforgeai/SKILL.md`'s trigger-phrase examples to the chosen `ui_language` (closes #25): `ru` keeps the Russian examples ("сгенерируй слов", ...), `en` switches to English equivalents ("generate words", ...). Only rewrites the trailing example clause of the frontmatter `description` line — idempotent, no-op if SKILL.md isn't present (e.g. pip-installed outside a checkout of this repo).

### Added
- Structured `structlog` events for review actions (closes #31): `review/actions.py` and `review/interactive.py` now emit `review_accept`/`review_skip`/`review_suspend`/`review_resume`/`review_edit`/`review_finalized` via the same `pipeline._record()` dual-write helper the rest of the pipeline uses, instead of writing to `audit_log` alone — so review sessions (including non-TTY `review accept`/`skip`/... for AI-agent-driven control) are visible in the live trace, not only via a later SQL query.
- Structured `structlog` events for Note Type create/update/sync during `ankiforgeai init` (closes #30): `notetype.created`, `notetype.templates_synced`, `notetype.styling_synced`, and `anki.unreachable` (previously a silent early return with no structlog trace at all) — distinguishing the three states relevant to the 0.3.0 silent-no-op bug fixed above.
- Two-tier logging model (`structlog` vs `audit_log`) documented in `DEVELOPER_GUIDE.md` §6 (closes #33): which layer writes which, why, and how `run_id` joins them.
- `tests/test_logging_coverage.py` (closes #32): asserts real failure paths in `anki/connect.py`, `media/images.py`, and `pipeline.py`'s enrich/media orchestration actually emit a `warning`-level `structlog` event via `structlog.testing.capture_logs()`, not just an `audit_log` row.
- Sequential, reusable `card.id` instead of random UUIDs: numbers are now assigned in insertion order (like a spreadsheet row) and a deleted card's number is reused by the next new one. A one-time `ankiforgeai migrate-ids` command migrates existing UUID-keyed data (`data/ankicards.db` backed up automatically before touching it; safe to re-run — a no-op once already migrated). `cards.id` and `audit_log.card_id` are now `INTEGER` (were `TEXT`).
- `ankiforgeai delete <id> [<id> ...]` (`--json`): permanently removes cards and frees their id for reuse. If the card was already pushed, the linked Anki note and its review history are deleted too — irreversible, the CLI prints a warning before proceeding in non-`--json` mode.
- `anki sync` now detects notes removed directly in Anki (not via `ankiforgeai delete`): a `cards.anki_note_id` that disappears from a fresh `findNotes()` is treated as deleted locally too, freeing its id — guarded against false positives from a mass `findNotes()` failure (deck rename, query typo) by only triggering when at least 3 linked notes vanish *and* they're more than half of all tracked notes.

### Fixed
- LLM calls now retry an empty completion (`content=None`/`""` with HTTP 200) instead of treating it as valid text (part of #28): previously the empty string passed through untouched and only failed later as a `ValueError` from JSON parsing, outside `_llm_retry`'s retry boundary (`_is_transient()` excludes `ValueError`) — cards could reach `APPROVED` with silently missing enrichment whenever a provider had this hiccup. `_call_openai`/`_call_anthropic` now raise `EmptyCompletionError` inside the retry-wrapped call so `tenacity` retries it like any other transient failure.
- `enrich_translation()` now backfills `card.image_query` even when `card.translation` already arrived from ingest (closes #47): `ingest topic` — the project's primary documented workflow — always returns cards with `translation` already set (`prompts/topic_words.md` doesn't ask for an English gloss at all), and `enrich_translation()` previously skipped entirely whenever `translation` was already present, so `image_query` was never populated for these cards and every fix in the #10 → #29 → #34 → #35 chain had no effect on them — silently masked on the `en` profile, where `card.word` happens to already be English. `pipeline.py`'s translation stage now calls `enrich_translation()` whenever `translation` is missing *or* the card is image-eligible (`images.enabled`, `pos` in `images.only_for_pos`) and `image_query` is still missing; the existing `translation` is never overwritten by that backfill call.
- The `EN:` line in translation prompts sometimes carried two senses joined by `" / "` (the same separator `RU:` legitimately uses for multiple translations) instead of one disambiguated phrase, for genuine homonyms (found via #37's baseline measurement, on Norwegian "lønn" — maple tree / salary; part of #50). The compound string was sent to the image provider as a single query and matched only one (effectively random) sense. `languages/{code}/prompts/translation.md` now explicitly forbids `" / "` in the `EN:` line across all four profiles (`de`/`en`/`es`/`nb`); `enrich_translation()` also detects it as a safety net, logs a `translation.image_query_multi_sense` warning, and keeps only the first phrase instead of sending the compound string as-is.
- The `EN:` line asked for in translation prompts (`languages/{code}/prompts/translation.md`) now requests a short disambiguated 2-4 word image-search phrase instead of a bare 1-word gloss (closes #34): homonyms/polysemous words (bank, spring, ...) and abstract nouns were resolving to whichever sense or "artsy" stock photo the provider's default ranking favored. `card.image_query`/`_parse_translation()` already accepted free text, so no code changes were needed — prompt-only fix across all four language profiles (`de`/`en`/`es`/`nb`). The silent-fallback-to-`card.word` half of this issue was already fixed by #29.
- `media/images.py`'s provider search calls now pin explicit relevance/content-type params instead of leaving them to each provider's default (closes #35): Unsplash gets `order_by=relevant` (confirmed against Unsplash's docs — already the default, but no longer implicit) and Openverse gets `category=photograph` (excludes illustration/digitized-artwork results), the same filtering Pixabay already had via `image_type=photo`. Pexels and Unsplash have no photo-vs-illustration filter to wire in — both catalogs are photography-only, so there was nothing to add there.
- `_run_enrich_stage()`'s `enrich_failed`/`enrich_incomplete` events (grammar/examples/pronunciation batch failures — #7/#39 territory) wrote to `audit_log` directly via `db.log_action()`, bypassing `structlog` entirely — found while writing the coverage tests for #32. Every enrichment-stage failure since #7 was invisible in the live trace, queryable only after the fact via SQL. Switched to `_record()` like every other stage.
- `prompts_dir` had no bundled-package fallback (closes #38): `languages_dir()` already fell back to the wheel-bundled copy when `PROJECT_ROOT/languages` was absent, but `Config.resolve_paths()` had no equivalent for `prompts_dir` — `BUNDLED_PROMPTS_DIR` was defined and never used. A `pip install`ed user with no local `prompts/` crashed the first time dedupe hit a fuzzy match (`prompts/dedupe_judge.md` has no per-language copies to fall back to first).
- Pronunciation enrichment failures now route the card to `REVIEW` instead of silently reaching `APPROVED` with no pronunciation (closes #39, found via #28 audit): it shared one try/except with translation, unlike grammar/examples, so a failed batch call never populated `incomplete_ids`. Moved onto the same per-card `_run_enrich_stage` helper.
- `enrich_translation()` logs a `translation.image_query_missing` warning when the LLM's response parses a Russian translation but not the English image-search gloss (closes #29): previously this failure was invisible — the card reached `APPROVED` normally, and `attach_image()` silently fell back to searching by the target-language word, which providers barely index. Only logged for cards `images.enabled`/`images.only_for_pos` will actually search for.
- `push`/`sync` now catch `AnkiConnectError` (closes #24): previously an unreachable Anki during `push`/`sync` fell through to a bare traceback on stderr with empty stdout, contradicting SKILL.md's documented `--json` contract that failures always print `✗ <reason>` to stdout.
- `push` now detects a missing Anki Note Type before attempting to push cards, instead of failing deep inside AnkiConnect calls; added a non-interactive `review` CLI path.
- `enrich/{grammar,examples,pronunciation}.py` matched LLM responses back to cards through a str-keyed `{str(card.id): ...}` dict — silently broken once `card.id` became `int` (see sequential-ids entry above), since the LLM's JSON response keys never matched the stringified lookup. Latent since the UUID→int migration; keyed by `card.id` directly now.

## [0.3.0] — 2026-08-13

### Added
- `doctor` command (`ankiforgeai doctor`, `--json`, closes #9): compares `enrich.*`/`images.*` config toggles against the fields actually populated on approved/pushed cards, and flags pushed cards missing `anki_note_id`. Inspects DB state directly so it can't be fooled by a caller that skipped a stage without leaving a trace.
- Run-scoped structlog tracing (closes #8): `log.bound_run(command)` binds a short `run_id` + command name to structlog's contextvars for one CLI invocation; `audit_log` gained a `run_id` column so the persistent audit trail and the live log trace share one id. Added `stage.start`/`stage.done` and per-card `audio_generated`/`image_generated` events so successful runs are traceable, not just failures.
- Card front/back redesign (issue #17): POS moves inline next to the word (front, and in a back-side recap header) instead of its own section; Example/ExampleTranslation merge into one boxed note. Adds `.night_mode` (dark theme) support and mobile breakpoints. `NoteFieldDef` gained `recap_on_back`/`nest_in_previous` and a `title_meta` slot so the field-schema engine stays generic instead of hardcoding the layout in Python.
- Opt-in fallback chain between image providers (`images.fallback_providers`, closes #20): if `images.provider` comes back empty, missing a key, or hits 403/429/5xx, `search_images()` cascades through the configured providers in order before giving up. Empty (default) list keeps behavior identical to before.
- PyPI packaging: complete `pyproject.toml` metadata (readme, license, authors, classifiers, keywords, project URLs), `languages/` and `prompts/` bundled into the wheel, and a trusted-publishing GitHub Actions workflow (`.github/workflows/publish.yml`, tag-triggered, no stored API token).
- `ankiforgeai init` now also creates the Anki Note Type (previously required separately running `scripts/setup_anki_notetype.py`, which doesn't exist for a `pip install`ed user).
- AI-adjudicated dedupe (`dedupe.judge_review`, `prompts/dedupe_judge.md`): when rapidfuzz flags a candidate as a possible duplicate, the LLM is asked whether it's really the same word or just similarly spelled. `SAME` → merged/skipped, `DIFFERENT` → accepted as new, `UNSURE` (or an LLM error) → left for manual review, same as before. Toggle via `dedupe.ai_adjudication` in `config.yaml` (default `true`). `llm.call_text()` now takes an optional `model` override so this (or any future) call can use a cheaper/faster model than `llm.model` without switching provider; wire it up via `dedupe.judge_model`.
- Declarative Note Type fields (`anki.fields` in `language.yaml`, closes #5): the Anki Note Type field set — previously a fixed Python list (`FIELDS` in `anki/notetype.py`) — is now config-driven. Each field declares a data `source` (from a fixed resolver registry) and a `slot` (`front_title`/`front_audio`/`front_image`/`section`/`tag`/`hidden`). Backward-compatible: no existing `language.yaml` needs changes, all four ship without `anki.fields` and fall back to `DEFAULT_FIELDS`. A misconfigured `source` or a duplicate unique slot now fails fast at `ankiforgeai init` (`NoteTypeConfigError`) instead of during enrichment. See `DEVELOPER_GUIDE.md` §10 for the schema and an example.

### Fixed
- Logging coverage: several failure paths produced no structlog trace at all. `dedupe.judge_review()` swallowed any AI-adjudication error (network, bad model, malformed response) completely silently, falling back to manual review with zero evidence why; unhandled exceptions in CLI commands (e.g. Anki unreachable during `push`/`sync`) bypassed structlog entirely and crashed with a raw traceback. `log.bound_run()` now logs `command.failed` with a full traceback for any unhandled exception before re-raising; AnkiConnect calls, `sync`, TTS voice selection, and HTTP/LLM retry attempts are now logged too instead of failing/retrying silently.
- `ankiforgeai init` silently no-oped when the Anki Note Type already existed, so front/back template and CSS changes (e.g. the card redesign above) never reached Anki after the first run — pushing cards only ever updates field values, not the note type's templates/styling. `init` now calls AnkiConnect's `updateModelTemplates`/`updateModelStyling` to sync the current design into an existing Note Type; re-run it after any card-design change.
- Cards accepted from manual review skipped enrichment entirely (Fixes #11): pronunciation/grammar/examples/audio/image generation only ever ran from the ingest pipeline for dedupe-accepted cards — accepting a `review`-status card just flipped its status to `APPROVED` with nothing enriched. The enrich+media block is now a shared `pipeline.enrich_and_generate_media()` helper used by both paths; incomplete cards are bounced back to `REVIEW` instead of marked `APPROVED`.
- Per-card error handling for batch enrichment failures (Fixes #7): pronunciation/grammar/examples previously shared one try/except per batch, so a single failed LLM call masked which card broke and let every accepted card reach `APPROVED` regardless of whether it was actually enriched. Each stage now runs independently, logs `enrich_failed`/`enrich_incomplete` per card, and incomplete cards route to `REVIEW`.
- `doctor`'s grammar check produced false positives on non-inflected parts of speech (adverb/pronoun/preposition/...) — `forms=None` is correct by design for those, but the check didn't know that. Now mirrors the same POS gate `enrich/grammar.py` already uses.
- Dedupe now catches duplicates within the same ingest batch (Fixes #13): `check_card()` only compared against already-persisted cards, so two duplicate/near-duplicate words returned by the LLM in one `ingest topic` call both slipped through as "new".
- Images are searched by an English gloss instead of the target-language word (Fixes #10): Unsplash/Pexels/Pixabay index tags predominantly in English, so searching by the nb/de/es lemma returned nothing for most non-English cards. `enrich_translation()` now also asks for a short English gloss (`Card.image_query`); `attach_image()` searches by it, falling back to `word`, and logs a warning instead of failing silently on an empty result.
- Setup wizard pointed new users at `scripts/init_db.py` and `scripts/setup_anki_notetype.py` — the latter raised `ImportError` immediately (superseded by the declarative Note Type engine above). Both scripts are gone; the wizard now points at `ankiforgeai init`.

### Changed
- PyPI project name is `ankiforgeai` (the Python import package stays `ankicards` for backwards compatibility).
- `config.py` resolves `config.yaml` / `languages/` / `prompts/` from the current directory with a fallback to the data bundled in the installed package, instead of assuming a git checkout — needed for the package to work when `pip install`ed rather than run from source. No behavior change for the existing dev-checkout workflow.
- `scripts/daily_topic.py` no longer blindly force-approves every `review`-status card before pushing (previously step 2 of the cron cycle looped over all of them and called `update_status(..., APPROVED)` unconditionally, regardless of why dedupe flagged them). It now relies on the AI adjudication above to resolve most fuzzy matches automatically; whatever the LLM is still unsure about stays `review` and is reported as `needs_review` in the notification instead of being force-pushed to Anki.

## [0.2.0] — 2026-08-11

### Added
- Pluggable notification layer (`ankicards.notify`): channels configured in `config.yaml -> notifications` (`type`/`enabled`/`url`/`format`). Ships with a generic `webhook` backend covering n8n, Zapier, Hermes, or any other JSON-POST gateway; `format: text` sends a ready Telegram-flavored message, `format: json` sends the raw structured report for a smarter router to handle itself. One channel failing doesn't block the others.
- Pluggable image search providers: `images.provider` selects Unsplash (default), Pexels, Pixabay, or key-free Openverse.
- Selectable pronunciation transcription: `transcription: practical | ipa` — `practical` keeps the existing Cyrillic respelling, `ipa` generates real International Phonetic Alphabet transcriptions per language. `ankiforgeai setup` asks for it.
- Retry/backoff (tenacity) for LLM and HTTP calls (AnkiConnect, page fetch, image providers).
- Stricter mypy configuration.
- Tests: LLM JSON-parsing edge cases, note-type HTML escaping, pipeline enrich-stage routing, notify dispatch, image-provider response parsing, transcription-mode selection.

### Fixed
- **Security:** escape HTML in Anki note fields — LLM-derived text (including content extracted from arbitrary web pages via `ingest url`) was inserted into note fields unescaped, a stored-HTML/JS injection risk in Anki's card webview.
- **Security:** a real personal Tailscale IP left in `config.yaml`'s example comment was scrubbed to a generic placeholder.
- `language` / `ui_language` / `enrich.*` settings in `config.yaml` are now actually wired through the pipeline (prompt selection, note-type name, TTS voice, back-of-card labels, enrichment stage toggles) — previously every one of them silently fell back to Norwegian (`nb`) defaults regardless of config.
- English (`en`) and Spanish (`es`) language profiles: their `prompts/` were verbatim copies of the Norwegian ones, and German (`de`) had no `prompts/` at all — replaced with real per-language prompts matching each language's actual grammar.
- `anki.note_type` default in `config.yaml` didn't match what `setup_anki_notetype.py` actually creates — `push` would have silently failed against a nonexistent Note Type.
- TTS voice is now resolved from the active language profile first, falling back to `config.yaml` — previously always used Norwegian edge-tts voices regardless of `language`.
- `ankiforgeai setup` wizard now actually applies the answers it collects (`ui_language`, enrich toggles, note type) instead of discarding them.
- Stale `ankicards` CLI name (the package rename to `ankiforgeai` never fully propagated) fixed in `anki/sync.py` and `data/topic_schedule.yaml`; stale old repo URL fixed in `llm.py`'s OpenRouter request headers and `CONTRIBUTING.md`'s clone instructions.
- `run_images.py` moved into `scripts/` alongside the other one-off scripts.
- Removed a stray debug script from the repo root and stale personal infrastructure details (hardcoded personal paths and LAN/Tailscale IPs) from README, CLAUDE.md, DEVELOPER_GUIDE.md, and CONTRIBUTING.md.

## [0.1.0] — 2026-08-10

### Added
- Multi-language architecture via `languages/{code}/language.yaml` profiles
- Built-in support: Norwegian Bokmål (nb), German (de), English (en), Spanish (es)
- AI-powered word generation by topic via OpenRouter/Anthropic
- Web page word extraction (trafilatura + LLM)
- Grammar form enrichment (noun/verb/adjective schemas per language)
- Translation, example sentence generation, pronunciation hints via LLM
- Text-to-speech audio via edge-tts (per-language voices)
- Image search and download via Unsplash API (nouns only)
- Exact + fuzzy deduplication (rapidfuzz) against local DB and Anki cache
- AnkiConnect integration: create/push/sync
- Interactive review CLI (rich + questionary)
- Full autonomous daily cycle: cron → generate → auto-accept → push → notify
- Telegram notification delivery via n8n webhook
- SQLite staging database with audit log
- Configurable topic schedule (YAML)
- Developer guide (DEVELOPER_GUIDE.md)
- Kanban task board for development tracking