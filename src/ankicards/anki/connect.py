"""HTTP-клиент к AnkiConnect.

Документация: https://foosoft.net/projects/anki-connect/
Все вызовы — POST на cfg.anki.url, тело {"action", "version": 6, "params"}.

Используемые actions:
- deckNames / createDeck
- modelNames / modelFieldNames / createModel / updateModelTemplates / updateModelStyling
- addNote / updateNoteFields / deleteNotes
- findNotes / notesInfo
- multi  — несколько actions одним HTTP-запросом; `ankiforgeai update` шлёт через
  него updateNoteFields и addTags сразу на кусок заметок
- findCards / cardsInfo  — данные о повторениях (interval/reps), не про заметки
- storeMediaFile  — загрузить mp3/jpg в collection.media
"""

from __future__ import annotations

import base64
from collections.abc import Awaitable, Callable, Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import httpx

from .._net import http_retry
from ..config import Config, resolve_anki_profile
from ..log import get_logger

if TYPE_CHECKING:
    from ..models import Card

logger = get_logger(__name__)

ANKI_CONNECT_VERSION = 6
DEFAULT_TIMEOUT = 30.0


# Так Anki отвечает на addNote, когда в колоде уже есть заметка с тем же первым полем
# (Word): "cannot create note because it is a duplicate". Омонимы (tre, vest, bolle)
# упираются именно в это — см. issue #84.
DUPLICATE_NOTE_MARKER = "duplicate"


class AnkiConnectError(Exception):
    """Ошибка от AnkiConnect или сетевая."""


class AnkiDuplicateNoteError(AnkiConnectError):
    """addNote отклонён проверкой дубликатов первого поля: заметка с таким Word уже есть.

    Подкласс AnkiConnectError — старые `except AnkiConnectError` его по-прежнему ловят."""


async def search_decks(
    find: Callable[[str], Awaitable[list[int]]], decks: Iterable[str], query: str = ""
) -> list[int]:
    """Выполнить поиск (find_notes или find_cards) по каждой колоде и склеить без повторов.

    `deck:X` в Anki матчит и подколоды: при колодах `Norsk` и `Norsk::Læreboka`
    заметка из второй приходит из обоих запросов — и считается один раз.
    Порядок — как пришло, первое появление.
    """
    found: dict[int, None] = {}
    for deck in dict.fromkeys(decks):
        full = f'deck:"{deck}" {query}'.strip()
        for item_id in await find(full):
            found.setdefault(int(item_id), None)
    return list(found)


