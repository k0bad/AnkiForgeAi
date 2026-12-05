# Card JSON format

The input of `scripts/build_deck.py` is a JSON array of card objects.

## Contents

- [Fields](#fields)
- [Allowed values](#allowed-values)
- [Forms per language](#forms-per-language)
- [Examples](#examples)
- [Identity and updates (`id`)](#identity-and-updates-id)
- [Tags: level, topic, pos](#tags-level-topic-pos)
- [Homonyms](#homonyms)

## Fields

| Field | Type | Required | Notes |
|---|---|---|---|
| `word` | string | yes | Headword in the target language, lemma form (Norwegian verbs with `å`: `å spise`). Shown on the front. |
| `translation` | string | yes | In the user's language (the translation language). 1 or 2 short variants joined with ` / `. |
| `pos` | string | yes | One of the values below. |
| `pronunciation` | string | no | Practical Cyrillic respelling (for Russian speakers) or IPA in `/slashes/`. |
| `example` | string | no | One natural sentence in the target language, at the card's level. |
| `example_translation` | string | no | Translation of `example` into the translation language. |
| `forms` | object | no | Grammar forms. Keys come from `assets/languages/{code}.json`, under `forms[pos]`. Values are strings. Omit for uninflected words. |
| `level` | string | no | CEFR level, lowercase: `a1 a2 b1 b2 c1 c2`. |
| `topic` | string | no | Short lowercase slug, no spaces: `food`, `clothes`, `body-parts`. |
| `tags` | array of strings | no | Extra tags. No spaces in a tag. |
| `image` | string | no | Path to a local image file to embed in the card. A relative path is resolved against the directory of the cards file, not the current directory. |
| `id` | string or integer | no | Stable identity, shown in the card footer. See below. |

Use plain text. Do not put HTML in fields.

## Allowed values

`pos`: `noun`, `verb`, `adj`, `adv`, `pron`, `prep`, `conj`, `interj`, `num`, `phrase`, `other`.

`level`: `a1`, `a2`, `b1`, `b2`, `c1`, `c2`.

## Forms per language

Always take the exact keys from `assets/languages/{code}.json`. Summary of the built-in profiles:

| Language | noun | verb | adj |
|---|---|---|---|
| `nb` | `gender`, `indefinite_singular`, `definite_singular`, `indefinite_plural`, `definite_plural` | `infinitive`, `present`, `past`, `perfect` | `positive_common`, `positive_neuter`, `positive_plural`, `comparative`, `superlative` |
| `de` | `gender`, `article`, `nominative`, `genitive`, `dative`, `accusative`, `plural` | `infinitive`, `present_ich`, `present_du`, `present_er`, `preterite_ich`, `perfect_hat` | `positive`, `comparative`, `superlative` |
| `en` | `singular`, `plural` | `base_form`, `past_simple`, `past_participle`, `present_participle`, `third_person` | `positive`, `comparative`, `superlative` |
| `es` | `gender`, `singular`, `plural` | `infinitive`, `present_yo`, `present_tu`, `present_el`, `present_nosotros`, `present_ellos`, `preterite_yo`, `preterite_el`, `imperfect_yo`, `future_yo`, `participle`, `gerund` | `masculine_singular`, `feminine_singular`, `masculine_plural`, `feminine_plural` |

Conventions:

- Noun `gender` is `m`, `f` or `n` (Norwegian: en/ei/et; German: der/die/das).
- Norwegian infinitive includes `å` (`å gå`); the perfect includes `har` (`har gått`).
- Norwegian adjective `comparative`/`superlative` may be left out when they do not exist.
- Do not add keys that are not listed for the language and POS.

## Examples

Norwegian noun (`nb`, Russian translations):

```json
{
  "id": "nb-food-001",
  "word": "melk",
  "translation": "молоко",
  "pos": "noun",
  "pronunciation": "мэльк",
  "forms": {
    "gender": "m",
    "indefinite_singular": "melk",
    "definite_singular": "melken",
    "indefinite_plural": "melker",
    "definite_plural": "melkene"
  },
  "example": "Jeg drikker et glass melk hver morgen.",
  "example_translation": "Я пью стакан молока каждое утро.",
  "level": "a1",
  "topic": "food"
}
```

Norwegian verb:

```json
{
  "id": "nb-food-002",
  "word": "å spise",
  "translation": "есть / кушать",
  "pos": "verb",
  "pronunciation": "спи́се",
  "forms": {
    "infinitive": "å spise",
    "present": "spiser",
    "past": "spiste",
    "perfect": "har spist"
  },
  "example": "Vi spiser middag klokken seks.",
  "example_translation": "Мы ужинаем в шесть часов.",
  "level": "a1",
  "topic": "food"
}
```

Norwegian adjective:

```json
{
  "id": "nb-food-003",
  "word": "sunn",
  "translation": "здоровый / полезный",
  "pos": "adj",
  "pronunciation": "сунн",
  "forms": {
    "positive_common": "sunn",
    "positive_neuter": "sunt",
    "positive_plural": "sunne",
    "comparative": "sunnere",
    "superlative": "sunnest"
  },
  "example": "Frukt og grønnsaker er sunt.",
  "example_translation": "Фрукты и овощи полезны.",
  "level": "a2",
  "topic": "food"
}
```

German noun (`de`, English translations):

```json
{
  "id": "de-food-001",
  "word": "Apfel",
  "translation": "apple",
  "pos": "noun",
  "pronunciation": "/ˈapfl̩/",
  "forms": {
    "gender": "m",
    "article": "der",
    "nominative": "der Apfel",
    "genitive": "des Apfels",
    "dative": "dem Apfel",
    "accusative": "den Apfel",
    "plural": "die Äpfel"
  },
  "example": "Ich esse jeden Tag einen Apfel.",
  "example_translation": "I eat an apple every day.",
  "level": "a1",
  "topic": "food"
}
```

Minimal valid card (only required fields):

```json
{ "word": "ja", "translation": "да", "pos": "interj" }
```

## Identity and updates (`id`)

Each card becomes one Anki note with a stable identity.

- With `id`: the note's identity comes from the `id`. Re-importing a deck built with the same `id`s **updates** those notes (fields, tags) instead of creating duplicates. The `id` is also shown in the card footer.
- Without `id`: the identity is derived from language + word + part of speech. Re-importing the same word and POS still updates the same note, but changing `word` (for example adding a homonym hint) creates a new note.
- Use unique `id`s within a file. A prefix per language and topic (`nb-food-001`) keeps them readable and avoids clashes between decks.
- To correct a card later, regenerate it with the same `id` and rebuild.

## Tags: level, topic, pos

The deck builder adds hierarchical Anki tags automatically, mirroring the CLI:

| Source | Tag |
|---|---|
| `level: "a2"` | `level::a2` |
| `topic: "food"` | `topic::food` |
| `pos: "noun"` | `pos::noun` |
| each entry of `tags` | the tag as written |

Hierarchical tags (`::`) show up as a tree in Anki's browser sidebar, so `topic::food` can be used to build filtered decks. Do not write `level::`, `topic::` or `pos::` yourself in `tags`; they are generated from the fields.

## Homonyms

If two cards would have the same `word`, disambiguate the `word` with a short hint **in the target language** in parentheses:

```json
{ "word": "tak (innvendig)", "translation": "потолок", "pos": "noun" }
{ "word": "tak (på huset)",  "translation": "крыша",   "pos": "noun" }
```

Never put the translation in the hint: the front of the card shows `word`, so it would give away the answer. Keep the hint short and give each homonym a different `id`.
