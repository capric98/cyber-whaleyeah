"""Turns a picked search result, "/portal <chat id> <message id>", into a reply to that message."""

import asyncio
import re
from typing import Any

from telegram import ReplyParameters, Update
from telegram.constants import ParseMode
from telegram.ext import MessageHandler, filters

from ...database import mob
from ...feature import Services
from .search import exported_group_id


_PATTERN = re.compile(r"/portal (-?[0-9]+) ([0-9]+)")


def create_portal(services: Services) -> MessageHandler:
    async def quote(update: Update, context: Any) -> None:
        msg = update.message
        # Quote only what this bot's own search offers, and only for those who may search.
        if msg.via_bot.id != services.bot.id: return
        target = _PATTERN.fullmatch(msg.text.strip())
        if not target: return
        chat_id, message_id = map(int, target.groups())
        if chat_id not in (mob.GROUP_ID, exported_group_id(mob.GROUP_ID)): return
        # An anonymous administrator writes as the group itself, with a placeholder bot as from_user.
        is_group = msg.sender_chat is not None and msg.sender_chat.id == mob.GROUP_ID
        if not is_group and not await services.administrators.include(msg.from_user, [mob.GROUP_ID]): return

        name = msg.from_user.mention_html(msg.from_user.full_name or str(msg.from_user.id))
        await asyncio.gather(
            services.delivery.delete(msg),
            services.delivery.notify(
                [msg.chat_id], f"^ (by {name})", parse_mode=ParseMode.HTML,
                reply_parameters=ReplyParameters(chat_id=mob.GROUP_ID, message_id=message_id),
            ),
        )

    return MessageHandler(filters.UpdateType.MESSAGE & filters.VIA_BOT & filters.COMMAND, quote)