class AnkiConnect:
    """Тонкая обёртка над AnkiConnect API."""

    def __init__(
        self, cfg: Config, timeout: float = DEFAULT_TIMEOUT, deck: str | None = None
    ) -> None:
        profile = resolve_anki_profile(cfg)
        self.url = profile.url
        # deck — разовая подмена колоды на один запуск (`push --deck`): перекрывает
        # и колоду профиля языка, и правила anki.deck_rules — все карточки этого
        # запуска идут в неё. Пустая строка — «не задано».
        self.deck = deck or profile.deck_name
        self._deck_override = deck or None
        self._profile = profile
        self.note_type = profile.note_type
        self._timeout = timeout

    def deck_for(self, card: Card) -> str:
        """Колода, в которую идёт карточка: `--deck`, если задан, иначе первое
        совпавшее правило anki.deck_rules, иначе колода профиля языка."""
        if self._deck_override:
            return self._deck_override
        return self._profile.deck_for(source=card.source, topic=card.topic, language=card.language)

    @http_retry
    async def _post(self, payload: dict[str, Any]) -> Any:
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            response = await client.post(self.url, json=payload)
            response.raise_for_status()
            return response.json()

    async def _call(self, action: str, **params: Any) -> Any:
        """Вызвать AnkiConnect action и вернуть result."""
        payload = {"action": action, "version": ANKI_CONNECT_VERSION, "params": params}
        logger.debug("anki.call", action=action)
        try:
            data = await self._post(payload)
        except httpx.HTTPError as e:
            logger.warning("anki.http_error", action=action, error=str(e))
            raise AnkiConnectError(f"HTTP error calling {action}: {e}") from e

        if not isinstance(data, dict) or "error" not in data or "result" not in data:
            logger.warning("anki.malformed_response", action=action)
            raise AnkiConnectError(f"Malformed AnkiConnect response for {action}: {data!r}")
        if data["error"] is not None:
            logger.warning("anki.error", action=action, error=data["error"])
            if action == "addNote" and DUPLICATE_NOTE_MARKER in str(data["error"]).lower():
                raise AnkiDuplicateNoteError(f"AnkiConnect error on {action}: {data['error']}")
            raise AnkiConnectError(f"AnkiConnect error on {action}: {data['error']}")
        return data["result"]

    # ───────────── Deck ─────────────

    async def deck_names(self) -> list[str]:
        return cast(list[str], await self._call("deckNames"))

    async def ensure_deck(self, *decks: str) -> None:
        """Создать колоды, которых ещё нет; без аргументов — self.deck."""
        existing = set(await self.deck_names())
        for deck in dict.fromkeys(decks or (self.deck,)):
            if deck not in existing:
                await self._call("createDeck", deck=deck)

    # ───────────── Model / Note Type ─────────────

    async def model_names(self) -> list[str]:
        return cast(list[str], await self._call("modelNames"))

    async def model_field_names(self, model_name: str) -> list[str]:
        """Реальный список полей Note Type в Anki — для сверки со схемой в коде
        (anki.fields в language.yaml), которую init никогда не пушит автоматически
        для уже существующего Note Type (только Front/Back/CSS, см. update_model_*)."""
        return cast(list[str], await self._call("modelFieldNames", modelName=model_name))

    async def create_model(
        self,
        model_name: str,
        fields: list[str],
        css: str,
        card_templates: list[dict[str, str]],
    ) -> Any:
        """Создать Note Type. card_templates: [{"Name","Front","Back"}]."""
        return await self._call(
            "createModel",
            modelName=model_name,
            inOrderFields=fields,
            css=css,
            cardTemplates=card_templates,
        )

    async def update_model_templates(
        self, model_name: str, templates: dict[str, dict[str, str]]
    ) -> None:
        """Обновить Front/Back шаблоны существующего Note Type.

        templates: {"<card_template_name>": {"Front": ..., "Back": ...}}.
        createModel — разовая операция; чтобы изменения front_template()/back_template()
        доходили до Anki для уже созданного Note Type, их нужно пушить отдельно.
        """
        await self._call(
            "updateModelTemplates",
            model={"name": model_name, "templates": templates},
        )

    async def update_model_styling(self, model_name: str, css: str) -> None:
        """Обновить CSS существующего Note Type (см. update_model_templates)."""
        await self._call(
            "updateModelStyling",
            model={"name": model_name, "css": css},
        )

    # ───────────── Notes ─────────────

    async def add_note(
        self, fields: dict[str, str], tags: list[str], deck: str | None = None
    ) -> int:
        """Добавить заметку в deck (по умолчанию self.deck), вернуть note_id."""
        note = {
            "deckName": deck or self.deck,
            "modelName": self.note_type,
            "fields": fields,
            "tags": tags,
            "options": {
                "allowDuplicate": False,
                "duplicateScope": "deck",
            },
        }
        return cast(int, await self._call("addNote", note=note))

    async def update_note_fields(self, note_id: int, fields: dict[str, str]) -> None:
        await self._call(
            "updateNoteFields",
            note={"id": note_id, "fields": fields},
        )

    async def multi(
        self, actions: list[tuple[str, dict[str, Any]]]
    ) -> list[tuple[Any, str | None]]:
        """Выполнить несколько actions одним HTTP-запросом; вернуть (result, error)
        на каждый — в том же порядке.

        Ошибка одного action не роняет вызов целиком: AnkiConnect выполняет
        остальные и кладёт текст ошибки в соответствующий элемент, а решать, что с
        ней делать, остаётся вызывающему (одна битая заметка не должна отменять
        запись в остальные). AnkiConnectError — только если не удался сам запрос.

        version проставляется каждому вложенному action явно: без него AnkiConnect
        отвечает на него в старом формате v4 — голым результатом, без поля error.
        """
        if not actions:
            return []
        payload = [
            {"action": action, "version": ANKI_CONNECT_VERSION, "params": params}
            for action, params in actions
        ]
        raw = await self._call("multi", actions=payload)
        if not isinstance(raw, list) or len(raw) != len(actions):
            raise AnkiConnectError(f"Malformed AnkiConnect response for multi: {raw!r}")
        results: list[tuple[Any, str | None]] = []
        for item in raw:
            if isinstance(item, dict) and "error" in item and "result" in item:
                error = item["error"]
                results.append((item["result"], None if error is None else str(error)))
            else:
                results.append((item, None))
        return results

    async def delete_notes(self, note_ids: list[int]) -> None:
        await self._call("deleteNotes", notes=note_ids)

    async def find_notes(self, query: str) -> list[int]:
        """Поиск заметок по Anki-синтаксису ('deck:Norsk Word:gå')."""
        return cast(list[int], await self._call("findNotes", query=query))

    async def notes_info(self, note_ids: list[int]) -> list[dict]:
        """Получить детали заметок (поля, теги).

        На id, которого в коллекции уже нет, AnkiConnect отдаёт пустой словарь на
        его месте, а не ошибку на весь запрос."""
        if not note_ids:
            return []
        return cast(list[dict], await self._call("notesInfo", notes=note_ids))

    async def find_cards(self, query: str) -> list[int]:
        """Поиск карточек (не заметок) по Anki-синтаксису — для доступа к interval/reps
        через cards_info (заметки этих данных не несут, только сами карточки)."""
        return cast(list[int], await self._call("findCards", query=query))

    async def cards_info(self, card_ids: list[int]) -> list[dict]:
        """Данные о повторениях карточек: interval, reps, queue, type, ..."""
        if not card_ids:
            return []
        return cast(list[dict], await self._call("cardsInfo", cards=card_ids))

    # ───────────── Media ─────────────

    async def store_media(
        self, filename: str, file_path: Path, delete_existing: bool = False
    ) -> str:
        """Загрузить файл в collection.media. Возвращает имя файла в Anki.

        Возвращённое имя может отличаться от запрошенного — и вызывающий обязан
        подставлять в заметку именно его, а не то, что просил.

        collection.media — одна плоская папка на всю коллекцию, общая для всех
        колод. А имена у нас вида `{card.id}_{language}.mp3`, и card.id уникален
        лишь внутри одной базы SQLite. Две базы дают два файла `1_nb.mp3` с разным
        содержимым, и storeMediaFile со значением deleteExisting по умолчанию
        (true) молча затирает чужой — заметка, которая на него ссылалась,
        начинает проигрывать чужое слово. Так и вышло: отправка 1223 карточек из
        второй базы переписала аудио всем 297 заметкам соседней колоды.

        deleteExisting=False снимает это: одинаковое содержимое кладётся под тем
        же именем (повторный push карточки ничего не плодит), а расходящееся —
        под именем с хэшем содержимого, которое и возвращается.
        """
        data = file_path.read_bytes()
        encoded = base64.b64encode(data).decode("ascii")
        return cast(
            str,
            await self._call(
                "storeMediaFile",
                filename=filename,
                data=encoded,
                deleteExisting=delete_existing,
            ),
        )
