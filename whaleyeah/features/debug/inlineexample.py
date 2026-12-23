"""Offers an inline query in capitals, bold and italic. While this is enabled, the history cannot be searched."""

import logging
from html import escape
from typing import Any
from uuid import uuid4

from telegram import InlineQueryResultArticle, InputTextMessageContent, Update
from telegram.constants import ParseMode
from telegram.ext import InlineQueryHandler

from ...config import FeatureSettings
from ...feature import Feature, Services


logger = logging.getLogger(__name__)


class Settings(FeatureSettings):
    pass


async def create(settings: Settings, services: Services) -> Feature:
    logger.warning("This plugin is for debug only!!!")
    return Feature(handlers=(InlineQueryHandler(offer_formats),))


async def offer_formats(update: Update, context: Any) -> None:
    query = update.inline_query.query
    if not query:
        return
    await update.inline_query.answer([
        InlineQueryResultArticle(id=str(uuid4()), title=title, input_message_content=content)
        for title, content in {
            "Caps": InputTextMessageContent(query.upper()),
            "Bold": InputTextMessageContent(f"<b>{escape(query)}</b>", parse_mode=ParseMode.HTML),
            "Italic": InputTextMessageContent(f"<i>{escape(query)}</i>", parse_mode=ParseMode.HTML),
        }.items()
    ])
