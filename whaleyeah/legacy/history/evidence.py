"""What the old documents and an export say, for the check of what the other tools have made of them.

A check with the same code would repeat the same mistakes. So nothing here comes from the modules that copy and import, or
from the libraries that they use. If the two ways differ, one of them is wrong.
"""

import codecs
import json
import math
import re
from collections.abc import Collection, Iterator
from dataclasses import dataclass
from typing import Any, BinaryIO

from ...tg.commands import NON_ASCII
from ...tool import Problem


MEDIA = ("photo", "video", "animation", "audio", "voice", "document")
EXPORTED_MEDIA = {"video_file": "video", "animation": "animation", "audio_file": "audio", "voice_message": "voice"}
NO_PLAIN_TEXT = (
    "contact_information", "location_information", "place_name", "game_title", "invoice_information", "poll", "todo_list",
    "giveaway_information", "giveaway_results", "paid_stars_amount",
)
NOBODY = "Deleted Account"  # what Telegram Desktop shows if an account has no name
OLD_IMPORT = "imported by the old script"
OTHER_CHAT = "in chats that are not configured"

LONGEST_MESSAGE = 1 << 25  # characters, far more than Telegram allows
BETWEEN = re.compile(r"[\s,]*")
DAMAGED = "The export is damaged or not complete. Export the chat again."


@dataclass(frozen=True, slots=True, kw_only=True)
class Seen:
    """A version of a message that belongs into the history."""

    chat: int
    id: int
    edited: float  # seconds since 1970, or -inf if the message was never edited
    recorded: bool
    revision: int
    sent: float
    sender: int
    name: str
    kind: str
    text: str
    original: str | None = None


def read_document(document: dict[str, Any], chats: Collection[int], commands: Collection[str | NON_ASCII]) -> Seen | str:
    """Read a document. Return why it does not belong into the history if that is so."""
    update = json.loads(document["json"])
    message = sent_message(update)
    if message["chat"]["type"] == "message":  # Only the old script wrote this.
        return OLD_IMPORT
    said = document["chat"], document["mid"], document["from"]
    if said != (message["chat"]["id"], message["message_id"], message["from"]["id"]):
        raise ValueError
    return read_update(update, document["json"], chats, commands)


def read_update(
    update: dict[str, Any], original: str, chats: Collection[int], commands: Collection[str | NON_ASCII],
) -> Seen | str:
    """Read what Telegram sent, whose JSON is ``original``. Return why it does not belong into the history if that is so."""
    message = sent_message(update)
    chat, sender = message["chat"], message.get("from")
    if chat["id"] not in chats:
        return OTHER_CHAT
    if any(key.startswith("forward_") for key in message):
        return "forwarded"
    if "via_bot" in message:
        return "sent through an inline bot"
    if sender is None or sender["is_bot"] or "sender_chat" in message:
        return "not sent by a person"
    if "rich_message" in message:
        return "with rich content"

    is_text = "text" in message
    text = message["text"] if is_text else message.get("caption", "")
    edited = "edited_message" in update or "edit_date" in message
    marks = message.get("entities" if is_text else "caption_entities", [])
    mark = next((mark["length"] for mark in marks if mark["type"] == "bot_command" and mark["offset"] == 0), 0)
    if _is_command(text, text[:mark], is_text, commands):
        text = ""
    text = _storable(text)
    if not text and not edited:
        return "a command, or without text"
    return Seen(
        chat=chat["id"], id=_number(message["message_id"]),
        edited=float(message.get("edit_date", -math.inf)), recorded=True, revision=update.get("update_id", 0),
        sent=float(message["date"]), sender=sender["id"],
        name=_storable(" ".join(filter(None, [sender["first_name"], sender.get("last_name")])) or NOBODY),
        kind="text" if is_text else next((name for name in MEDIA if message.get(name)), "other"),
        text=text, original=original,
    )


def sent_message(update: dict[str, Any]) -> dict[str, Any]:
    """The first documents contain the message itself, and later ones the update with the message in it."""
    if "update_id" not in update:
        return update
    [message] = [value for key, value in update.items() if key != "update_id"]
    return message


def bots_in(update: dict[str, Any]) -> list[int]:
    """Return the bots through which the message and the one that it replies to were sent, or that sent them themselves.

    An export does not tell who is a bot.
    """
    message = sent_message(update)
    users = [part.get(role) or {} for part in (message, message.get("reply_to_message") or {}) for role in ("from", "via_bot")]
    return [user["id"] for user in users if user.get("is_bot")]


