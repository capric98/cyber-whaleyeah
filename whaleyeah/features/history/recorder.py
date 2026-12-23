"""Saves what people write in the configured chats, and what they change of it later."""

import logging
from collections.abc import Collection
from typing import Any

import psycopg
from telegram import Update
from telegram.ext import MessageHandler, filters

from ...storage.database import describe
from ...tg.commands import CommandRule
from .messages import LeftOut, from_telegram
from .store import HistoryStore


logger = logging.getLogger(__name__)


def create_recorder(store: HistoryStore, chats: Collection[int], commands: CommandRule) -> MessageHandler:
    async def record(update: Update, context: Any) -> None:
        message = update.effective_message
        try:
            version = from_telegram(update, chats, commands, update.to_json())
            if isinstance(version, LeftOut):
                return
            try:
                await store.save([version])
            except (psycopg.OperationalError, TimeoutError):
                # PostgreSQL may be restarting, or the connection dead. Then this waits for a new one. Saving twice does no harm.
                await store.save([version])
        except Exception as error:
            # An import of an export can add the message later. PTB would log the text of the error, which may quote it.
            logger.warning(f"message {message.id} in chat {message.chat_id} could not be saved: {describe(error)}")

    return MessageHandler(filters.UpdateType.MESSAGES, record)  # not those in channels and business chats
