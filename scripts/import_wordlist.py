"""Импорт словарного списка курса (word;translation;chapter) в pipeline.

Формат строки (без заголовка): `слово;перевод;тег главы` (";" — разделитель,
поддерживаются кавычки для полей с ";" внутри перевода).

Отличия от `ingest topic`/`ingest url`:
- перевод уже дан в файле, повторно у LLM не спрашивается;
- часть речи в файле не указана — определяется эвристикой (инфинитив глагола
  в скобках вида "(å komme)") + батч-классификацией через LLM для остального;
- строки, которые уже являются готовым предложением (оканчиваются на . ! ? …
  и содержат пробел), помечаются как pos=phrase и НЕ получают сгенерированный
  пример — сама строка уже пример словоупотребления, дублировать её в поля
  example/example_translation незачем;
- третья колонка "kapN X_Y" разбивается на topic=kapN (даёт тег topic::kapN)
  и кастомный тег lesson::X_Y.

Прогоняет: dedupe (fuzzy против staging + Anki-кэша) → pronunciation → grammar
→ examples (кроме готовых предложений) → translation.image_query (только для
noun, чтобы картинки искались по англ. глоссу) → audio (TTS) → images (noun).
Карточки сохраняются со статусом approved (или review, если что-то из
enrichment не удалось) — push в Anki НЕ выполняется, это отдельный шаг
(`ankiforgeai push`).

Запуск: python scripts/import_wordlist.py <файл.csv>
"""

from __future__ import annotations

import asyncio
import csv
import json
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ankicards.config import get_config  # noqa: E402
from ankicards.db import Database  # noqa: E402
from ankicards.dedupe import check_card, judge_review  # noqa: E402
from ankicards.enrich.examples import enrich_example_batch  # noqa: E402
from ankicards.enrich.grammar import INFLECTED_POS, enrich_grammar_batch  # noqa: E402
from ankicards.enrich.pronunciation import enrich_pronunciation_batch  # noqa: E402
from ankicards.enrich.translation import enrich_translation  # noqa: E402
from ankicards.llm import call_json, load_prompt  # noqa: E402
from ankicards.media.images import attach_image  # noqa: E402
from ankicards.media.tts import generate_audio  # noqa: E402
from ankicards.models import POS, Card, Status  # noqa: E402

INFINITIVE_RE = re.compile(r"\(å ([^)]+)\)")
SENTENCE_END_RE = re.compile(r"[.!?…]\s*$")
CLASSIFY_BATCH = 40
ENRICH_BATCH = 20

VALID_POS = {p.value for p in POS}


def parse_csv(path: Path) -> list[dict]:
    rows: list[dict] = []
    with path.open(encoding="utf-8-sig", newline="") as f:
        for raw_line in csv.reader(f, delimiter=";", quotechar='"'):
            if not raw_line or not any(cell.strip() for cell in raw_line):
                continue
            if len(raw_line) < 3:
                print(f"  ! пропущена строка (меньше 3 колонок): {raw_line}")
                continue
            word, translation, tag = raw_line[0].strip(), raw_line[1].strip(), raw_line[2].strip()
            if not word or not translation:
                continue
            rows.append({"raw_word": word, "translation": translation, "tag": tag})
    return rows


def split_tag(tag: str) -> tuple[str | None, str | None]:
    parts = tag.split(None, 1)
    if not parts:
        return None, None
    chapter = parts[0] or None
    lesson = parts[1].strip() if len(parts) > 1 else None
    return chapter, lesson


def preprocess(row: dict) -> dict:
    """Извлечь инфинитив глагола из подсказки в переводе, пометить готовые предложения."""
    word = row["raw_word"]
    translation = row["translation"]
    is_verb_hint = False

    m = INFINITIVE_RE.search(translation)
    if m:
        # "(å pleie å …)" — тянем инфинитив до вложенного "å " или многоточия,
        # чтобы не захватить обрезанный курсом хвост подсказки целиком.
        inf = re.split(r"\s+å\s+|…", m.group(1).strip())[0].strip()
        word = f"å {inf}"
        translation = INFINITIVE_RE.sub("", translation).strip()
        translation = re.sub(r"\s{2,}", " ", translation).strip(" ,;")
        is_verb_hint = True

    is_sentence = bool(SENTENCE_END_RE.search(row["raw_word"])) and " " in row["raw_word"]

    chapter, lesson = split_tag(row["tag"])

    return {
        "word": word,
        "translation": translation,
        "is_verb_hint": is_verb_hint,
        "is_sentence": is_sentence,
        "chapter": chapter,
        "lesson": lesson,
    }


