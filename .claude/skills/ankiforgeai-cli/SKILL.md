---
name: ankiforgeai-cli
description: Drive the ankiforgeai CLI (vocabulary ingest → dedupe → review → push to Anki) in this repo without a human terminal. Use whenever the user asks to add/generate vocabulary words, check pending/review cards, accept/reject/edit cards, push to Anki, update already-pushed notes, or check pipeline status — including Russian requests like "сгенерируй слов", "покажи что на ревью", "запушь в анки", "обнови карточки в анки", "прими карточку X".
metadata:
  # Drives this checkout's CLI, so it is useless outside the repo. Keeps `npx skills add`
  # and the skill catalogs from offering it next to the public skill in skills/ankiforgeai/.
  internal: true
---

# ankiforgeai CLI

Non-interactive contract for driving this repo's pipeline. Read this instead of
re-deriving CLI usage from `cli.py` each session.

## Golden rule: never run `ankiforgeai review` (no args)

`ankiforgeai review` with no subcommand launches a `questionary` TTY prompt loop —
it hangs/fails when run from an agent (no terminal to answer prompts). It's for the
human in an interactive shell only.

Instead, use the non-interactive subcommands below. They do the exact same DB
writes and enrichment as the interactive flow (same underlying code in
`src/ankicards/review/actions.py`), just addressed by card ID instead of prompts.

## Output convention

Every command that supports `--json` prints **only** the result JSON to stdout;
structured logs (JSON lines) go to stderr. Always pass `--json` and parse stdout —
don't parse the Rich tables meant for humans. Non-zero exit code = failure; the
error message is on stdout as `✗ <reason>` even in `--json` mode (only the success
path emits JSON), so check exit code before parsing.

## Commands

```bash
# 1. Add words
ankiforgeai ingest topic "<тема>" --count 20 --level A2 --json
ankiforgeai ingest url <URL> --json
# → {"new": N, "review": M, "merged": K, "enriched": ..., "audio": ..., "errors": ...,
#    "level_totals": {"a1": {"total": N, "pushed": M}, "a2": {...}, ...}}
# Cards that clear dedupe automatically end up status=approved already — no review needed.
# Cards with decision=review (fuzzy duplicate, AI unsure) need step 2.
# level_totals is a straight vocabulary-size report (all statuses except skipped) — relay
# it to the user in chat (e.g. "A1: 45 слов, A2: 12 слов") so they can see where they stand.

# 2. See what needs a human/agent decision
ankiforgeai review list --json
# → JSON array of Card objects (status: review|pending) with id, word, translation, pos, ...
# review list without pending/review = nothing to do, skip straight to push.

# 3. Act on cards by id (all accept multiple ids; skip/suspend/accept are idempotent-ish
#    but will error ValueError→exit 1 on an unknown id, so pass ids you got from `review list`)
ankiforgeai review accept  <id> [<id> ...] --json   # → enrich+media, then approved (or back to review if enrichment incomplete)
ankiforgeai review skip    <id> [<id> ...]          # → status=skipped
ankiforgeai review suspend <id> [<id> ...]          # → status=suspended, revisit later
ankiforgeai review resume  <id> [<id> ...]          # → status=review again (undo skip/suspend)
ankiforgeai review edit    <id> -f word=... -f translation=... -f example=... -f example_translation=...

# 4. Push approved cards to Anki (requires Anki running with AnkiConnect on :8765)
ankiforgeai push --json   # → {"pushed": N, "level_hints": [...],
                          #    "duplicates": [{"id", "word"}], "failures": [{"id", "word", "error"}]}
# duplicates = cards NOT sent because the deck already has a note with that Word (homonyms
# like tre/vest/bolle, issue #84); failures = any other AnkiConnect/network error. Both
# kinds stay `approved` — tell the user which words are stuck and why.
# Each card goes to its own deck: the first matching rule in config.yaml → anki.deck_rules
# (by source/topic glob, e.g. source "bildetema:*" → Bildetema, topic "kap*" →
# Norsk::Læreboka), otherwise the language profile's deck. Missing decks are created.
# `--deck NAME` sends the whole run to NAME instead — only when the user asks for it.
# level_hints is [] unless a level has enough cards in Anki AND most of them are already
# well-reviewed (mature intervals) — each hint means "this level is solid, consider the
# next one". If non-empty, tell the user in chat which level and what's next.

# 5. Carry fields filled after push into the existing Anki notes. `push` never revisits
#    a note and `enrich ...` keeps card status, so e.g. `enrich topics --status pushed`
#    only changes SQLite until this runs. Always --dry-run first and show the user.
ankiforgeai update --dry-run --json   # then without --dry-run; --limit N for a trial run
# → {"dry_run": bool,
#    "summary": {"checked", "updated", "fields", "tags", "media", "missing_media",
#                "topic_mismatch", "missing_notes", "failed"},
#    "notes": [{"card_id", "note_id", "word", "fields": [names], "tags": [added],
#               "media": [{"field", "file", "stored"}], "missing_media": [{"field", "file", "kind"}],
#               "topic_mismatch": {"card", "anki_tags", "anki_field"} | null,
#               "errors": [...], "written": bool}],
#    "missing_notes": [{"card_id", "note_id", "word"}]}
# Only fills fields EMPTY in the note and adds MISSING tags — never overwrites a filled field
# or removes a tag (the user may have edited the note in Anki). topic_mismatch = the note
# already has a different topic; it's left alone — tell the user, don't "fix" it yourself.
# missing_media = file not on disk, field left empty. missing_notes = deleted in Anki;
# nothing changed (run `sync` to reconcile). Card status never changes.

# 6. Refresh local dedupe cache from Anki (run after manual edits in Anki itself).
#    One-way only: Anki → local DB; it never writes to Anki.
ankiforgeai sync --json   # → {"synced": N}  (default deck + every anki.deck_rules deck)

# Status check anytime
ankiforgeai stats --json  # → {"pending": N, "review": N, "approved": N, "pushed": N, "suspended": N, "skipped": N, "anki_cache": N, "streak_days": N, "total_words": N, "db_path": "..."}

# Consistency check (approved/pushed cards vs enrich/images config toggles, plus
# cards of any status whose date_added isn't YYYY-MM-DD — check "date_added", the
# reason holds the UPDATE that fixes it; show it to the user, don't run it yourself)
ankiforgeai doctor --json  # → {"problems": [...], "images": {...}, "db_path": "..."}; problems [] = clean; exit 1 if any found

# Duplicates already inside the base (read-only, exit 0 always)
ankiforgeai duplicates --json  # → JSON array of groups: {"language","word","kind": "merge"|"homonym","cards":[{id,word,translation,topic,status,source,anki_note_id}]}; --language/-l to narrow
```

