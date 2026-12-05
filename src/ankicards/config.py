"""Загрузка config.yaml и переменных окружения.

Конфиг кэшируется в памяти. Для перезагрузки — рестарт процесса.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from fnmatch import fnmatchcase
from functools import cache, lru_cache
from pathlib import Path
from typing import Literal

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_PACKAGE_DIR = Path(__file__).resolve().parent
# Корень git checkout'а, если пакет из него и импортирован (src/ankicards → ../..).
_SOURCE_ROOT = _PACKAGE_DIR.parents[1]


def _shipped_dir(name: str) -> Path:
    """languages/ или prompts/, приехавшие вместе с кодом: в wheel — копия внутри
    пакета (pyproject.toml → tool.hatch.build.targets.wheel.force-include), в
    editable-установке из checkout'а — каталог в его корне. Второе нужно, когда
    ANKIFORGEAI_ROOT указывает на каталог с одними данными: без него профили
    языков искались бы в src/ankicards/languages, которого в checkout'е нет."""
    bundled = _PACKAGE_DIR / name
    return bundled if bundled.is_dir() else _SOURCE_ROOT / name


BUNDLED_LANGUAGES_DIR = _shipped_dir("languages")
BUNDLED_PROMPTS_DIR = _shipped_dir("prompts")

# Явный корень проекта (issue #83) — где лежат config.yaml, .env, data/, media/.
ROOT_ENV_VAR = "ANKIFORGEAI_ROOT"

# Откуда взялся PROJECT_ROOT — для сообщений, которые этот путь показывают.
ROOT_SOURCE_LABELS: dict[str, str] = {
    "env": f"из {ROOT_ENV_VAR}",
    "package": "по расположению пакета",
    "cwd": "текущий каталог",
}


def resolve_project_root(
    env: Mapping[str, str] | None = None,
    source_root: Path = _SOURCE_ROOT,
    cwd: Path | None = None,
) -> tuple[Path, str]:
    """Корень проекта и его источник (ключ ROOT_SOURCE_LABELS), по убыванию приоритета:

    1. ANKIFORGEAI_ROOT, если задан, — явное указание всегда главнее догадок;
    2. checkout, из которого импортирован пакет (рядом с ним есть languages/);
    3. текущий каталог — установка из PyPI (pip/uv tool install): рядом с пакетом
       languages/ нет, config.yaml / data / media живут там, откуда запущен
       `ankiforgeai`, а languages/ и prompts/ берутся из копий в wheel.

    Второй пункт привязывает данные к исходникам, а не к cwd: под `PYTHONPATH` на
    воркдерево или с editable-установкой из другого checkout'а команда молча
    работает с чужой базой. ANKIFORGEAI_ROOT это перекрывает.
    """
    env = os.environ if env is None else env
    explicit = env.get(ROOT_ENV_VAR, "").strip()
    if explicit:
        return Path(explicit).expanduser().resolve(), "env"
    if (source_root / "languages").is_dir():
        return source_root, "package"
    return cwd or Path.cwd(), "cwd"


PROJECT_ROOT, PROJECT_ROOT_SOURCE = resolve_project_root()

DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config.yaml"


def shadowed_cwd_config(cwd: Path | None = None) -> Path | None:
    """config.yaml в текущем каталоге, который команда НЕ прочитает, потому что
    PROJECT_ROOT — другой каталог (issue #83); None, если такого расхождения нет.

    Типичный случай — запуск из основного checkout'а, когда код (а с ним и корень)
    взят из воркдерева: человек ждёт свою базу, а получает соседнюю.
    """
    here = cwd or Path.cwd()
    candidate = here / "config.yaml"
    if not candidate.is_file():
        return None
    if here.resolve() == PROJECT_ROOT.resolve():
        return None
    return candidate


def languages_dir() -> Path:
    """Root dir for language profiles: PROJECT_ROOT/languages, or the shipped copy if absent."""
    checkout_dir = PROJECT_ROOT / "languages"
    return checkout_dir if checkout_dir.is_dir() else BUNDLED_LANGUAGES_DIR


# ───────────── Pydantic-схемы для config.yaml ─────────────


class PathsConfig(BaseModel):
    db: Path
    logs_dir: Path
    audio_dir: Path
    images_dir: Path
    prompts_dir: Path


