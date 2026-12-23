"""Let the bot record and search its history in PostgreSQL. Most tests are those of the bot without a database."""

import asyncio
from contextlib import contextmanager, suppress
import signal
from unittest.mock import patch

import psycopg

from fake_bot import BotTestCase
from fake_features import create_echo, known_feature
from fake_server import configured
from fake_telegram import ADMIN, message
from integration.postgres import DatabaseTestCase, make_ready
import test_recording
import test_search
import test_search_scope
import test_whole_bot
from whaleyeah.__main__ import main
from whaleyeah.features.history.store import HistoryStore, Version
from whaleyeah.storage import state, status
from whaleyeah.storage.database import Database
from whaleyeah.storage.state import State


class PostgresBotTestCase(DatabaseTestCase, BotTestCase):
    def set_up_database(self):
        self.query("DROP SCHEMA public CASCADE")
        self.query("CREATE SCHEMA public")

    @contextmanager
    def database_is_away(self):
        # Only now a short limit: when the database is back, the pool may need some seconds to notice.
        with self.without_connections(), patch.object(state, "LIMIT", 1):
            yield

    def state_cannot_be_saved(self):
        return self.refusing_changes("feature_state")

    async def start_bot(self, *, database=None, **settings):
        await super().start_bot(database={"uri": self.uri, **(database or {})}, **settings)

    async def save(self, *versions):
        async with Database(self.uri) as database:
            await HistoryStore(database).save(versions)

    async def state(self, feature):
        async with Database(self.uri) as database:
            return await State(database, feature).load()

    def stored(self):
        return [
            Version(
                chat_id=chat_id, message_id=message_id, sender_id=sender_id, sender_name=sender_name, sent_at=sent_at,
                edited_at=edited_at, recorded=recorded, revision=revision, kind=kind, text=text, original=original,
            )
            for (
                chat_id, message_id, sender_id, sender_name, sent_at, edited_at, recorded, revision, kind, text, original,
            ) in self.query("""
                SELECT chat_id, message_id, sender_id, sender_name, sent_at, nullif(messages.edited_at, '-infinity'), recorded,
                    messages.revision, kind, text, data::text
                FROM messages LEFT JOIN message_originals USING (chat_id, message_id)
                ORDER BY chat_id, message_id
            """)
        ]


class RecordingTests(PostgresBotTestCase, test_recording.RecordingTests):
    pass


class SearchTests(PostgresBotTestCase, test_search.SearchTests):
    pass


class SearchScopeTests(PostgresBotTestCase, test_search_scope.SearchScopeTests):
    pass


class SeveralChatsTests(PostgresBotTestCase, test_search_scope.SeveralChatsTests):
    pass


class WholeBotTests(PostgresBotTestCase, test_whole_bot.WholeBotTests):
    test_every_kind_of_update_with_the_debug_plugins = None  # They have nothing to do with the history.


