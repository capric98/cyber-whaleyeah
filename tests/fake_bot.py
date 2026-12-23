"""The whole bot, with a fake Telegram, a fake MongoDB and fake websites instead of the network."""

import io
import itertools
import unittest
from unittest.mock import Mock, patch

import httpx
import httpx2
from telegram import Update
from telegram.request import HTTPXRequest

from fake_database import FakeHistory
from fake_server import running_server
from fake_telegram import ADMIN, GROUP, FakeTelegram, message
from whaleyeah import iwaku
from whaleyeah.database import init_database, mob
from whaleyeah.tg import delivery


class BotTestCase(unittest.IsolatedAsyncioTestCase):
    """Start the bot from a configuration, let it receive updates, and see what it does."""

    def setUp(self):
        self.telegram = FakeTelegram()
        self.telegram.results["getChatAdministrators"] = [{"status": "creator", "user": ADMIN, "is_anonymous": False}]
        self.history = FakeHistory()
        self.websites = {}  # by host name, functions that answer a request
        self.log = io.StringIO()
        self.errors = []
        self.update_ids = itertools.count(1)
        self.addCleanup(lambda: self.assertNotRegex(self.log.getvalue(), r"\[(ERROR|CRITICAL)\]"))

        mongo = Mock()
        mongo.get_database("whaleyeah").get_collection = {"history": self.history, "tokens": Mock()}.__getitem__
        for patcher in [
            patch.object(HTTPXRequest, "do_request", self.telegram.do_request),
            patch("whaleyeah.database.AsyncIOMotorClient", return_value=mongo),
            patch.dict(mob.__dict__),
            patch.dict(iwaku._iwaku_uid_whitelist, clear=True),
            patch.dict(delivery.chat_gates, clear=True),
            patch.object(delivery, "_CHAT_MESSAGE_GAP", 0.0),
            patch.object(delivery, "_GROUP_MESSAGE_GAP", 0.0),
        ]:
            self.enterContext(patcher)
        for library in [httpx, httpx2]:  # the AI services use httpx2
            transport = library.MockTransport(lambda request: self.websites[request.url.host](request))
            self.enterContext(
                patch.object(library.AsyncHTTPTransport, "handle_async_request", transport.handle_async_request),
            )

    async def start_bot(self, *, database=None, **settings):
        """Start the bot as bot.py does, up to the point where it would ask Telegram for updates."""
        def run(application, **kwargs):
            self.application = application

        async def remember_error(update, context):
            self.errors.append(context.error)

        database = {
            "uri": "mongodb://127.0.0.1", "db_name": "whaleyeah", "IWAKU_GROUP_ID": GROUP["id"], **(database or {}),
        }
        self.enterContext(running_server(run, init_database=init_database, log=self.log, database=database, **settings))
        self.application.add_error_handler(remember_error)
        await self.application.initialize()
        self.addAsyncCleanup(self.application.shutdown)
        await self.application.post_init(self.application)
        await self.application.start()
        self.addAsyncCleanup(self.application.stop)
        self.telegram.calls.clear()

    def queue(self, kind, content):
        """Hand the bot an update, described as Telegram does it."""
        update = Update.de_json({"update_id": next(self.update_ids), kind: content}, self.application.bot)
        self.application.update_queue.put_nowait(update)

    async def receive(self, kind, content):
        """Let the bot handle an update. An error that the bot would only log fails the test."""
        self.telegram.calls.clear()
        self.queue(kind, content)
        await self.application.update_queue.join()
        if self.errors:
            raise self.errors.pop()

    async def send(self, text=None, *, kind="message", **fields):
        """Let the bot handle a message, and return the messages that it sends."""
        await self.receive(kind, message(text, **fields))
        return self.telegram.sent("sendMessage")

    async def search(self, words, user=ADMIN):
        """Let the bot handle an inline query, and return the results that it offers, or None without an answer."""
        await self.receive("inline_query", {"id": "1", "from": user, "query": words, "offset": ""})
        answers = self.telegram.sent("answerInlineQuery")
        self.assertLessEqual(len(answers), 1)
        return answers[0]["results"] if answers else None