class DeckRule(BaseModel):
    """Одно правило `anki.deck_rules`: карточки с таким source и/или topic — в эту колоду.

    source и topic — шаблоны в духе fnmatch (`*`, `?`, `[...]`), с учётом регистра
    (fnmatchcase: обычный fnmatch на Windows регистр игнорирует). Заданы оба — должны
    совпасть оба. Карточка без source/topic под соответствующее условие не попадает:
    `topic: "*"` значит «любая тема», а не «тема не важна».

    Формы source, которые встречаются в базе (тег `source::` в Anki — то, что до
    первого двоеточия): `topic-gen` (`ingest topic`), `url:<адрес>` (`ingest url`),
    `manual`, а импорты из внешних наборов несут свой префикс и часто номер записи
    после двоеточия — `bildetema:V0001`. Поэтому почти всегда нужен шаблон
    (`bildetema:*`), а не точное имя: `source: bildetema` не совпадёт ни с одной.

    language — необязательное сужение правила до одного языкового профиля. Без него
    правило действует для всех языков, и его колода входит в `sync` каждого из них.
    """

    model_config = ConfigDict(extra="forbid")

    deck: str = Field(min_length=1)
    source: str | None = Field(default=None, min_length=1)
    topic: str | None = Field(default=None, min_length=1)
    language: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _needs_a_condition(self) -> DeckRule:
        if self.source is None and self.topic is None:
            raise ValueError(
                f"правило anki.deck_rules для колоды {self.deck!r} должно задать source "
                "и/или topic — без условия оно забирало бы все карточки, и правила после "
                "него никогда бы не срабатывали; колода для всех остальных — anki.deck_name"
            )
        return self

    def matches(self, *, source: str | None, topic: str | None, language: str) -> bool:
        if self.language is not None and self.language != language:
            return False
        if self.source is not None and (source is None or not fnmatchcase(source, self.source)):
            return False
        return self.topic is None or (topic is not None and fnmatchcase(topic, self.topic))


class AnkiConfig(BaseModel):
    url: str = "http://127.0.0.1:8765"
    deck_name: str = "Norsk"
    note_type: str = "LanguageCard"
    # Постоянная раскладка карточек по колодам (issue #85): первое совпавшее правило
    # решает, нет совпадения — deck_name. Живёт здесь, а не в language.yaml: какие
    # наборы держать в отдельных колодах — дело пользователя, не общего профиля языка.
    deck_rules: list[DeckRule] = Field(default_factory=list)

    def deck_for(self, *, source: str | None, topic: str | None, language: str) -> str:
        """Колода для карточки: первое подходящее правило, иначе deck_name."""
        for rule in self.deck_rules:
            if rule.matches(source=source, topic=topic, language=language):
                return rule.deck
        return self.deck_name

    def decks(self, language: str) -> list[str]:
        """Все колоды, куда могут попасть карточки языка: deck_name и колоды правил,
        применимых к language. Без повторов, в порядке объявления."""
        rule_decks = [
            rule.deck
            for rule in self.deck_rules
            if rule.language is None or rule.language == language
        ]
        return list(dict.fromkeys([self.deck_name, *rule_decks]))


class DedupeConfig(BaseModel):
    exact_match_field: str = "Word"
    fuzzy_threshold_review: float = 85
    fuzzy_threshold_auto: float = 70
    compare_fields: list[str] = Field(default_factory=lambda: ["Word", "Translation"])
    # Для нечётких совпадений спрашивать LLM "это дубликат или просто похожие слова",
    # вместо того чтобы всегда откладывать решение на человека (см. dedupe.judge_review).
    ai_adjudication: bool = True
    # Модель именно для judge_review (пусто = взять llm.model). Задача бинарная
    # (SAME/DIFFERENT/UNSURE), топовая/дорогая модель тут не нужна — можно
    # указать дешёвую/быструю, провайдер (llm.provider) при этом не меняется.
    judge_model: str = ""


class IngestConfig(BaseModel):
    url_max_size_mb: int = 5
    url_timeout_seconds: int = 30
    default_count: int = 20
    default_level: str = "A2"
    # Подсказка "пора на следующий уровень" (см. pipeline.check_level_progress) — минимум
    # карточек уровня в Anki (по уровням — половина от исследовательских оценок объёма
    # словаря на CEFR-уровень, см. DEVELOPER_GUIDE.md; колода тут лишь часть общего
    # словарного запаса, не единственный его источник, поэтому не берём цифры целиком)
    # и доля "зрелых" (interval >= level_progress_mature_interval_days дней — встроенное
    # в Anki определение mature card), после которых её показывать при push. C2 не
    # включён — с него уже некуда переходить (см. Level, максимальный уровень).
    level_progress_min_cards: dict[str, int] = Field(
        default_factory=lambda: {"a1": 250, "a2": 500, "b1": 1000, "b2": 2000, "c1": 4000}
    )
    level_progress_mature_ratio: float = 0.8
    level_progress_mature_interval_days: int = 21


