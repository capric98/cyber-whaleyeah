"""A real Bot that talks to a fake Bot API server instead of the network."""

import json
from typing import Any
from urllib.parse import unquote

from telegram import Bot
from telegram.request import BaseRequest


TOKEN = "123456:fake-secret"
BOT_ID = 123456


class FakeTelegram(BaseRequest):
    def __init__(self):
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.files: dict[str, bytes] = {}  # by file path, which is also the file id
        self.results: dict[str, Any] = {
            "getMe": {"id": BOT_ID, "is_bot": True, "first_name": "Whale", "username": "whale_bot"},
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
        file_prefix = f"https://api.telegram.org/file/bot{TOKEN}/"
        if url.startswith(file_prefix):
            return 200, self.files[url.removeprefix(file_prefix)]

        name = url.rsplit("/", 1)[1]
        parameters = request_data.parameters if request_data else {}
        self.calls.append((name, parameters))
        if name == "getFile":
            path = parameters["file_id"]
            result = {"file_id": path, "file_unique_id": path, "file_path": path}
        else:
            result = self.results.get(name, True)
        return 200, json.dumps({"ok": True, "result": result}).encode()