async def classify_pos(entries: list[dict], language: str) -> dict[int, POS]:
    """Батч-классификация части речи для записей без эвристики (verb-hint/sentence)."""
    result: dict[int, POS] = {}
    if not entries:
        return result

    for start in range(0, len(entries), CLASSIFY_BATCH):
        batch = entries[start : start + CLASSIFY_BATCH]
        payload = [
            {"id": str(idx), "word": e["word"], "translation": e["translation"]}
            for idx, e in batch
        ]
        print(f"  классификация POS: батч {start // CLASSIFY_BATCH + 1} ({len(batch)} слов)...")
        try:
            raw = await call_json(
                load_prompt(
                    "classify_pos",
                    words_json=json.dumps(payload, ensure_ascii=False),
                ),
                stage="enrich",
            )
        except Exception as e:
            print(f"    ! ошибка классификации батча: {e}")
            continue
        if not isinstance(raw, list):
            print(f"    ! LLM вернул не массив: {type(raw).__name__}")
            continue
        for item in raw:
            if not isinstance(item, dict) or "id" not in item:
                continue
            try:
                idx = int(item["id"])
            except (TypeError, ValueError):
                continue
            pos_raw = str(item.get("pos", "")).lower().strip()
            if pos_raw in VALID_POS:
                result[idx] = POS(pos_raw)
    return result


def build_card(entry: dict, language: str, pos: POS) -> Card:
    tags = [f"lesson::{entry['lesson']}"] if entry["lesson"] else []
    return Card(
        language=language,
        word=entry["word"],
        translation=entry["translation"],
        pos=pos,
        topic=entry["chapter"],
        source="wordlist-import",
        tags=tags,
        status=Status.PENDING,
    )


async def run_stage(name: str, coro) -> None:
    try:
        await coro
    except Exception as e:
        print(f"    ! ошибка стадии {name}: {e}")