class LLMConfig(BaseModel):
    provider: str = "openrouter"  # "anthropic" | "openrouter" | "claude_cli"
    model: str = "deepseek/deepseek-v4-flash"
    base_url: str = "https://openrouter.ai/api/v1"
    max_tokens: int = 4096
    temperature: float = 0.3
    # Таймаут headless-вызова `claude -p` (только provider: claude_cli) — SDK-провайдеры
    # (anthropic/openrouter) таймаутятся сами, а subprocess CLI по умолчанию не ограничен.
    # 600, а не 120: каждый такой вызов заново поднимает CLI с полным системным
    # промптом, а batch-стадии enrichment просят у модели формы/примеры сразу на
    # десятки слов — замеренный вызов на 25 существительных шёл больше пяти минут.
    # На 120 с он не отваливался «быстро и понятно», а уходил в три ретрая по две
    # минуты и в итоге ронял всю пачку карточек обратно в review.
    claude_cli_timeout_seconds: int = 600


class TTSConfig(BaseModel):
    voice_male: str = "nb-NO-FinnNeural"
    voice_female: str = "nb-NO-PernilleNeural"
    default_voice: str = "female"
    rate: str = "+0%"
    pitch: str = "+0Hz"


class ImagesConfig(BaseModel):
    enabled: bool = True
    provider: str = "unsplash"  # "unsplash" | "pexels" | "pixabay" | "openverse"
    # Если provider не дал результата (пусто/403/429/5xx/нет ключа), пробовать эти
    # провайдеры по очереди (issue #73). Провайдеры без настроенного ключа в цепочке
    # просто пропускаются (RuntimeError -> continue, см. search_images) — openverse
    # ключа не требует и всегда доступен как последний рубеж.
    fallback_providers: list[str] = Field(
        default_factory=lambda: ["pexels", "pixabay", "openverse"]
    )
    per_page: int = 5
    only_for_pos: list[str] = Field(default_factory=lambda: ["noun"])
    max_size_kb: int = 500
    resize_to: tuple[int, int] = (600, 600)


class ReviewConfig(BaseModel):
    mode: str = "semiauto"  # manual / semiauto / auto
    auto_accept_below_score: bool = True


class EnrichConfig(BaseModel):
    """Какие стадии обогащения запускать (настраивается в setup wizard)."""

    grammar: bool = True
    examples: bool = True
    pronunciation: bool = True


class LoggingConfig(BaseModel):
    level: str = "INFO"
    json_logs: bool = True
    human_logs: bool = True


class NotificationConfig(BaseModel):
    """Один канал доставки уведомлений (см. notify/): "webhook" | "telegram"."""

    type: str = "webhook"
    enabled: bool = True

    # ── type: webhook ──
    url: str = ""
    # "text" — готовое Telegram-flavored сообщение (для n8n и т.п.);
    # "json" — сырой report целиком, для посредника со своей маршрутизацией (Hermes и т.п.)
    format: str = "text"

    # ── type: telegram (прямой Bot API, без посредника, см. notify/telegram.py) ──
    # token — реальное значение держим в .env (Secrets.notify_telegram_token,
    # см. .env.example), не здесь: этот файл коммитится в публичный репозиторий.
    token: str = ""
    chat_id: str = ""
    topic_id: int | None = None  # message_thread_id, для топиков в группах
    parse_mode: str = "Markdown"


class TagsConfig(BaseModel):
    topic_prefix: str = "topic"
    level_prefix: str = "level"
    pos_prefix: str = "pos"
    source_prefix: str = "source"


NoteFieldSlot = Literal[
    "front_title",
    "front_sub",
    "front_audio",
    "image",
    "pos",
    "translation",
    "example",
    "forms",
    "level",
    "topic",
    "id",
]


class NoteFieldDef(BaseModel):
    """Одно поле Anki Note Type: источник данных (FIELD_RESOLVERS в anki/notetype.py)
    и место в шаблоне карточки (slot). front_title/front_sub/pos/front_audio
    рендерятся и на фронте, и в шапке бэка — оба билдера шаблона читают их по слоту
    напрямую (front_template()/_build_header() в anki/notetype.py). image — только
    на бэке (колонка рядом с examples/forms)."""

    name: str
    source: str
    slot: NoteFieldSlot = "translation"
    optional: bool = False  # guarded-поля: {{#Field}}...{{/Field}}
    label_key: str | None = None  # ключ в back_labels/EN_BACK_LABELS; по умолчанию name.lower()
    css_class: str | None = None  # по умолчанию name.lower()
    # example-поле: не открывать свою пару, вложить в пару предыдущего example-поля
    # (например ExampleTranslation внутрь Example — один блок "пример + перевод")
    nest_in_previous: bool = False


