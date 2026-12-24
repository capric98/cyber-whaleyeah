"""A real Bot that talks to a fake Bot API server instead of the network."""

import asyncio
from collections.abc import Callable
import contextlib
from datetime import timedelta
from html import unescape
import inspect
import itertools
import json
from pathlib import Path
import re
from typing import Any
from urllib.parse import unquote
import warnings

from telegram import Bot
from telegram.constants import MessageLimit
from telegram.error import RetryAfter
from telegram.request import BaseRequest
from telegram.warnings import PTBDeprecationWarning


TOKEN = "123456:fake-secret"
BOT_ID = 123456

# Users and chats as Telegram describes them in updates.
BOT = {"id": BOT_ID, "is_bot": True, "first_name": "Whale", "username": "whale_bot"}
ADMIN = {"id": 42, "is_bot": False, "first_name": "Admin"}
MEMBER = {"id": 43, "is_bot": False, "first_name": "Member"}
GROUP = {"id": -1001145141919, "type": "supergroup", "title": "Group"}
PRIVATE_CHAT = {"id": 42, "type": "private", "first_name": "Admin"}

_COMMAND = re.compile(r"(?<![\w/<>])/[A-Za-z0-9_]{1,64}(?:@[A-Za-z0-9_]{3,32})?(?![\w/<>])")
_message_ids = itertools.count(1000)


def message(text: str | None = None, *, chat=GROUP, sender=ADMIN, **fields: Any) -> dict[str, Any]:
    """Return a message as Telegram describes it in an update, with its commands marked."""
    message_id = fields.setdefault("message_id", next(_message_ids))
    fields |= {"date": 1577836800 + 60 * message_id, "chat": chat}
    if sender is not None:
        fields["from"] = sender
    if text is not None:
        fields["text"] = text
    for content, entities in [("text", "entities"), ("caption", "caption_entities")]:
        if commands := list(_COMMAND.finditer(fields.get(content, ""))):
            fields[entities] = [
                {"type": "bot_command", "offset": command.start(), "length": len(command[0])} for command in commands
            ]
    return fields


def flood(seconds):
    """Return the error with which Telegram asks the bot to wait."""
    with warnings.catch_warnings():
        # PTB 22.x warns from inside RetryAfter.__init__ itself.
        warnings.simplefilter("ignore", PTBDeprecationWarning)
        return RetryAfter(seconds if isinstance(seconds, int) else timedelta(seconds=seconds))


def shown(sent: dict[str, Any]) -> str:
    """Return the text of a sent message as users see it, with links as [text](address).

    Like Telegram, refuse special characters that are not escaped.
    """
    text = sent["text"]
    match sent.get("parse_mode"):
        case "HTML":
            allowed = r'(?:[^<>&]|&\w+;|<a href="[^"]*">[^<>]*</a>|<(b|i|code)>[^<>]*</\1>)*'
            links = re.sub(r'<a href="([^"]*)">([^<>]*)</a>', r"[\2](\1)", text)
            visible = unescape(re.sub(r"</?(?:b|i|code)>", "", links))
        case None:
            return text
    if not re.fullmatch(allowed, text, re.S):
        raise ValueError(f"Telegram cannot parse {text!r}")
    return visible


class FakeTelegram(BaseRequest):
    def __init__(self):
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.servers: set[str] = set()  # the addresses of the Bot API servers that the bot has asked
        self.timeouts: dict[str, dict[str, Any]] = {}  # of the last call of each method
        self.files: dict[str, bytes] = {}  # by file path, which is also the file id
        self.folder: Path | None = None  # that the user's own Bot API server shares with the bot, for files by the same path
        # What Telegram complains about, by method or by method and chat id. A function gets the parameters, may take its
        # time, and may return None. "Too Many Requests: retry after 5" asks the bot to wait.
        self.errors: dict[str | tuple[str, int], str | Callable[[dict[str, Any]], Any]] = {}
        # What Telegram answers only after an event, by method and chat id.
        self.delays: dict[tuple[str, int], asyncio.Event] = {}
        self.updates: list[dict[str, Any]] = []  # those that the bot has not confirmed yet
        self.new_update = asyncio.Event()
        self.on_poll = lambda: None  # called when the bot asks for updates
        self.results: dict[str, Any] = {  # by method, also as a function of the parameters
            "getMe": BOT,
            "sendMessage": {"message_id": 1000, "date": 1577836800, "chat": {"id": 1, "type": "private"}},
        }

    async def make_bot(self) -> Bot:
        bot = Bot(TOKEN, request=self, get_updates_request=self)
        await bot.initialize()
        self.calls.clear()
        return bot

    def sent(self, method: str) -> list[dict[str, Any]]:
        return [parameters for name, parameters in self.calls if name == method]

    @property
    def read_timeout(self):
        return None

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    async def do_request(self, url, method, request_data=None, **timeouts):
        url = unquote(url)
        address, name = url.rsplit("/", 1)
        self.servers.add(address.rpartition("/bot")[0])
        self.timeouts[name] = timeouts
        # A file that the bot sends is a tuple of its name, its content and its type.
        parameters = {**request_data.parameters, **request_data.multipart_data} if request_data else {}
        if name != "getUpdates":  # The bot repeats this all the time.
            self.calls.append((name, parameters))
        if delay := self.delays.get((name, parameters.get("chat_id"))):
            await delay.wait()
        error = self.errors.get(name) or self.errors.get((name, parameters.get("chat_id")))
        if callable(error):
            error = error(parameters)
            if inspect.isawaitable(error):
                error = await error
        if name == "sendMessage" and len(parameters["text"]) > MessageLimit.MAX_TEXT_LENGTH:
            error = "Bad Request: message is too long"
        if error:
            code = {"Unauthorized": 401, "Forbidden": 403, "Too Many Requests": 429}.get(error.split(":")[0], 400)
            details = {"parameters": {"retry_after": float(error.split()[-1])}} if code == 429 else {}
            return code, json.dumps({"ok": False, "error_code": code, "description": error, **details}).encode()
        if name == "getUpdates":
            result = await self.get_updates(**parameters)
        elif name == "getFile":
            path = parameters["file_id"]
            result = {"file_id": path, "file_unique_id": path, "file_path": str(self.folder / path) if self.folder else path}
        else:
            result = self.results.get(name, True)
            if callable(result):
                result = result(parameters)
        return 200, json.dumps({"ok": True, "result": result}).encode()

    async def get_updates(self, offset=0, timeout=0, **parameters):
        """Forget the updates before the offset, and wait for new ones as long as the bot asks for."""
        self.updates = [update for update in self.updates if update["update_id"] >= offset]
        self.on_poll()
        if not self.updates and timeout:
            self.new_update = asyncio.Event()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.new_update.wait(), timeout)
        return self.updates

    def add_update(self, update):
        self.updates.append(update)
        self.new_update.set()
