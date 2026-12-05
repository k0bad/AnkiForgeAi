---
name: ankiforgeai
description: "Create Anki flashcards and vocabulary decks for language learning: generates words with translation, part of speech, grammar forms (noun gender and declension, verb conjugation), example sentences, pronunciation and optional audio, then builds an importable .apkg file or imports it straight into a running Anki. Use when the user wants Anki cards, flashcards or a vocabulary deck from a topic (e.g. food, A2), a word list, or a pasted text or URL. Supported languages: Norwegian Bokmal (nb), German (de), English (en), Spanish (es). Translations in Russian, English or another language the user prefers."
license: MIT
compatibility: "Needs Python 3.10+ with the genanki package (uv run installs it automatically from the script's inline metadata; otherwise pip install genanki). Optional: edge-tts and network for audio; Anki desktop with the AnkiConnect add-on for direct import (local machine only)."
metadata:
  version: "0.6.0"
  repository: https://github.com/k0bad/AnkiForgeAi
---

# AnkiForgeAI: vocabulary cards for Anki

You (the model) write the card content yourself, as a JSON file. One bundled script turns that file into an Anki `.apkg` deck, or imports it directly into a running Anki. No API keys, no database, no other LLM.

Paths below use `${CLAUDE_SKILL_DIR}`, which Claude Code replaces with this skill's directory. In other agents, read it as the directory containing this SKILL.md and resolve paths against it, not against the current working directory.

## 1. Pin down the request

Ask only what you cannot infer. Defaults in brackets.