class AnkiProfileConfig(BaseModel):
    """anki: секция в language.yaml — колода, Note Type и (опционально) схема полей.

    fields=None означает "использовать DEFAULT_FIELDS" (anki/notetype.py) —
    сегодняшний фиксированный набор из 12 полей.
    """

    deck_name: str = ""
    note_type: str = "LanguageCard"
    fields: list[NoteFieldDef] | None = None


class LanguageConfig(BaseModel):
    """Языковой профиль — загружается из languages/{code}/language.yaml."""

    code: str
    name: str
    article: bool = False
    pos_labels: dict[str, str] = Field(default_factory=dict)
    forms: dict[str, list[dict]] = Field(default_factory=dict)
    tts: dict[str, str] = Field(default_factory=dict)
    anki: AnkiProfileConfig = Field(default_factory=AnkiProfileConfig)
    back_labels: dict[str, str] = Field(default_factory=dict)
    # Темы, которых нет в источнике-словаре, но которые нужны словам из учебника
    # (глаголы, признаки, служебные слова). Дополняют список тем, уже
    # встречающихся в базе — см. enrich/topics.py. Значение — пояснение для
    # модели: по одному имени `småord::andre` не догадаться, что туда идёт,
    # а темы из картинного словаря говорят сами за себя и пояснений не имеют.
    extra_topics: dict[str, str] = Field(default_factory=dict)
    # Служебные слова, которые учебник ставит перед словарной формой, а словарь —
    # нет: показатель инфинитива и неопределённые артикли («å spise», «ei/en seng»
    # против «spise», «seng»). dedupe.py срезает первый токен слова, если он в
    # этом списке и за ним что-то есть — иначе «en kafé» из списка слов не
    # находил «kafé» из картинного словаря и шёл в базу второй раз. Одиночное
    # «en» (числительное) не трогается: срезать нечего.
    lemma_prefixes: list[str] = Field(default_factory=list)

    @property
    def prompts_dir(self) -> Path:
        return languages_dir() / self.code / "prompts"


# Английские подписи бэк-стороны карточки — альтернатива дефолтным русским
# back_labels из languages/{code}/language.yaml (все языковые профили сейчас
# зашивают русские подписи). Выбирается в setup wizard (config.ui_language).
EN_BACK_LABELS: dict[str, str] = {
    "translation": "Translation",
    "part_of_speech": "Part of Speech",
    "grammar": "Grammar",
    "example": "Example",
    "example_translation": "Example Translation",
    "pronunciation": "Pronunciation",
    "level": "Level",
    "topic": "Topic",
}


class Config(BaseModel):
    language: str = "nb"  # код целевого языка → languages/{code}/language.yaml
    ui_language: str = "ru"  # язык подписей бэк-стороны карточки: "ru" | "en"
    transcription: str = "practical"  # тип транскрипции произношения: "practical" | "ipa"
    # Сколько карточек обрабатывать одновременно на per-card стадиях
    # enrich_and_generate_media (translation, TTS, поиск/скачивание картинок —
    # см. pipeline.py). Эти стадии не батчатся в один LLM/API-вызов (в отличие
    # от grammar/examples/pronunciation), поэтому раньше N карточек означало
    # N последовательных round-trip'ов. Выше — быстрее ingest, но больше
    # одновременных запросов к провайдеру картинок (следи за его rate limit).
    concurrency: int = 5
    paths: PathsConfig
    anki: AnkiConfig
    dedupe: DedupeConfig
    ingest: IngestConfig
    llm: LLMConfig
    tts: TTSConfig
    images: ImagesConfig
    review: ReviewConfig
    enrich: EnrichConfig = Field(default_factory=EnrichConfig)
    logging: LoggingConfig
    tags: TagsConfig
    notifications: list[NotificationConfig] = Field(default_factory=list)

    def resolve_paths(self) -> None:
        """Сделать относительные пути абсолютными от корня проекта."""
        for field in type(self.paths).model_fields:
            value = getattr(self.paths, field)
            if not value.is_absolute():
                setattr(self.paths, field, PROJECT_ROOT / value)

        # prompts/ — bundled read-only ресурс (как languages/, см. languages_dir()
        # выше), не runtime-директория вроде db/logs/media. Если её нет рядом с
        # PROJECT_ROOT (pip install вне git checkout), падаем на копию из wheel —
        # иначе прочитать prompt без per-language копии (напр. dedupe_judge.md,
        # см. issue #38) невозможно.
        if not self.paths.prompts_dir.is_dir():
            self.paths.prompts_dir = BUNDLED_PROMPTS_DIR