## Typical end-to-end flow

```bash
ankiforgeai ingest topic "еда" --count 20 --level A2 --json
ankiforgeai review list --json                       # inspect what's left in review/pending
ankiforgeai review accept <id1> <id2> ... --json      # or skip/suspend the rest
ankiforgeai push --json
```

If `review list` returns `[]` after ingest, everything cleared dedupe automatically —
go straight to `push`.

## Decide accept vs skip vs suspend vs edit

`review list --json` includes each card's current fields. To see *why* it needs
review (duplicate match scores/reasons), check the audit log directly — that detail
isn't in `review list` output:

```bash
sqlite3 data/ankicards.db "SELECT details FROM audit_log WHERE card_id='<id>' AND action='review_needed' ORDER BY id DESC LIMIT 1"
```

- **accept**: genuinely new word, or an acceptable near-duplicate the user wants kept.
- **skip**: true duplicate / not wanted.
- **suspend**: unsure, revisit later — stays out of `review list`'s pending/review set until `review resume`.
- **resume**: undo a skip/suspend — puts the card back in `review list`.
- **edit**: fix a wrong word/translation/example before accepting (only text fields — pos/level/topic aren't editable via CLI, fix at ingest time).

## Setup / troubleshooting still need a human

`ankiforgeai setup` (initial config wizard) and `ankiforgeai init` (first-run Anki
Note Type creation, needs Anki open) are one-time/rare — safe to ask the user to run
these themselves rather than scripting around them. `.env` holds secrets: never read
it, never print values loaded from it (see CLAUDE.md → Security).

A command that stops with `✗ Базы нет: <path>` (exit 1), or counts that are
unexpectedly zero, usually means the wrong project root rather than an empty
vocabulary: `ankiforgeai` reads `config.yaml` and `data/` from the checkout its code
came from, or from `ANKIFORGEAI_ROOT` if set (see CLAUDE.md → Config). Show the user
the path (`stats --json` → `db_path`) and ask; don't run `init` to make the error go
away — that creates an empty base in the wrong place.

## Full architecture

See `CLAUDE.md` (pipeline stages, principles) and `DEVELOPER_GUIDE.md` (schema,
config keys, troubleshooting table) for anything not covered above.
