"""Answers inline queries of administrators with the messages that they look for, the newest first."""

import asyncio
import logging
import re
from collections.abc import Sequence
from datetime import UTC, datetime
from functools import partial
from time import perf_counter
from typing import Any
from unicodedata import normalize

from psycopg.errors import QueryCanceled
from telegram import InlineQuery, InlineQueryResultArticle, InputTextMessageContent, Update
from telegram.constants import MessageLimit
from telegram.ext import InlineQueryHandler

from ...storage.database import describe
from ...tg.access import Administrators
from .rules import first_search
from .store import MOST_COUNTED, HistoryStore, Kind, Message, Page, Position, clean


TITLE_LENGTH = 100
MARKS: dict[Kind, str] = {
    "photo": "[图片] ", "video": "[视频] ", "animation": "[动画] ", "audio": "[音乐] ", "voice": "[语音] ", "document": "[文件] ",
}

logger = logging.getLogger(__name__)


def create_search(store: HistoryStore, chats: Sequence[int], administrators: Administrators) -> InlineQueryHandler:
    searches: dict[int, asyncio.Task[Any]] = {}  # that are running, by user

    async def handle(update: Update, context: Any) -> None:
        query, this = update.inline_query, asyncio.current_task()
        user_id = query.from_user.id
        if user_id in searches:
            searches[user_id].cancel()  # The user has typed more, and will not see the answer to the query before.
        searches[user_id] = this
        try:
            await answer(query)
        except Exception as error:
            # PTB would log the text of the error, which may quote the query or a message.
            logger.warning(f"an inline query could not be answered: {describe(error)}")
        finally:
            if searches.get(user_id) is this:
                del searches[user_id]

    async def answer(query: InlineQuery) -> None:
        if not asks_for_something(query.query):
            return
        include = [administrators.include(query.from_user, [chat]) for chat in chats]
        allowed = [chat for chat, is_allowed in zip(chats, await asyncio.gather(*include), strict=True) if is_allowed]
        if not allowed:
            return

        # Telegram must not show the results from its cache to users who may not search.
        reply = partial(query.answer, is_personal=True, cache_time=0)
        after = read_offset(query.offset)
        began = perf_counter()
        try:
            page = await store.search(allowed, query.query, after)
        except Exception as error:
            logger.warning(f"could not search the history: {describe(error)}")
            too_long = isinstance(error, (TimeoutError, QueryCanceled))
            await reply([information("搜索用时过长，请换个更具体的关键词" if too_long else "暂时无法搜索，请稍后再试")])
            return
        milliseconds = 1000 * (perf_counter() - began)
        logger.info(f"searched the history in {milliseconds:.2f} ms")

        results = [article(message) for message in page.messages]
        if after is None:
            results.insert(0, information(summary(page, milliseconds)))
        await reply(results, next_offset=write_offset(page.next) if page.next else "")

    return InlineQueryHandler(handle)


def asks_for_something(query: str) -> bool:
    """Whether it is worth asking the database, which finds nothing for a single letter, for example.

    PostgreSQL divides the same words into the same parts. Should it know a character better than Python, it decides.
    """
    words = [normalize("NFKC", word).casefold() for word in clean(query).split()]
    return first_search(words) is not None


def summary(page: Page, milliseconds: float) -> str:
    if page.nearest:
        return "没有完全匹配，以下是最接近的消息"
    if not page.messages:
        return f"没有找到消息，用时 {milliseconds:.0f} 毫秒"
    number = f"超过 {MOST_COUNTED - 1}" if page.total == MOST_COUNTED else f" {page.total}"
    return f"找到{number} 条消息，用时 {milliseconds:.0f} 毫秒"


def information(title: str) -> InlineQueryResultArticle:
    """The row above the messages."""
    return InlineQueryResultArticle(id="info", title=title, input_message_content=InputTextMessageContent("/help"))


def article(message: Message) -> InlineQueryResultArticle:
    if message.message_id > 0:
        content = f"/portal {message.chat_id} {message.message_id}"
    else:  # The bot cannot reply to a message from before the group became a supergroup.
        author = f"「From {message.sender_name}」"
        content = shorten(message.text, MessageLimit.MAX_TEXT_LENGTH - len(author.encode("utf-16-le")) // 2) + author
    return InlineQueryResultArticle(
        id=f"{message.chat_id}:{message.message_id}",  # Two chats can have the same message id.
        title=MARKS.get(message.kind, "") + message.text[:TITLE_LENGTH],
        description=message.sent_at.astimezone(UTC).strftime("%Y-%m-%d").ljust(40) + message.sender_name,
        input_message_content=InputTextMessageContent(content),
    )


def shorten(text: str, length: int) -> str:
    """Cut a text to a length in UTF-16, where it is never less than the number of characters. An emoji stays whole."""
    return text.encode("utf-16-le")[:2 * length].decode("utf-16-le", "ignore")


def write_offset(position: Position) -> str:
    """Telegram sends this back, up to 64 bytes, when the user scrolls to the end of the results."""
    return f"{position.sent_at.timestamp():.0f}:{position.chat_id}:{position.message_id}"


def read_offset(offset: str) -> Position | None:
    """Return None, which means the first page, for anything that write_offset() did not write."""
    if not (numbers := re.fullmatch(r"([0-9]{1,10}):(-?[0-9]{1,18}):(-?[0-9]{1,18})", offset)):
        return None
    seconds, chat_id, message_id = map(int, numbers.groups())
    return Position(sent_at=datetime.fromtimestamp(seconds, UTC), chat_id=chat_id, message_id=message_id)
