"""Check what features find after a restart, and what happens if the database is away. integration/ repeats this."""

import unittest

from fake_state import FakeState, FakeTable


MODULE = "whaleyeah.storage.state"


class StateTests(unittest.IsolatedAsyncioTestCase):
    # The tests in integration/ replace these four methods.

    async def asyncSetUp(self):
        self.table = FakeTable()

    def state(self, feature="live"):
        """What a feature gets from a bot that has just started."""
        return FakeState(self.table, feature)

    def database_is_away(self):
        return self.table.refusing("read", "write")

    def database_cannot_save(self):
        return self.table.refusing("write")

    async def test_values_survive_a_restart(self):
        self.assertEqual(await self.state().load(), {})
        values = {"1/-1001": "2026-12-23 20:00:00", "1/@whales": "", "level": 0, "list": [1, {"键": None}], "no": False}
        await self.state().save(values)
        self.assertEqual(await self.state().load(), values)

    async def test_only_the_given_values_change(self):
        state = self.state()
        await state.save({"a": 1, "b": 2, "c": 3})
        await state.save({"b": 20, "c": None, "d": 4, "e": None})
        for reader in [state, self.state()]:
            self.assertEqual(await reader.load(), {"a": 1, "b": 20, "d": 4})

    async def test_features_do_not_share_their_values(self):
        await self.state("live").save({"a": 1, "b": 1})
        await self.state("pizza").save({"a": 2, "b": None})
        self.assertEqual(await self.state("live").load(), {"a": 1, "b": 1})
        self.assertEqual(await self.state("pizza").load(), {"a": 2})

    async def test_database_that_is_away(self):
        state = self.state()
        await state.save({"a": 1, "b": 1, "c": 1})
        with self.database_is_away():
            with self.assertLogs(MODULE, "WARNING") as logs:
                await state.save({"a": 2, "b": None})
            self.assertRegex(logs.output[0], "live: could not save a, b: (OperationalError|PoolTimeout): no connection")
            self.assertEqual(len(logs.output), 1)
            with self.assertNoLogs(MODULE), self.assertRaises(Exception):
                await state.load()
        self.assertEqual(await self.state().load(), {"a": 1, "b": 1, "c": 1})
        with self.assertNoLogs(MODULE):
            for reader in [state, state, self.state()]:  # The first one saves.
                self.assertEqual(await reader.load(), {"a": 2, "c": 1})

    async def test_database_that_cannot_save(self):
        state = self.state()
        await state.save({"a": 1, "b": 1})
        with self.database_cannot_save():
            with self.assertLogs(MODULE, "WARNING"):
                await state.save({"a": 2, "b": None})
            for _ in range(2):
                with self.assertLogs(MODULE, "WARNING") as logs:
                    self.assertEqual(await state.load(), {"a": 2})
                self.assertEqual(len(logs.output), 1)
        self.assertEqual(await self.state().load(), {"a": 1, "b": 1})
        await state.load()
        self.assertEqual(await self.state().load(), {"a": 2})

    async def test_closing_saves_what_could_not_be_saved(self):
        state = self.state()
        await state.save({"a": 1, "b": 1})
        with self.database_cannot_save():
            with self.assertLogs(MODULE, "WARNING"):
                await state.save({"a": 2, "b": None})
            with self.assertLogs(MODULE, "WARNING") as logs:
                await state.close()
            self.assertEqual(len(logs.output), 1)
        await state.close()
        self.assertEqual(await self.state().load(), {"a": 2})

    async def test_newer_value_replaces_one_that_could_not_be_saved(self):
        state = self.state()
        with self.database_cannot_save(), self.assertLogs(MODULE, "WARNING"):
            await state.save({"a": 1, "b": 1})
            await state.save({"b": 2})
        await state.save({"a": 3})
        self.assertEqual(await state.load(), {"a": 3, "b": 2})
        self.assertEqual(await self.state().load(), {"a": 3, "b": 2})


class UsageTests(unittest.IsolatedAsyncioTestCase):
    async def test_nothing_to_save_costs_no_query(self):
        table = FakeTable()
        state = FakeState(table, "live")
        await state.save({})
        await state.close()
        self.assertEqual(table.used, [])
        await state.load()
        self.assertEqual(table.used, ["read"])


if __name__ == "__main__":
    unittest.main()
