"""Copies the recorded messages from MongoDB to PostgreSQL."""

import asyncio
import json
from collections.abc import Collection
from enum import Enum
from typing import Any

from telegram import Update

from ...features.history.importer import Tally
from ...features.history.messages import LeftOut, from_telegram
from ...features.history.store import HistoryStore, Version
from ...storage.database import Database
from ...storage.status import begin_copy, only_tool
from ...tg.commands import CommandRule
from ...tool import Progress, say
from .mongodb import OldHistory


class Old(Enum):
    IMPORT = "imported by the old script, a new export replaces them"


async def copy(source: OldHistory, database: Database, *, chats: Collection[int], commands: CommandRule) -> bool:
    """Copy what the bot has recorded in these chats. A document that cannot be read does not stop the copy.

    The documents come by descending id, because of two versions with the same rank the store keeps the first. That is
    then the one that was probably stored later.
    """
    store, tally = HistoryStore(database), Tally()
    progress = Progress("documents", await source.count())
    async with only_tool(database):
        if await begin_copy(database):
            say("The tables are empty now, and the new bot does not start until the history has been verified.")
        else:
            say("The new bot has already used the tables, so messages are only added.")
        async for documents in source.batches(newest_first=True):
            versions = await asyncio.to_thread(
                tally.convert, documents, lambda document: read_document(document, chats, commands), name_of,
            )
            await tally.save(store.save, versions)
            progress.at(tally.total)
        say(f"MongoDB contains {tally.total:,} documents:")
        say(tally.report())
        await store.vacuum()
    return True


def read_document(document: dict[str, Any], chats: Collection[int], commands: CommandRule) -> Version | LeftOut | Old:
    """Read what Telegram sent, which stands in the field json. The other fields say less, and not always the truth."""
    original = document["json"]
    content = json.loads(original)
    if "update_id" not in content:  # The first version stored only the message.
        content = {"update_id": 0, "message": content}
    if content.get("message", {}).get("chat", {}).get("type") == "message":  # Telegram has no such type.
        return Old.IMPORT  # PTB cannot read all of them.
    # Nothing here needs the message that this one answers. PTB cannot read it if it is a poll from before Bot API 9.6.
    sent = content.get("message") or content.get("edited_message") or {}
    for answered in ("reply_to_message", "external_reply"):
        sent.pop(answered, None)
    update = Update.de_json(content, None)
    message = update.effective_message
    if (document["chat"], document["mid"], document["from"]) != (message.chat_id, message.message_id, message.from_user.id):
        raise ValueError("the document contradicts itself")
    return from_telegram(update, chats, commands, original)


def name_of(document: dict[str, Any]) -> str:
    return f"document {document["_id"]}"
