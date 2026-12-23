"""Check that the bot token, and what users write, stay out of the logs."""

import asyncio
import io
import logging
import unittest
from unittest.mock import AsyncMock

from telegram.error import InvalidToken

from fake_ai_plugins import FILE_URL, AIPluginTestCase
from fake_bot import BotTestCase
from fake_server import start_server
from fake_telegram import TOKEN


class PluginLogTests(AIPluginTestCase):
    async def test_failed_download_is_reported_without_the_token(self):
        for command in ["openai", "gemini"]:
            with self.subTest(command=command), self.assertLogs("whaleyeah.plugins", "WARNING") as logs:
                [reply] = await self.ask(command, photo=True)
                for text in [reply, "\n".join(logs.output)]:
                    self.assertIn("404", text)
                    self.assertIn("photos/file_1.jpg", text)
                    self.assertNotIn("fake-secret", text)

    async def test_failed_answer_is_reported_without_the_token(self):
        with self.assertLogs("whaleyeah.plugins", "WARNING") as logs:
            await self.ask("openai", RuntimeError(f"no answer {FILE_URL}"))
        self.assertIn("no answer", logs.output[0])
        self.assertNotIn("fake-secret", logs.output[0])
        self.assertNotIn("fake-secret", self.reply_rich.await_args.kwargs["markdown"])

    async def test_failed_reply_is_reported_without_the_token(self):
        self.reply_rich.side_effect = RuntimeError("bad markdown")
        for command in ["openai", "gemini"]:
            with self.subTest(command=command), self.assertLogs("whaleyeah.plugins", "WARNING") as logs:
                reply_text = AsyncMock(side_effect=[RuntimeError(f"no reply {FILE_URL}"), None])
                replies = await self.ask(command, reply_text=reply_text)
                for text in [replies[-1], "\n".join(logs.output)]:
                    self.assertIn("no reply", text)
                    self.assertNotIn("fake-secret", text)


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


class ServerLogTests(unittest.TestCase):
    def test_token_is_removed_from_messages_and_tracebacks(self):
        def run(application, **kwargs):
            logging.getLogger("some.library").warning("GET %s", FILE_URL)
            try:
                try:
                    raise RuntimeError(f"download failed: {FILE_URL}")
                except RuntimeError:
                    raise ConnectionError("reply failed")
            except ConnectionError as exc:
                # What python-telegram-bot does with an exception from a handler.
                asyncio.run(application.process_error(None, exc))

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