class InterruptionTests(PostgresBotTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.start_bot()

    @contextmanager
    def message_being_saved(self):
        """Let the bot receive a message that it can save only after the connection that this gives has committed."""
        with psycopg.connect(self.uri) as connection:
            connection.execute("LOCK messages")
            self.queue("message", message("今天天气很好", message_id=7))
            yield connection

    async def until(self, condition):
        async with asyncio.timeout(20):
            while not condition():
                await asyncio.sleep(0.02)

    def waits_for_the_lock(self):
        return ("Lock",) in self.of_sessions("wait_event_type")

    async def test_database_that_is_away_for_a_moment(self):
        with self.without_connections():
            self.queue("message", message("今天天气很好", message_id=7))
            self.queue("inline_query", {"id": "1", "from": ADMIN, "query": "天气", "offset": ""})
            await self.until(lambda: self.telegram.sent("answerInlineQuery"))
        [answer] = self.telegram.sent("answerInlineQuery")
        self.assertEqual([result["title"] for result in answer["results"]], ["暂时无法搜索，请稍后再试"])
        await self.handled()
        _, found = await self.search("天气")
        self.assertEqual(found["title"], "今天天气很好")
        self.assertIn("could not search the history: PoolTimeout: no connection to the database within 5 s", self.log.getvalue())
        self.assertNotRegex(self.log.getvalue(), "could not be saved|天气")

    async def test_connection_that_breaks_while_a_message_is_saved(self):
        with self.message_being_saved():
            await self.until(self.waits_for_the_lock)
            self.query("""
                SELECT pg_terminate_backend(pid) FROM pg_stat_activity
                WHERE datname = current_database() AND wait_event_type = 'Lock'
            """)
        await self.handled()
        self.assertEqual([version.text for version in self.stored()], ["今天天气很好"])
        self.assertNotRegex(self.log.getvalue(), "could not be saved|天气")

    async def test_bot_that_stops_while_a_message_is_saved(self):
        with self.message_being_saved() as connection:
            await self.until(self.waits_for_the_lock)

            def finish():
                self.assertFalse(self.running.done())
                connection.commit()

            asyncio.get_running_loop().call_later(0.5, finish)
            await self.stop_bot()
        self.assertEqual([version.text for version in self.stored()], ["今天天气很好"])


class StartTests(PostgresBotTestCase):
    """Run the whole program. These tests are no coroutines, because the program starts an event loop itself."""

    def start(self, **settings):
        """Return what the bot logs, and whether it asks Telegram for updates. It stops then."""
        polled = []

        def stop():
            polled.append(True)
            signal.raise_signal(signal.SIGTERM)

        self.telegram.on_poll = stop
        with configured(self.telegram, self.log, database={"uri": self.uri}, **settings) as path, suppress(SystemExit):
            main(["run", "-c", str(path)])
        log = self.log.getvalue()
        self.log.seek(0)
        self.log.truncate()  # An error in the log would fail the test.
        return log, bool(polled)

    def prepare(self, *steps):
        async def do():
            async with Database(self.uri) as database:
                for step in steps:
                    await step(database)

        asyncio.run(do())

    async def add_message(self, database):
        await HistoryStore(database).save([test_search.imported(7, "今天天气很好")])

    def test_new_installation(self):
        log, has_started = self.start()
        self.assertTrue(has_started)
        self.assertRegex(log, r"\[WARNING\].*The history is empty. .*import-history")
        log, has_started = self.start()  # and always from now on
        self.assertTrue(has_started)
        self.assertNotIn("The history is empty", log)

    def test_new_installation_that_has_imported_its_history(self):
        self.prepare(status.withdraw_permission, self.add_message)
        log, has_started = self.start()
        self.assertTrue(has_started)
        self.assertNotIn("The history is empty", log)

    def test_history_that_is_not_verified(self):
        self.prepare(status.begin_copy, self.add_message)
        log, has_started = self.start()
        self.assertFalse(has_started)
        self.assertRegex(log, r"\[CRITICAL\].*The bot does not start\. The history in PostgreSQL has not been verified")
        self.assertEqual(len(self.stored()), 1)

    def test_verified_history(self):
        self.prepare(status.begin_copy, self.add_message, make_ready)
        self.assertTrue(self.start()[1])
        self.query("""UPDATE feature_state SET value = jsonb_set(value, '{since}', '"2020-01-01"') WHERE key = 'status'""")
        self.assertTrue(self.start()[1])  # It has been in use.

    def test_start_that_telegram_rejects_does_not_use_the_history(self):
        self.prepare(status.begin_copy, self.add_message, make_ready)
        before = self.query("SELECT * FROM feature_state")
        self.telegram.errors = {"getMe": "Unauthorized"}
        self.assertIn("was rejected", self.start()[0])
        self.assertEqual(self.query("SELECT * FROM feature_state"), before)
        self.telegram.errors.clear()
        self.assertTrue(self.start()[1])

    def test_copy_that_begins_during_the_start(self):
        async def create(settings, services):
            await status.begin_copy(services.database)
            return await create_echo(settings, services)

        self.prepare(status.begin_copy, self.add_message, make_ready)
        with known_feature("echo", create):
            log, has_started = self.start(plugins={"echo": {}})
        self.assertFalse(has_started)
        self.assertRegex(log, r"\[CRITICAL\].*The bot does not start\. The history in PostgreSQL has not been verified")

    def test_history_that_was_verified_long_ago(self):
        self.prepare(status.begin_copy, self.add_message, make_ready)
        self.query("""UPDATE feature_state SET value = jsonb_set(value, '{since}', '"2020-01-01"') WHERE key = 'status'""")
        log, has_started = self.start()
        self.assertFalse(has_started)
        self.assertRegex(log, r"\[CRITICAL\].*The bot does not start\. The history was verified more than an hour ago")
