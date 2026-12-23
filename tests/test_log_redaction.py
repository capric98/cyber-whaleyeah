"""Check that the bot token, and what users write, stay out of the logs."""

import asyncio
import io
import json
import logging
import unittest

from telegram.error import InvalidToken
from telegram.ext._utils.webhookhandler import WebhookAppClass
from tornado.testing import AsyncHTTPTestCase

from fake_bot import BotTestCase
from fake_server import configured, start_server
from fake_telegram import TOKEN, FakeTelegram
from whaleyeah.__main__ import prepare


FILE_URL = f"https://api.telegram.org/file/bot{TOKEN}/photos/file_1.jpg"


class ContentLogTests(BotTestCase):
    async def test_messages_and_queries_are_not_logged_at_any_level(self):
        await self.start_bot(log_level="debug", plugins={"saucenao": {"api_key": "test"}})
        await self.send("whales like privacy")
        await self.send("/saucenao privacy")
        await self.send("/拍 privacy")
        await self.search("privacy")
        self.assertIn("searched the history in", self.log.getvalue())
        self.assertNotIn("privacy", self.log.getvalue())

    async def test_debug_plugin_does_not_log_messages(self):
        await self.start_bot(log_level="debug", plugins={"chatterbox": {}})
        await self.send("whales like privacy")
        self.assertNotIn("privacy", self.log.getvalue())


class UnreadableUpdateTests(AsyncHTTPTestCase):
    """python-telegram-bot cannot read an update if Telegram changes the form of something."""

    update = {"update_id": 1, "message": "whales like privacy"}

    def setUp(self):
        self.telegram, self.log = FakeTelegram(), io.StringIO()
        prepare(self.enterContext(configured(self.telegram, self.log)))
        super().setUp()

    def get_app(self):
        self.bot = self.io_loop.run_sync(self.telegram.make_bot)
        return WebhookAppClass("/bot", self.bot, asyncio.Queue())

    def test_update_from_a_webhook_is_not_logged(self):
        self.fetch("/bot", method="POST", body=json.dumps(self.update), headers={"Content-Type": "application/json"})
        self.check_log()

    def test_update_from_polling_is_not_logged(self):
        self.telegram.add_update(self.update)
        with self.assertRaises(Exception):
            self.io_loop.run_sync(self.bot.get_updates)
        self.check_log()

    def check_log(self):
        self.assertRegex(self.log.getvalue(), r"\[CRITICAL\].* Received data was:? 'not logged'\nTraceback")
        self.assertNotIn("privacy", self.log.getvalue())


class ServerLogTests(unittest.TestCase):
    def test_token_is_removed_from_messages_and_tracebacks(self):
        async def run(application, **kwargs):
            logging.getLogger("some.library").warning("GET %s", FILE_URL)
            try:
                try:
                    raise RuntimeError(f"download failed: {FILE_URL}")
                except RuntimeError:
                    raise ConnectionError("reply failed")
            except ConnectionError as exc:
                # What python-telegram-bot does with an exception from a handler.
                await application.process_error(None, exc)

        log = start_server(run)
        self.assertRegex(log, r"\[WARNING\] \d{4}-\d\d-\d\d \d\d:\d\d:\d\d - some\.library - GET https://api")
        self.assertIn("RuntimeError: download failed: https://api.telegram.org/file/bot123456:***********/photos", log)
        self.assertIn("ConnectionError: reply failed", log)
        self.assertNotIn("fake-secret", log)

    def test_error_that_stops_the_bot_is_logged_without_the_token(self):
        def run(application, **kwargs):
            # What python-telegram-bot does if Telegram rejects the token.
            try:
                raise InvalidToken("Not Found")
            except InvalidToken as exc:
                raise InvalidToken(f"The token `{application.bot.token}` was rejected by the server.") from exc

        for token, shown, level in [
            (TOKEN, "123456:***********", "info"),
            (TOKEN, "123456:***********", "critical"),
            ("fake-secret", "***********", "info"),  # copied without the bot id and the colon
        ]:
            with self.subTest(token=token, level=level):
                log = io.StringIO()
                with self.assertRaises(SystemExit) as stopped:
                    start_server(run, log=log, token=token, log_level=level)
                # Python exits with this status and prints nothing else.
                self.assertEqual(stopped.exception.code, 1)
                self.assertIn("Traceback (most recent call last):", log.getvalue())
                self.assertIn(f"The token `{shown}` was rejected by the server.", log.getvalue())
                self.assertNotIn("fake-secret", log.getvalue())

    def test_other_text_is_logged_unchanged(self):
        def run(application, **kwargs):
            logging.getLogger("some.library").info("message 7 in chat 123456")

        self.assertIn(" - some.library - message 7 in chat 123456\n", start_server(run))


if __name__ == "__main__":
    unittest.main()