def read_exported(
    message: dict[str, Any], chat: int, commands: Collection[str | NON_ASCII], bots: Collection[int],
) -> Seen | str:
    """Read a message of an export. Return why it does not belong into the history if that is so."""
    if message["type"] != "message":
        if message["type"] in ("service", "unsupported"):
            return "no message, or one that Telegram Desktop does not know"
        raise ValueError
    if "forwarded_from" in message:
        return "forwarded"
    if "via_bot" in message:
        return "sent through an inline bot"
    sender = re.fullmatch(r"(user|channel|chat)(\d+)", message["from_id"])
    if not sender:
        raise ValueError
    if sender[1] != "user" or int(sender[2]) in bots:
        return "not sent by a person"
    if "rich_message" in message:
        return "with rich content"

    parts = message["text"]
    if isinstance(parts, str):
        parts = [parts]
    text = "".join(part if isinstance(part, str) else part["text"] for part in parts)
    first = parts[0] if parts else ""
    mark = first["text"] if isinstance(first, dict) and first["type"] == "bot_command" else ""
    if "photo" in message:
        kind = "photo"
    elif "media_type" in message:
        kind = EXPORTED_MEDIA.get(message["media_type"], "other")
    elif "file" in message:
        kind = "document"
    else:
        kind = "other" if any(key in message for key in NO_PLAIN_TEXT) else "text"
    if _is_command(text, mark, kind == "text", commands):
        text = ""
    text = _storable(text)
    if not text and "edited_unixtime" not in message:
        return "a command, or without text"
    return Seen(
        chat=chat, id=_number(message["id"]), edited=float(message.get("edited_unixtime", -math.inf)), recorded=False, revision=0,
        sent=float(message["date_unixtime"]), sender=int(sender[2]), name=_storable(message.get("from") or NOBODY),
        kind=kind, text=text,
    )


def _is_command(text: str, mark: str, is_text: bool, commands: Collection[str | NON_ASCII]) -> bool:
    """Whether the bot answers this. ``mark`` is what Telegram marks as a command at the very start."""
    if mark:
        return mark.split("@")[0].strip("/").lower() in commands
    words = text.split(" ")
    word = next(filter(None, (word.strip() for word in words)), "")
    return is_text and word.startswith("/") and not word.isascii() and NON_ASCII in commands


def _number(value: Any) -> int:
    if type(value) is not int:
        raise ValueError
    return value


def _storable(text: str) -> str:
    """PostgreSQL does not accept surrogates and NUL."""
    return text.encode(errors="ignore").decode().replace("\0", "")


class Export:
    """Reads an export message by message, because all at once would need too much memory."""

    def __init__(self, file: BinaryIO, size: int = 1 << 20) -> None:
        self._file, self._size = file, size
        self._decoder = codecs.getincrementaldecoder("utf-8")()
        self._buffer = ""
        while not (start := re.search(r'"messages"\s*:\s*\[', self._buffer)) and self._read():
            pass
        if not start:
            raise Problem("The export has no messages.")
        self._header = json.loads(self._buffer[:start.end()] + "]}")
        self._buffer = self._buffer[start.end():]

    @property
    def chat(self) -> int:
        if not self._header["type"].endswith("_supergroup"):
            raise Problem("This is not the export of a supergroup.")
        return int(f"-{10**12 + self._header["id"]}")

    def messages(self) -> Iterator[Any]:
        """Return the messages, and raise Problem if the file does not end as it should."""
        decoder, place = json.JSONDecoder(), 0
        while True:
            place = BETWEEN.match(self._buffer, place).end()
            try:
                message, end = decoder.raw_decode(self._buffer, place)
                if end == len(self._buffer):  # a number may go on
                    raise ValueError
            except ValueError:
                self._buffer, place = self._buffer[place:], 0
                if len(self._buffer) < LONGEST_MESSAGE and self._read():
                    continue
                if re.fullmatch(r"\]\s*\}\s*", self._buffer):
                    return
                raise Problem(DAMAGED) from None
            yield message
            place = end

    def _read(self) -> bool:
        """Read on. Return whether there was something."""
        content = self._file.read(self._size)
        try:
            self._buffer += self._decoder.decode(content, final=not content)
        except UnicodeDecodeError:
            raise Problem(DAMAGED) from None
        return bool(content)
