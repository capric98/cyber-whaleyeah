"""Check how `pause` lets the updates wait at Telegram."""

import contextlib
import io
import unittest
from unittest.mock import patch

from fake_server import configured
from fake_telegram import FakeTelegram
from whaleyeah.legacy.history import mongodb
from whaleyeah.legacy.history.__main__ import main
from whaleyeah.storage.database import Database


WEBHOOK = {"webhook": "https://bot.example.com/path", "listen": "127.0.0.1:8443", "secret": "webhook-password"}


class PauseTests(unittest.TestCase):
    def setUp(self):
        self.telegram = FakeTelegram()
        self.telegram.results["getWebhookInfo"] = {"url": "", "has_custom_certificate": False, "pending_update_count": 7}
        for owner, name in ((mongodb, "AsyncMongoClient"), (Database, "__init__")):
            self.enterContext(patch.object(owner, name, side_effect=AssertionError("no database is needed")))

    def pause(self, **settings):
        output = io.StringIO()
        with configured(self.telegram, io.StringIO(), **settings) as config, contextlib.redirect_stdout(output):
            with self.assertRaises(SystemExit) as end:
                main(["pause", "-c", str(config)])
        self.assertNotIn("fake-secret", output.getvalue())
        return end.exception.code, output.getvalue()

    def test_webhook_is_removed_and_the_updates_stay(self):
        code, output = self.pause(**WEBHOOK)
        self.assertEqual(code, 0)
        self.assertIn("7 updates are waiting", output)
        self.assertEqual(self.telegram.sent("deleteWebhook"), [{"drop_pending_updates": False}])

    def test_polling_needs_nothing(self):
        code, output = self.pause()
        self.assertEqual((code, self.telegram.calls), (0, []))
        self.assertIn("nothing was changed", output)

    def test_bot_that_has_just_started(self):
        self.telegram.results["getWebhookInfo"]["url"] = "https://bot.example.com/path"
        code, output = self.pause(**WEBHOOK)
        self.assertEqual(code, 1)
        self.assertIn("There is a webhook again", output)

    def test_telegram_refuses(self):
        for method, error in (("getMe", "Unauthorized"), ("deleteWebhook", "Bad Request: no")):
            self.telegram.errors = {method: error}
            code, output = self.pause(**WEBHOOK)
            self.assertEqual(code, 1)
            self.assertIn("The webhook could not be removed: ", output)
