"""Keep the values of features in PostgreSQL. Most tests are those without a database."""

import asyncio
from contextlib import contextmanager
from unittest.mock import patch

import psycopg

from integration.postgres import DatabaseTestCase
import test_state
from whaleyeah.storage import state
from whaleyeah.storage.database import Database
from whaleyeah.storage.state import State


class StateTests(DatabaseTestCase, test_state.StateTests):
    async def asyncSetUp(self):
        await DatabaseTestCase.asyncSetUp(self)
        self.query("DROP SCHEMA public CASCADE")
        self.query("CREATE SCHEMA public")
        self.database = await self.enterAsyncContext(Database(self.uri))

    def state(self, feature="live"):
        return State(self.database, feature)

    @contextmanager
    def database_is_away(self):
        # Only now a short limit: when the database is back, the pool may need some seconds to notice.
        with self.without_connections(), patch.object(state, "LIMIT", 1):
            yield

    def database_cannot_save(self):
        return self.refusing_changes("feature_state")

    async def test_removed_value_leaves_no_row(self):
        await self.state().save({"a": 1, "b": 1})
        await self.state().save({"b": None, "c": None})
        self.assertEqual(self.query("SELECT feature, key, value FROM feature_state"), [("live", "a", 1)])

    async def test_values_saved_at_the_same_time(self):
        live = self.state()
        await asyncio.gather(*[live.save({str(number): number, "all": 1, "none": None}) for number in range(20)])
        self.assertEqual(await self.state().load(), {"all": 1, **{str(number): number for number in range(20)}})

    async def test_database_that_does_not_answer(self):
        self.assertLessEqual(state.LIMIT, 10)
        live = self.state()
        with psycopg.connect(self.uri) as connection:
            connection.execute("LOCK feature_state")
            with patch.object(state, "LIMIT", 0.5):
                async with asyncio.timeout(5):
                    with self.assertRaises(TimeoutError):
                        await live.load()
                async with asyncio.timeout(5):
                    with self.assertLogs("whaleyeah.storage.state", "WARNING"):
                        await live.save({"a": 1})
        self.assertEqual(await live.load(), {"a": 1})