# ───────────── Секреты из .env ─────────────


class Secrets(BaseSettings):
    """Чувствительные данные из переменных окружения."""

    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    anthropic_api_key: str = ""
    openrouter_api_key: str = ""
    openrouter_key_enrich: str = ""
    openrouter_key_dedupe: str = ""
    unsplash_access_key: str = ""
    pexels_api_key: str = ""
    pixabay_api_key: str = ""
    # Переопределяет notifications[].url из config.yaml — тот файл публичный,
    # реальный адрес (может содержать bot-токен) держим тут (см. notify/webhook.py).
    notify_webhook_url: str = ""
    # Переопределяет notifications[].token из config.yaml — тот файл публичный,
    # реальный bot-токен держим тут (см. notify/telegram.py).
    notify_telegram_token: str = ""


# ───────────── API ─────────────


@lru_cache(maxsize=1)
def _cached_config(path: Path | None = None) -> Config:
    """Загрузить и закэшировать конфигурацию из файла."""
    cfg_path = path or DEFAULT_CONFIG_PATH
    with cfg_path.open(encoding="utf-8") as f:
        raw = yaml.safe_load(f)
    cfg = Config.model_validate(raw)
    cfg.resolve_paths()
    return cfg


# Активный override (issue #63: --language на CLI-командах) — единственное
# "текущее" значение на процесс, не конкурентный кэш на несколько языков сразу
# (это осознанно за рамками фичи, см. CLAUDE.md/issue #63). Нужен, потому что
# get_config() дёргается напрямую (без параметра cfg) из load_prompt() (llm.py)
# и notetype._current_language() — передать туда переопределённый Config как
# аргумент некуда, поэтому переопределяем то, что вернёт сам get_config().
_config_override: Config | None = None


def set_config_override(cfg: Config) -> None:
    """Подменить get_config() на `cfg` до конца процесса (или clear_config_override())."""
    global _config_override
    _config_override = cfg


def clear_config_override() -> None:
    """Сбросить override — используется в тестах между кейсами."""
    global _config_override
    _config_override = None


def get_config(path: Path | None = None) -> Config:
    """Загрузить конфигурацию (с кэшем) либо вернуть активный override."""
    if _config_override is not None:
        return _config_override
    return _cached_config(path)


def with_language(cfg: Config, language: str) -> Config:
    """Копия `cfg` с другим language: — валидирует, что languages/{language}/
    существует (переиспользует ошибку get_language()), не трогает кэш get_config()."""
    get_language(language)
    return cfg.model_copy(update={"language": language})


def resolve_anki_profile(cfg: Config) -> AnkiConfig:
    """Deck/note_type для активного языка: сначала languages/{code}/language.yaml
    (anki.deck_name/note_type), пусто в профиле — fallback на глобальный cfg.anki
    (см. AnkiProfileConfig.deck_name — пустая строка по умолчанию значит "не задано").

    Нужен, потому что cfg.anki.* — статическая копия, которую setup_wizard пишет в
    config.yaml один раз для языка, активного на момент setup (issue #63): без этой
    функции AnkiConnect/sync/check_level_progress продолжали бы читать deck/note_type
    языка, который был активен при setup, а не текущего cfg.language.

    deck_rules берутся из config.yaml как есть: в профиле языка их нет, и deck_name
    выше для них лишь колода «по умолчанию» — см. AnkiConfig.deck_for/decks.
    """
    profile = get_language(cfg.language).anki
    return AnkiConfig(
        url=cfg.anki.url,
        deck_name=profile.deck_name or cfg.anki.deck_name,
        note_type=profile.note_type or cfg.anki.note_type,
        deck_rules=cfg.anki.deck_rules,
    )


@lru_cache(maxsize=1)
def get_secrets() -> Secrets:
    """Загрузить секреты из .env."""
    load_dotenv(PROJECT_ROOT / ".env")
    return Secrets()


@cache
def get_language(target: str | None = None) -> LanguageConfig:
    """Загрузить языковой профиль из languages/{target}/language.yaml."""
    code = target or "nb"
    lang_path = languages_dir() / code / "language.yaml"
    if not lang_path.exists():
        raise FileNotFoundError(f"Language file not found: {lang_path}")
    with lang_path.open(encoding="utf-8") as f:
        raw = yaml.safe_load(f)
    lang = LanguageConfig.model_validate(raw)
    return lang
