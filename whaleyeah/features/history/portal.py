"""Turns a picked search result, "/portal <chat id> <message id>", into a reply to that message."""

import asyncio
import re
from collections.abc import Collection
from typing import Any

from telegram import ReplyParameters, Update
from telegram.constants import ParseMode
from telegram.ext import MessageHandler, filters

from ...feature import Services


_PATTERN = re.compile(r"/portal (-?[0-9]+) ([0-9]+)")


def exported_group_id(group_id: int) -> int:
    """Return the id that Telegram Desktop exports for a group. Search results of earlier versions may contain it."""
    supergroup_offset = 10**12
    return -group_id - supergroup_offset if group_id < -supergroup_offset else -group_id


def create_portal(services: Services, chats: Collection[int]) -> MessageHandler:
    async def quote(update: Update, context: Any) -> None:
        msg = update.message
        # Quote only what this bot's own search offers, and only for those who may search.
        if msg.via_bot.id != services.bot.id: return
        target = _PATTERN.fullmatch(msg.text.strip())
        if not target: return
        chat_id, message_id = map(int, target.groups())
        chat_id = {exported_group_id(chat): chat for chat in chats}.get(chat_id, chat_id)
        if chat_id not in chats: return
        # An anonymous administrator writes as the group itself, with a placeholder bot as from_user.
        is_group = msg.sender_chat is not None and msg.sender_chat.id == chat_id
        if not is_group and not await services.administrators.include(msg.from_user, [chat_id]): return

        name = msg.from_user.mention_html(msg.from_user.full_name or str(msg.from_user.id))
        await asyncio.gather(
            services.delivery.delete(msg),
            services.delivery.notify(
                [msg.chat_id], f"^ (by {name})", parse_mode=ParseMode.HTML,
                reply_parameters=ReplyParameters(chat_id=chat_id, message_id=message_id),
            ),
        )

    return MessageHandler(filters.UpdateType.MESSAGE & filters.VIA_BOT & filters.COMMAND, quote)
