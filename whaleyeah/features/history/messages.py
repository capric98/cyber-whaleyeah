"""Which messages the history keeps, and what it stores of them.

``from_telegram`` reads what Telegram sends to the bot, ``from_export`` what Telegram Desktop exports. Both return the
version to store, or the reason why the message is left out, which ``_text_to_store`` decides for both.
"""

import re
from collections.abc import Collection
from datetime import UTC, datetime
from enum import Enum
from typing import Any

from telegram import Message, Update

from ...tg.commands import CommandRule
from .store import Kind, Version, clean


NO_NAME = "Deleted Account"  # as Telegram Desktop shows it


class LeftOut(Enum):
    """Why a message is not kept, in words that follow a number of messages."""

    OTHER_CHAT = "from chats that are not configured"
    SERVICE = "service messages"
    UNSUPPORTED = "that the version of Telegram Desktop could not export"
    FORWARDED = "forwarded"
    INLINE_BOT = "sent through an inline bot"
    NOT_A_PERSON = "sent by a bot, as a channel or as the group itself"
    RICH = "with rich content, of which the text is not read"
    COMMAND = "that are commands for this bot"
    NO_TEXT = "without text or caption"
    EARLY = "from before the group became a supergroup, which need --complete"  # said by the importer


def from_telegram(update: Update, chats: Collection[int], commands: CommandRule, original: str) -> Version | LeftOut:
    """Read a new or edited message. ``original`` is the update as JSON, which is kept with it."""
    message = update.effective_message
    if message.chat_id not in chats:
        return LeftOut.OTHER_CHAT
    sender = message.from_user  # A channel and an anonymous administrator have a bot as a placeholder here.
    text = _text_to_store(
        message.text or message.caption or "",
        edited=update.edited_message is not None or message.edit_date is not None,
        forwarded=message.forward_origin is not None,
        inline=message.via_bot is not None,
        by_person=sender is not None and not sender.is_bot and message.sender_chat is None,
        rich="rich_message" in message.api_kwargs,  # PTB does not know this field yet.
        is_command=commands.find(update) is not None,
    )
    if isinstance(text, LeftOut):
        return text
    return Version(
        chat_id=message.chat_id, message_id=message.message_id,
        sender_id=sender.id, sender_name=sender.full_name or sender.last_name or NO_NAME,  # PTB has no full name without a first name
        sent_at=message.date, edited_at=message.edit_date,
        recorded=True, revision=update.update_id,
        kind=_kind_from_telegram(message), text=text, original=original,
    )


def from_export(
    message: dict[str, Any], chat_id: int, revision: int, commands: CommandRule, bots: Collection[int],
) -> Version | LeftOut:
    """Read a message of an export. If its form is not the expected one, any exception may follow.

    An export does not tell which senders are bots, so ``bots`` names them. It does not tell the name of this bot
    either, so ``commands`` has to be a rule without that name: "/help@any_bot" counts if this bot answers /help.
    """
    match message["type"]:
        case "service":
            return LeftOut.SERVICE
        case "unsupported":  # Such a message has only an id.
            return LeftOut.UNSUPPORTED
        case "message":
            pass
        case _:
            raise ValueError("unknown type of message")

    # "user43", or "channel1145141919" for a channel or the group itself
    sender = re.fullmatch(r"(user|chat|channel)(\d+)", message["from_id"])
    if sender is None:
        raise ValueError("unknown kind of sender")
    sender_id = int(sender[2])
    rich = "rich_message" in message  # It then takes the place of the text.
    content, mark = ("", "") if rich else _exported_text(message["text"])
    kind = _kind_from_export(message)
    edited = "edited_unixtime" in message
    text = _text_to_store(
        content,
        edited=edited,
        forwarded="forwarded_from" in message,  # null if the name is unknown
        inline="via_bot" in message,
        by_person=sender[1] == "user" and sender_id not in bots,
        rich=rich,
        is_command=commands.match(content, mark, only_marked=kind != "text") is not None,
    )
    if isinstance(text, LeftOut):
        return text
    return Version(
        chat_id=chat_id, message_id=_whole_number(message["id"]),
        sender_id=sender_id, sender_name=message.get("from") or NO_NAME,
        sent_at=_time(message["date_unixtime"]), edited_at=_time(message["edited_unixtime"]) if edited else None,
        recorded=False, revision=revision,
        kind=kind, text=text,
    )


def _text_to_store(
    text: str, *, edited: bool, forwarded: bool, inline: bool, by_person: bool, rich: bool, is_command: bool,
) -> str | LeftOut:
    """Return the text by which a message is found, or why the message is not kept.

    An edit is always stored, with an empty text if it leaves nothing to search. Without it, the text from before the
    edit would stay in the history, or come back with an older version.
    """
    if forwarded:
        return LeftOut.FORWARDED
    if inline:
        return LeftOut.INLINE_BOT
    if not by_person:
        return LeftOut.NOT_A_PERSON
    if rich:  # also after an edit, because there would be something to search
        return LeftOut.RICH
    if is_command:
        return "" if edited else LeftOut.COMMAND
    if not (text := clean(text)):
        return "" if edited else LeftOut.NO_TEXT
    return text


def _kind_from_telegram(message: Message) -> Kind:
    if message.text is not None:
        return "text"
    if message.photo:
        return "photo"
    if message.video:
        return "video"
    if message.animation:  # before the document, as which Telegram describes it too
        return "animation"
    if message.audio:
        return "audio"
    if message.voice:
        return "voice"
    if message.document:
        return "document"
    return "other"


# Everything else that a message of an export can consist of. Messages with nothing of all this are plain texts.
_OTHER_CONTENT = frozenset([
    "contact_information", "location_information", "place_name", "game_title", "invoice_information", "poll", "todo_list",
    "giveaway_information", "giveaway_results", "paid_stars_amount", "rich_message",
])


def _kind_from_export(message: dict[str, Any]) -> Kind:
    if "photo" in message:
        return "photo"
    match message.get("media_type"):
        case "video_file":
            return "video"
        case "animation":
            return "animation"
        case "audio_file":
            return "audio"
        case "voice_message":
            return "voice"
        case str():  # a sticker or a video message
            return "other"
    if "file" in message:
        return "document"
    return "text" if _OTHER_CONTENT.isdisjoint(message) else "other"


def _exported_text(text: str | list[str | dict[str, Any]]) -> tuple[str, str]:
    """Join an exported text, which is a list if a part of it is formatted, and return it with the command at its start."""
    match text:
        case str():
            return text, ""
        case [{"type": "bot_command", "text": mark}, *_]:
            pass
        case [*_]:
            mark = ""
        case _:
            raise TypeError("a text has to be a string or a list")
    return "".join([part if isinstance(part, str) else part["text"] for part in text]), mark


def _time(seconds: str) -> datetime:
    return datetime.fromtimestamp(int(seconds), UTC)


def _whole_number(value: object) -> int:
    if type(value) is not int:
        raise TypeError("the id of a message has to be a whole number")
    return value
