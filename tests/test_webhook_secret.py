"""Check that the bot does not start with a webhook that accepts forged updates."""

from importlib import import_module
import json
import logging
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, Mock, patch

from fake_server import start_server
from fake_telegram import FakeTelegram


PLUGINS = {"saucenao": {"api_key": "test"}}
WEBHOOK = {"webhook": "https://bot.example.com/path", "listen": "127.0.0.1:10000"}
SAMPLE = json.loads(Path(__file__).parent.parent.joinpath("config.sample.json").read_text(encoding="utf-8"))
REFUSED = [
    None, "", 1234567, ["secret-in-a-list"], "two words", "密钥", "trailing-newline\n", "x" * 257,
    "optional-for-webhook-security", SAMPLE["secret"],
]


class WebhookSecretTests(unittest.TestCase):
    def assert_refused(self, **settings):
        run, check_status = Mock(), AsyncMock()
        with (
            patch("whaleyeah.feature.import_module") as load_plugin,
            self.assertRaises(SystemExit) as stopped,
        ):
            start_server(run, check_status=check_status, plugins=PLUGINS, **settings)
        # Python prints a text to stderr and exits with status 1.
        message = stopped.exception.code
        self.assertIsInstance(message, str)
        self.assertIn("openssl rand -hex 32", message)
        for mock in [run, check_status, load_plugin]:
            mock.assert_not_called()
        return message

    def test_webhook_without_a_usable_secret_is_refused(self):
        self.assert_refused(**WEBHOOK)
        for secret in REFUSED:
            with self.subTest(secret=secret):
                message = self.assert_refused(**WEBHOOK, secret=secret)
                if secret:
                    self.assertNotIn(str(secret).strip(), message)

    def test_webhook_checks_the_configured_secret(self):
        for secret in ["0123456789abcdef" * 4, "A-z_9", "x", "x" * 256]:
            with self.subTest(secret=secret):
                run, check_status = Mock(), AsyncMock()
                with patch("whaleyeah.feature.import_module", wraps=import_module) as load_plugin:
                    start_server(run, check_status=check_status, plugins=PLUGINS, **WEBHOOK, secret=secret)
                self.assertEqual(run.call_args.kwargs["secret_token"], secret)
                self.assertEqual(run.call_args.kwargs["webhook_url"], WEBHOOK["webhook"])
                # So that the checks in assert_refused() can fail.
                check_status.assert_awaited_once()
                load_plugin.assert_any_call(".features.saucenao", "whaleyeah")

    def test_log_hides_the_secret_of_a_webhook_only(self):
        async def run(application, **kwargs):
            bot = await FakeTelegram().make_bot()
            await bot.set_webhook(WEBHOOK["webhook"], secret_token=kwargs.get("secret_token"))
            logging.getLogger("some.library").info(f"a chat message, {kwargs.get("secret_token")}")

        log = start_server(run, **WEBHOOK, secret="webhook-password", log_level="debug")
        self.assertNotIn("setWebhook", log)  # PTB logs the parameters of every call at debug level.
        self.assertIn(" - a chat message, ****************\n", log)
        self.assertNotIn("webhook-password", log)

        for secret in ["", "chat", 7]:
            with self.subTest(secret=secret):
                self.assertIn(" - a chat message, None\n", start_server(run, secret=secret, log_level="debug"))

    def test_polling_needs_no_secret(self):
        for settings in [{}, *({"secret": secret} for secret in REFUSED)]:
            with self.subTest(settings=settings):
                run = Mock()
                start_server(run, **settings)
                run.assert_called_once()
                self.assertNotIn("webhook_url", run.call_args.kwargs)


if __name__ == "__main__":
    unittest.main()
