"""The whole bot, with a fake Telegram, a history in memory and fake websites instead of the network."""

import asyncio
from functools import partial
import io
import itertools
import logging
import os
import signal
import unittest
from unittest.mock import patch

import httpx
import httpx2

from fake_conversations import FakeConversations
from fake_history import FakeStore
from fake_server import built_applications, configured, without_postgres
from fake_state import FakeState, FakeTable
from fake_telegram import ADMIN, TOKEN, FakeTelegram, message
from whaleyeah import app
from whaleyeah.__main__ import prepare
from whaleyeah.features import bilivestalker, history
from whaleyeah.features.ai import chat
from whaleyeah.tg import delivery


class BotTestCase(unittest.IsolatedAsyncioTestCase):
    """Start the bot from a configuration, let it receive updates, and see what it does."""

    def setUp(self):
        self.telegram = FakeTelegram()
        self.telegram.results["getChatAdministrators"] = [{"status": "creator", "user": ADMIN, "is_anonymous": False}]
        self.websites = {"api.telegram.org": self.serve_file}  # by host name, functions that answer a request
        self.log = io.StringIO()
        self.errors = []
        self.running = None  # the task of the bot
        self.update_ids = itertools.count(1)
        self.addCleanup(lambda: self.assertNotRegex(self.log.getvalue(), r"\[(ERROR|CRITICAL)\]"))
        self.addCleanup(lambda: self.assertEqual(self.errors, []))  # also those after the last update

        self.enterContext(patch.dict(os.environ))
        os.environ.pop("TELEGRAM_API_URL", None)  # The tests must not depend on the server that the developer uses.
        self.set_up_database()
        for patcher in [
            patch.object(delivery, "_CHAT_MESSAGE_GAP", 0.0),
            patch.object(delivery, "_GROUP_MESSAGE_GAP", 0.0),
        ]:
            self.enterContext(patcher)
        # Unlike the bot, unittest runs the event loop in debug mode, in which asyncio warns of slow steps. It quotes their
        # results, and these are not in the log of the bot. Errors stay: they tell of exceptions that nobody has seen.
        of_asyncio = logging.getLogger("asyncio")
        self.addCleanup(of_asyncio.setLevel, of_asyncio.level)
        of_asyncio.setLevel(logging.ERROR)
        for library in [httpx, httpx2]:  # the AI services use httpx2
            transport = library.MockTransport(lambda request: self.websites[request.url.host](request))
            self.enterContext(
                patch.object(library.AsyncHTTPTransport, "handle_async_request", transport.handle_async_request),
            )

    def serve_file(self, request):
        path = request.url.path.removeprefix(f"/file/bot{TOKEN}/")
        return httpx.Response(200, content=self.telegram.files[path]) if path in self.telegram.files else httpx.Response(404)

    # The tests in integration/ replace the methods from here to state().

    def set_up_database(self):
        self.history = FakeStore()
        self.states = FakeTable()
        self.enterContext(without_postgres())
        self.enterContext(patch.object(history, "HistoryStore", lambda database: self.history))
        self.enterContext(patch.object(chat, "ConversationStore", partial(FakeConversations, {})))
        self.enterContext(
            patch.object(bilivestalker, "State", lambda database, feature: FakeState(self.states, feature)),
        )

    def database_is_away(self):
        return self.states.refusing("read", "write")

    def state_cannot_be_saved(self):
        return self.states.refusing("write")

    async def save(self, *versions):
        """Add messages to the history without the bot."""
        await self.history.save(versions)

    def stored(self):
        """Return the versions of messages in the history by chat and message id."""
        return [version for _, version in sorted(self.history.versions.items())]

    async def state(self, feature):
        """Return what a feature would find after a restart."""
        return await FakeState(self.states, feature).load()

    async def start_bot(self, **settings):
        """Start the bot, and wait until it asks Telegram for updates. It stops after the test."""
        async def remember_error(update, context):
            self.errors.append(context.error)

        if self.running and not self.running.done():
            await self.stop_bot()  # A subtest has failed. Its bot would outlive the patches, and ask the real Telegram.
        path = self.enterContext(configured(self.telegram, self.log, **settings))
        polled = asyncio.Event()
        self.telegram.on_poll = polled.set
        with built_applications() as applications:
            self.other_tasks = asyncio.all_tasks()
            self.running = asyncio.create_task(app.run(*prepare(path)))
            self.running.add_done_callback(lambda _: polled.set())
            self.addAsyncCleanup(self.stop_bot)
            await polled.wait()
        if self.running.done():
            self.running.result()
        [self.application] = applications
        self.application.add_error_handler(remember_error)
        self.telegram.calls.clear()

    async def stop_bot(self):
        """Stop the bot as Docker does. It has to finish all that it began."""
        if not self.running.done():
            signal.raise_signal(signal.SIGTERM)
        async with asyncio.timeout(10):
            await self.running
        self.assertEqual(asyncio.all_tasks() - self.other_tasks - {asyncio.current_task()}, set())

    def queue(self, kind, content):
        """Hand the bot an update, described as Telegram does it."""
        self.telegram.add_update({"update_id": next(self.update_ids), kind: content})

    async def handled(self):
        """Wait until the bot has handled all updates."""
        async with asyncio.timeout(60):  # The first one may load modules from a slow disk.
            while self.telegram.updates:
                await asyncio.sleep(0)
            await self.application.update_queue.join()

    async def receive(self, kind, content):
        """Let the bot handle an update. An error that the bot would only log fails the test."""
        self.telegram.calls.clear()
        self.queue(kind, content)
        await self.handled()
        if self.errors:
            raise self.errors.pop()

    async def send(self, text=None, *, kind="message", **fields):
        """Let the bot handle a message, and return the messages that it sends."""
        await self.receive(kind, message(text, **fields))
        return self.telegram.sent("sendMessage")

    async def search(self, words, user=ADMIN, *, offset=""):
        """Let the bot handle an inline query, and return the results that it offers, or None without an answer."""
        await self.receive("inline_query", {"id": "1", "from": user, "query": words, "offset": offset})
        answers = self.telegram.sent("answerInlineQuery")
        self.assertLessEqual(len(answers), 1)
        return answers[0]["results"] if answers else None
