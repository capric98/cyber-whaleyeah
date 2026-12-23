"""Stores the messages that can be searched."""

import logging
from typing import Any

from telegram import Update
from telegram.ext import MessageHandler, filters

from ...database import mob
from ...tg.commands import CommandRule
from .words import split, trim_tokens


logger = logging.getLogger(__name__)


def create_recorder(commands: CommandRule) -> MessageHandler:
    async def record(update: Update, context: Any) -> None:
        msg = update.effective_message
        # Only what people write themselves. Posts in channels have no sender.
        if msg.from_user is None or msg.from_user.is_bot: return
        if msg.via_bot or msg.forward_origin: return
        if commands.find(update): return

        prefix = []
        text   = msg.text
        if not text:
            text = msg.caption
            if msg.audio: prefix = ["[音乐]", " "]
            if msg.document: prefix = ["[文件]", " "]
            if msg.animation: prefix = ["[动画]", " "]
            if msg.photo: prefix = ["[图片]", " "]
            if msg.video: prefix = ["[视频]", " "]
            if msg.voice: prefix = ["[语音]", " "]
        if not text: return

        seg = prefix + await split(text)

        try:
            mob_doc = {
                "from": msg.from_user.id,
                "chat": msg.chat_id,
                "mid": msg.id,
                "text": "".join(prefix) + text,
                "date": msg.date,
                "json": update.to_json(), # original json
                "tokens": trim_tokens(seg),
            }

            # Unfortunately, a bot cannot get deleted messages.
            if msg==update.edited_message:
                await mob.history.find_one_and_replace(
                    {"$and": [
                        {
                            "from": msg.from_user.id,
                            "chat": msg.chat_id,
                            "mid": msg.id,
                        }
                    ]},
                    mob_doc,
                )
            else:
                await mob.history.insert_one(mob_doc)

        except Exception as e:
            logger.warning(f"failed to write history: {e}")

    return MessageHandler(filters.ALL, record)
