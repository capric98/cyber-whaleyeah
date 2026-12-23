"""Check how the bot opens its database, and what it says if it cannot start with it."""

import signal
import unittest
from unittest.mock import AsyncMock, patch

import psycopg

from fake_bot import BotTestCase
from fake_server import FakeDatabase, configured
from whaleyeah import app
from whaleyeah.__main__ import main
from whaleyeah.storage.database import Database
from whaleyeah.storage.status import NotReady


class DatabaseStartTests(BotTestCase):
    async def test_words_are_indexed(self):
        await self.start_bot()
        self.assertEqual(self.history.indexes, ["tokens"])

    async def test_former_option_use_text_search_is_ignored(self):
        await self.start_bot(database={"use_text_search": True})
        self.assertEqual(self.history.indexes, ["tokens"])


class RefusedStartTests(BotTestCase):
    """Run the whole program. These tests are no coroutines, because the program starts an event loop itself."""

    def refusal(self, **settings):
        """Return what the bot says when it does not start. It has not talked to Telegram then."""
        self.telegram.on_poll = lambda: signal.raise_signal(signal.SIGTERM)  # A bot that starts nevertheless stops at once.
        with configured(self.telegram, self.log, **settings) as path, self.assertRaises(SystemExit) as stopped:
            main(["run", "-c", str(path)])
        self.assertEqual(stopped.exception.code, 1)
        self.assertEqual(self.telegram.calls, [])
        log = self.log.getvalue()
        self.log.seek(0)
        self.log.truncate()  # An error in the log would fail the test.
        self.assertRegex(log, r"^\[CRITICAL\] [^\n]* The bot does not start\. [^\n]*\n$")  # one line, without a traceback
        return log

    def test_status_that_forbids_the_start(self):
        with patch.object(app, "check_status", AsyncMock(side_effect=NotReady("Finish the move first."))) as check_status:
            self.assertIn("The bot does not start. Finish the move first.\n", self.refusal())
        self.assertIsInstance(check_status.await_args.args[0], FakeDatabase)

    def test_address_of_mongodb(self):
        with patch.object(app, "Database") as database:
            log = self.refusal(database={"uri": "mongodb://bot:hunter2@whaleyeah-mongodb:27017"})
        database.assert_not_called()
        self.assertIn("still names MongoDB", log)
        self.assertIn("docker compose run --rm --no-deps whaleyeah python -m whaleyeah.legacy.history --help", log)
        self.assertNotIn("hunter2", log)

    def test_database_that_cannot_be_used(self):
        def fail(error):
            return patch.object(FakeDatabase, "__aenter__", AsyncMock(side_effect=error))

        for patcher, reason in [
            (patch.object(app, "Database", Database), "has to look like postgresql://user@host/name"),
            (fail(psycopg.OperationalError("connection failed:\n\tno password for hunter2")), "failed: no password for *******. "),
            (fail(TimeoutError("no connection within 30 seconds")), "used: no connection within 30 seconds. "),
            (fail(TimeoutError()), "used: it does not answer. "),
        ]:
            with self.subTest(reason), patcher:
                log = self.refusal(database={"uri": "postgresql://bot:hunter2@db/%zz"})
                for text in [reason, "database.uri", "POSTGRES_PASSWORD"]:
                    self.assertIn(text, log)
                self.assertNotIn("hunter2", log)


if __name__ == "__main__":
    unittest.main()