async def main() -> None:
    if len(sys.argv) < 2:
        print(f"Использование: python {sys.argv[0]} <файл.csv>")
        sys.exit(1)
    csv_path = Path(sys.argv[1])
    if not csv_path.exists():
        print(f"Файл не найден: {csv_path}")
        sys.exit(1)

    t0 = time.monotonic()
    cfg = get_config()
    db = Database(cfg.paths.db)

    print(f"Читаю {csv_path} ...")
    raw_rows = parse_csv(csv_path)
    print(f"Строк прочитано: {len(raw_rows)}")

    processed = [preprocess(r) for r in raw_rows]

    to_classify = [(i, e) for i, e in enumerate(processed) if not e["is_verb_hint"] and not e["is_sentence"]]
    print(f"Эвристика: verb-hint={sum(e['is_verb_hint'] for e in processed)}, "
          f"sentence={sum(e['is_sentence'] for e in processed)}, "
          f"нужна LLM-классификация={len(to_classify)}")

    classified = await classify_pos(to_classify, cfg.language)

    cards: list[Card] = []
    sentence_flags: list[bool] = []
    pos_counts: dict[str, int] = {}
    for i, e in enumerate(processed):
        if e["is_verb_hint"]:
            pos = POS.VERB
        elif e["is_sentence"]:
            pos = POS.PHRASE
        else:
            pos = classified.get(i, POS.OTHER)
        card = build_card(e, cfg.language, pos)
        cards.append(card)
        sentence_flags.append(e["is_sentence"])
        pos_counts[pos.value] = pos_counts.get(pos.value, 0) + 1

    print(f"Распределение по частям речи: {pos_counts}")

    # ─── Dedupe ───
    accepted: list[tuple[Card, bool]] = []
    merged = 0
    review = 0
    for card, is_sentence in zip(cards, sentence_flags):
        decision = check_card(card, db, cfg)
        decision = await judge_review(card, decision, cfg)
        if decision.decision == "merge":
            merged += 1
            db.log_action(
                "skip_duplicate",
                card_id=None,
                details={"word": card.word, "reason": decision.reason},
            )
            continue
        if decision.decision == "review":
            card.status = Status.REVIEW
            db.insert_card(card)
            review += 1
            continue
        db.insert_card(card)
        accepted.append((card, is_sentence))

    print(f"Dedupe: merged(дубли)={merged}, review(нужна проверка)={review}, "
          f"new(приняты)={len(accepted)}")

    if not accepted:
        print("Нечего обогащать — выходим.")
        return

    stats = {"pronunciation": 0, "grammar": 0, "examples": 0, "translation": 0, "audio": 0, "images": 0, "errors": 0}
    incomplete: set[int] = set()

    for start in range(0, len(accepted), ENRICH_BATCH):
        batch = accepted[start : start + ENRICH_BATCH]
        batch_cards = [c for c, _ in batch]
        n = start // ENRICH_BATCH + 1
        total_batches = (len(accepted) + ENRICH_BATCH - 1) // ENRICH_BATCH
        print(f"\n--- Батч {n}/{total_batches}: {len(batch_cards)} карт ---")

        if cfg.enrich.pronunciation:
            await run_stage("pronunciation", enrich_pronunciation_batch(batch_cards))

        if cfg.enrich.grammar:
            await run_stage("grammar", enrich_grammar_batch(batch_cards))

        if cfg.enrich.examples:
            example_targets = [c for c, is_sentence in batch if not is_sentence]
            if example_targets:
                await run_stage("examples", enrich_example_batch(example_targets))

        noun_cards = [c for c in batch_cards if c.pos == POS.NOUN]
        if noun_cards:
            sem = asyncio.Semaphore(cfg.concurrency)

            async def _translate_one(card: Card) -> None:
                async with sem:
                    try:
                        await enrich_translation(card)
                    except Exception as e:
                        print(f"    ! translation error {card.word}: {e}")

            await asyncio.gather(*(_translate_one(c) for c in noun_cards))

        sem = asyncio.Semaphore(cfg.concurrency)

        async def _audio_one(card: Card) -> None:
            async with sem:
                try:
                    await generate_audio(card, cfg)
                    stats["audio"] += 1
                except Exception as e:
                    stats["errors"] += 1
                    print(f"    ! audio error {card.word}: {e}")

        tasks = [_audio_one(c) for c in batch_cards]

        if cfg.images.enabled:
            async def _image_one(card: Card) -> None:
                async with sem:
                    try:
                        await attach_image(card, cfg, auto_pick=True)
                        if card.image:
                            stats["images"] += 1
                    except Exception as e:
                        print(f"    ! image error {card.word}: {e}")

            for c in batch_cards:
                if c.pos.value in cfg.images.only_for_pos:
                    tasks.append(_image_one(c))

        await asyncio.gather(*tasks)

        for card in batch_cards:
            is_incomplete = (
                (card.pos in INFLECTED_POS and not card.forms)
                or (not card.pronunciation and cfg.enrich.pronunciation)
                or not card.audio
            )
            if is_incomplete:
                incomplete.add(card.id)
            card.status = Status.REVIEW if is_incomplete else Status.APPROVED
            db.update_card(card)

        print(f"    готово: audio={stats['audio']} images={stats['images']} errors={stats['errors']}")

    approved = len(accepted) - len(incomplete)
    elapsed = time.monotonic() - t0
    print(f"\n{'=' * 50}")
    print("Готово.")
    print(f"  всего строк в файле:     {len(raw_rows)}")
    print(f"  дубликаты (merge):       {merged}")
    print(f"  на ручную проверку:      {review + len(incomplete)}")
    print(f"  approved (готовы к push): {approved}")
    print(f"  аудио сгенерировано:     {stats['audio']}")
    print(f"  картинок найдено:        {stats['images']}")
    print(f"  ошибок:                  {stats['errors']}")
    print(f"  время:                   {elapsed:.0f}s")
    print("\nДальше: `ankiforgeai push --json` когда будете готовы отправить в Anki.")


if __name__ == "__main__":
    asyncio.run(main())
