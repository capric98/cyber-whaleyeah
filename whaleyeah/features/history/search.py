"""Answers inline queries of administrators with the messages that contain all words of the query, the newest first."""

import html
import json
import logging
import math
import time
from typing import Any

from telegram import InlineQueryResultArticle, InputTextMessageContent, Update
from telegram.ext import InlineQueryHandler

from ...database import mob
from ...tg.access import Administrators
from .words import split, trim_tokens


SEARCH_PAGE_SIZE = 10


logger = logging.getLogger(__name__)


def exported_group_id(group_id: int) -> int:
    """Return the id Telegram Desktop exports for a group, under which recover.py stores its messages."""
    supergroup_offset = 10**12
    return -group_id - supergroup_offset if group_id < -supergroup_offset else -group_id


def create_search(administrators: Administrators) -> InlineQueryHandler:
    async def search(update: Update, context: Any) -> None:
        # {"$and": [{"chat": msg.chat_id, "from": msg.from_user.id}, {"tokens": a}, {"tokens": b}, ...]}
        query_start_time = time.time()

        query = update.inline_query.query
        if not query: return

        query = query.split(" ")
        try:
            page  = int(query[-1])
            query = " ".join(query[:-1])
        except ValueError:
            page = 1
            query = " ".join(query)

        query_tokens = trim_tokens(await split(query.strip()))
        if not query_tokens: return
        if not await administrators.include(update.inline_query.from_user, [mob.GROUP_ID]): return

        # Only administrators of the configured group get here, so search only that group.
        # Its exported id can also be the id of a user, and thus of a private chat. Only
        # recover.py stores the chat type "message", which Telegram never uses. Message text
        # cannot imitate it, because its quotes are escaped in the JSON.
        filter = {
            "$or": [
                {"chat": mob.GROUP_ID},
                {"chat": exported_group_id(mob.GROUP_ID), "json": {"$regex": '"type": "message"'}},
            ],
            "tokens": {"$all": query_tokens},
        }

        cursor = mob.history.find(filter)
        cursor = cursor.sort("date", -1)

        count = await mob.history.count_documents(filter)

        query_elapsed = time.time() - query_start_time
        logger.info(f"searched the history in {1000*query_elapsed:.2f} ms")

        results = [
            InlineQueryResultArticle(
                id='info',
                title='Page {} of {} (Find {} records in {:.0f}ms).'.format(page, math.ceil(count / SEARCH_PAGE_SIZE), count, query_elapsed*1000),
                input_message_content=InputTextMessageContent('/help')
            )
        ]

        if page!=1: cursor = cursor.skip(SEARCH_PAGE_SIZE*(page-1))
        for _ in range(SEARCH_PAGE_SIZE*(page-1), min(SEARCH_PAGE_SIZE*page+1, count)):
            doc = await cursor.next()

            doc_update = update.de_json(json.loads(doc["json"]), update.get_bot())
            message    = doc_update.effective_message
            eff_text   = message.text if message.text else message.caption
            name       = message.from_user.full_name or str(message.from_user.id)
            results.append(
                InlineQueryResultArticle(
                    id=message['id'],
                    title='{}'.format(eff_text[:100]),
                    description=message['date'].strftime("%Y-%m-%d").ljust(40) + name,
                    input_message_content=InputTextMessageContent('/portal {} {}'.format(message.chat_id, message.id)) if message.id>0 else InputTextMessageContent(
                        '{}<a>「From {}」</a>'.format(html.escape(eff_text), html.escape(name)),parse_mode='html'
                    ),
                )
            )

        # Telegram must not serve these results from its cache to users who may not search.
        await update.inline_query.answer(results, is_personal=True, cache_time=0)

    return InlineQueryHandler(search)