- **Target language**: `nb` Norwegian Bokmal, `de` German, `en` English, `es` Spanish. Nynorsk is not supported.
- **Translation language** (the user's own language; you write `translation` and `example_translation` in it, and it decides the pronunciation style): [Russian if the user writes in Russian, otherwise English]. It is purely a content decision; the script has no option for it.
- **Source of words**: a topic (with count [20] and CEFR level [A2]), an explicit word list, or a pasted text/URL to extract useful words from. If you cannot fetch a URL, ask the user to paste the text.
- **Deck name** [the language's default, e.g. `Norsk`]. Use `Parent::Child` for subdecks.
- **Audio?** [no]. Voice `female` or `male` [female].
- **Pronunciation style**: for Russian-speaking users, a practical Cyrillic respelling; for everyone else, IPA in slashes. The user may override.
- **Images**: optional. Only if the user supplies image files; you can attach them with the `image` field. Do not invent paths.

## 2. Read the language data and content rules

Before writing any card, read:

1. `${CLAUDE_SKILL_DIR}/assets/languages/{code}.json`: valid `pos_labels`, the exact `forms` keys per POS, `article`, default `deck_name`.
2. The prompts in `${CLAUDE_SKILL_DIR}/reference/prompts/{code}/`, as **content rules only**. They were written for an API pipeline, so ignore their `{placeholders}`, input and JSON-output instructions. Use what they say about what a good result looks like:
   - `topic_words.md`: choosing words for a topic and level
   - `grammar_forms.md`: forms per part of speech
   - `example_sentence.md`: example sentences
   - `translation.md`: translation style
   - `russian_pronunciation.md` or `ipa_pronunciation.md`: pronunciation
   - `pos_classify.md`, `url_extract.md`: when classifying words or extracting from text

If a prompt file for the language is missing, fall back to your own knowledge of the language and the rules below.

## 3. Write the cards file

Write `cards.json` (a JSON array) in the working directory. Field-by-field format and examples are in `${CLAUDE_SKILL_DIR}/reference/card-format.md`; read it before the first run. Required per card: `word`, `translation`, `pos`.

Quality rules:

- **Lemma form.** The dictionary headword, written the way the language's `topic_words.md` shows it: Norwegian verbs keep the infinitive marker (`å spise`), nouns are singular without an article (`brød`), adjectives are in the base form. Keep it consistent across the batch.
- **Correct POS** from the allowed set: `noun verb adj adv pron prep conj interj num phrase other`.
- **Complete forms** for inflected POS (noun, verb, adj): fill every key listed in the asset for that POS, using exactly those key names and no others. Leave `forms` out for uninflected words. Never guess an irregular form; if unsure, omit that key rather than invent it.
- **One natural example sentence** at the requested level, containing the word (in any inflected form), plus its translation into the translation language. Not a textbook cliche; short and concrete.
- **Translation**: in the translation language, 1 or 2 short variants separated by ` / `. Do not explain, and never reveal more than the translation itself.
- **Pronunciation**: in the chosen style, for the word only, without the article or infinitive marker.
- **Level, topic, tags**: set `level` to the CEFR level you targeted and `topic` to a short lowercase slug (`food`, `clothes`). Details in the reference.
- **No duplicates** inside the batch (same word and POS). If the user's deck may already contain some words, say that re-importing with the same `id`s updates rather than duplicates.
- **Homonyms** (two cards with the same `word`, e.g. Norwegian `tak` "ceiling" and `tak` "roof"): add a short disambiguating hint **in the target language** in parentheses to `word`, e.g. `tak (innvendig)` vs `tak (på huset)`. Never put the translation in the hint: it sits on the front of the card and would give the answer away.
- **Accuracy over volume.** If a word's gender, a conjugation or a translation is uncertain, pick a more common word instead.

Give each card a stable `id` (for example `food-001`, or a slug of the word) if the user may re-run or extend the deck later.

## 4. Build the deck

```bash
uv run "${CLAUDE_SKILL_DIR}/scripts/build_deck.py" cards.json --language nb --deck "Norsk::Mat" --out food.apkg
```

Full usage:

```
build_deck.py CARDS.json --language {nb|de|en|es} [--deck NAME] [--out PATH.apkg]
              [--audio] [--voice {female|male}] [--anki-connect [URL]]
```

| Flag | Meaning |
|---|---|
| `--language` | required; target language code |
| `--deck` | deck name; default is the language's `deck_name`; `Parent::Child` makes a subdeck |
| `--out` | output file, default `<deck>.apkg` in the current directory (`Norsk::Mat` becomes `Norsk - Mat.apkg`) |
| `--audio` | generate pronunciation audio with edge-tts (free Microsoft voices; needs network) |
| `--voice` | `female` or `male` voice for audio |
| `--anki-connect [URL]` | after building, ask a running Anki (AnkiConnect add-on, default `http://127.0.0.1:8765`) to import the package. If Anki is unreachable, the `.apkg` is still written and a warning is printed |

Dependencies: the script declares `genanki` in inline metadata, so `uv run` installs it. Without uv: `pip install genanki`, then `python "${CLAUDE_SKILL_DIR}/scripts/build_deck.py" ...`. For audio add `uv run --with edge-tts ...` or `pip install edge-tts`.

The script prints a JSON summary on stdout: `apkg`, `deck`, `note_type`, `notes`, `audio`, `images`, `warnings`, `anki_connect`. Read `warnings` and report any to the user.

If a card is invalid, the script exits with code 1 and a message on stderr naming the card index and field. Fix `cards.json` and rerun; do not give up after one failure.

Use `--anki-connect` only when you are running on the user's own machine and they want direct import (or Anki is open and they ask for it). Hosted sandboxes (such as claude.ai) cannot reach the user's Anki; build the `.apkg` there and give it to the user to download. Audio needs network access, which sandboxes may block; if so, build without `--audio` and say so.

## 5. Report back

Tell the user:

- where the `.apkg` is (absolute path) and how many notes it has;
- how to import it: double-click the file, or in Anki use File, Import; or that it was imported through AnkiConnect (and what `anki_connect` in the summary said);
- any warnings from the script;
- that re-running with the same `id`s updates those notes in place instead of duplicating them, so the deck can be extended or corrected later.

Show a few sample cards (word, translation, example) so the user can spot-check, and offer to adjust level, count or topic.

## Notes

- Do not modify the user's existing decks by hand; the only write path is the generated `.apkg` or AnkiConnect import.
- Keep card content in the target language except translations, which are in the translation language.
- The full CLI version of this project (database, deduplication, review workflow, image search) lives at https://github.com/k0bad/AnkiForgeAi; this skill is the lightweight, no-keys path.
