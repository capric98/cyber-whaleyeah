#!/usr/bin/env python3
# coding: utf-8
"""Import the messages of a Telegram JSON export into the search history."""

import argparse
import asyncio
import json
import logging

from collections import Counter
from collections.abc import Iterator
from datetime import UTC, datetime
from itertools import batched
from typing import Any

import ijson
import jieba

from telegram import Chat, Message, Update, User

from whaleyeah.database import init_database, init_database_indexes, mob
from whaleyeah.features.history.words import trim_tokens


BATCH_SIZE = 5000
logger = logging.getLogger(__name__)


def is_indexed(msg: dict[str, Any]) -> bool:
    """Whether live indexing would have stored this message."""
    return (
        msg["type"] == "message"  # not a service message
        and "forwarded_from" not in msg
        and "via_bot" not in msg
        and msg["from_id"].startswith("user")  # not sent as a channel or anonymous admin
        and bool(msg["text"])
    )


def plain_text(text: str | list[str | dict[str, Any]]) -> str:
    """Join exported text, which is a list of strings and entities if it has any formatting or links."""
    if isinstance(text, str):
        return text
    return "".join(part if isinstance(part, str) else part["text"] for part in text)


def history_document(msg: dict[str, Any], chat_id: int) -> dict[str, Any]:
    """Convert an exported message into the document that live indexing stores."""
    text = plain_text(msg["text"])
    date = datetime.fromtimestamp(int(msg["date_unixtime"]), UTC)
    chat = Chat(chat_id, msg["type"])
    sender = User(
        id=int(msg["from_id"].removeprefix("user")),
        first_name=msg["from"] or "Deleted Account",  # exported as null; search needs a name
        is_bot=False,
    )
    reply_id = msg.get("reply_to_message_id")
    message = Message(
        message_id=msg["id"],
        date=date,
        chat=chat,
        from_user=sender,
        reply_to_message=Message(message_id=reply_id, date=date, chat=chat) if reply_id else None,
        text=text,
    )
    return {
        "from": sender.id,
        "chat": chat_id,
        "mid": msg["id"],
        "text": text,
        "date": date,
        "json": Update(msg["id"], message).to_json(),
        "tokens": trim_tokens(jieba.lcut_for_search(text)),
    }


def read_documents(dump: str, chat_id: int, stored: set[int], skipped: Counter[str]) -> Iterator[dict[str, Any]]:
    with open(dump, "rb") as f:
        for msg in ijson.items(f, "messages.item"):
            try:
                if not is_indexed(msg):
                    skipped["not indexed"] += 1
                    continue
                if msg["id"] in stored:
                    skipped["already stored"] += 1
                    continue
                document = history_document(msg, chat_id)
            except Exception as exc:
                # Report an unreadable message, but do not let it stop the import.
                logger.warning(f"skipped message {msg.get("id")}: {exc!r}")
                skipped["unreadable"] += 1
                continue
            yield document


async def import_history(dump: str, chat_id: int, *, drop: bool) -> None:
    if drop:
        await mob.history.drop()
    # Dropping the history also drops its index, which the bot creates only at startup.
    await init_database_indexes()

    # Telegram rejects search results that contain a message twice. Exports omit the
    # sign and -100 prefix of the chat id that live indexing stores, so check every form.
    chat_ids = [chat_id, -chat_id, int(f"-100{chat_id}")]
    stored = {document["mid"] async for document in mob.history.find({"chat": {"$in": chat_ids}}, {"mid": 1})}

    imported = 0
    skipped: Counter[str] = Counter()
    for batch in batched(read_documents(dump, chat_id, stored, skipped), BATCH_SIZE):
        await mob.history.insert_many(batch)
        imported += len(batch)
        logger.info(f"imported {imported:8d} messages...")

    logger.info(
        f"done: {imported} messages imported; skipped {skipped["already stored"]} already stored, "
        f"{skipped["not indexed"]} that live indexing skips, {skipped["unreadable"]} unreadable"
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="recover.py",
        description="Recovery history from telegram dumped json.",
        epilog="_(:з」∠)_",
    )
    parser.add_argument("-c", "--config", type=str, help="configuration json file", default="config.json")
    parser.add_argument("-f", "--dump", type=str, help="telegram json dump file", default="result.json")
    args = parser.parse_args()

    with open(args.config, encoding="utf-8") as f:
        config = json.load(f)

    logging.basicConfig(
        format="[%(levelname)s] %(asctime)s - %(name)s - %(message)s",
        level=config.get("log_level", "info").upper(),
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    jieba.setLogLevel(logger.getEffectiveLevel())

    # Check the export before offering to drop the history.
    with open(args.dump, "rb") as f:
        chat_id = next(ijson.items(f, "id"), None)
    if chat_id is None:
        parser.error(f"{args.dump} is not a JSON export of a single chat")

    init_database(config["database"])
    answer = input("WARNING: Do you want to DROP ALL the history in the database! [Y/N]")
    # Motor binds to the running event loop, so the whole import shares one.
    asyncio.run(import_history(args.dump, chat_id, drop=answer.strip().upper() == "Y"))


if __name__ == "__main__":
    main()
