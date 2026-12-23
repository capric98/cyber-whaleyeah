"""Answers every message with what Telegram says about it. While this is enabled, no feature behind it gets a message."""

import logging
from html import escape
from typing import Any

from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import MessageHandler, filters

from ...config import FeatureSettings
from ...feature import Feature, Services


logger = logging.getLogger(__name__)


class Settings(FeatureSettings):
    pass


async def create(settings: Settings, services: Services) -> Feature:
    logger.warning("This plugin is for debug only!!!")

    async def describe(update: Update, context: Any) -> None:
        message = update.effective_message
        sender = message.from_user  # Posts in channels have none.
        await services.delivery.reply_text(message, "\n".join([
            f"<code>chat_type</code> = <code>{message.chat.type}</code>",
            f"<code>chat_id</code> = <code>{message.chat_id}</code>",
            f"<code>msg_id</code> = <code>{message.id}</code>",
            f"<code>from_user</code> = <code>{sender.id if sender else None}</code>",
            f"<code>is_forward</code> = {message.forward_origin is not None}",
            f"<code>is_edited</code> = {message is update.edited_message}",
            f"<code>content</code> = {escape(str(message.text))}",
        ]), parse_mode=ParseMode.HTML)
        await services.delivery.notify([message.chat_id], "<code>Hello World!</code>", parse_mode=ParseMode.HTML)

    return Feature(handlers=(MessageHandler(filters.ALL, describe),))
