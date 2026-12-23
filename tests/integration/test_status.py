"""Check when the bot may start with the history, and how a tool changes that."""

import asyncio

from psycopg import OperationalError

from integration.postgres import DatabaseTestCase, make_ready
from whaleyeah.storage import status
from whaleyeah.storage.database import Database
from whaleyeah.storage.status import NotReady, Status


class StatusTestCase(DatabaseTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.query("DROP SCHEMA public CASCADE")
        self.query("CREATE SCHEMA public")
        self.database = await self.enterAsyncContext(Database(self.uri))

    def add_message(self):
        self.query("""
            INSERT INTO messages (chat_id, message_id, sender_id, sender_name, sent_at, edited_at, recorded, revision, kind, text)
            VALUES (-1001, 1, 43, 'Member', now(), '-infinity', true, 7, 'text', 'hello')
        """)
        self.query("""
            INSERT INTO message_originals (chat_id, message_id, edited_at, revision, data)
            VALUES (-1001, 1, '-infinity', 7, '{}')
        """)

    def stored(self):
        """How many messages and originals there are."""
        return self.query("SELECT (SELECT count(*) FROM messages), (SELECT count(*) FROM message_originals)")[0]

    async def status(self):
        return (await status.read_status(self.database))[0]

    async def become(self, wanted):
        """Reach a status in the usual way."""
        if wanted in (Status.UNVERIFIED, Status.READY):
            await status.begin_copy(self.database)
        if wanted is Status.READY:
            await make_ready(self.database)
        if wanted is Status.IN_USE:
            with self.assertLogs("whaleyeah.storage.status", "WARNING"):
                await status.begin_use(self.database)
        self.assertIs(await self.status(), wanted)


class StartTests(StatusTestCase):
    async def test_check_alone_changes_nothing(self):
        for before in (Status.NONE, Status.READY, Status.IN_USE):
            with self.subTest(before), self.assertNoLogs("whaleyeah.storage.status"):
                self.query("TRUNCATE feature_state")
                await self.become(before)
                stored = self.query("SELECT * FROM feature_state")
                await status.check_status(self.database)
                self.assertEqual(self.query("SELECT * FROM feature_state"), stored)

    async def test_new_installation_starts_with_a_warning(self):
        with self.assertLogs("whaleyeah.storage.status", "WARNING") as logs:
            await status.begin_use(self.database)
        self.assertIn("The history is empty", logs.output[0])
        self.assertIs(await self.status(), Status.IN_USE)
        with self.assertNoLogs("whaleyeah.storage.status"):  # not again
            await status.begin_use(self.database)

    async def test_new_installation_that_has_imported_its_history(self):
        await status.withdraw_permission(self.database)
        self.add_message()
        with self.assertNoLogs("whaleyeah.storage.status"):
            await status.begin_use(self.database)
        self.assertIs(await self.status(), Status.IN_USE)

    async def test_unverified_history(self):
        await self.become(Status.UNVERIFIED)
        for step in (status.check_status, status.begin_use):
            with self.assertRaisesRegex(NotReady, "has not been verified.*legacy.history --help"):
                await step(self.database)
        self.assertIs(await self.status(), Status.UNVERIFIED)

    async def test_verified_history_only_within_an_hour(self):
        await self.become(Status.READY)

        def verified_before(age):
            self.query("""
                UPDATE feature_state SET value = jsonb_set(value, '{since}', to_jsonb(now() - %s::interval))
                WHERE feature = 'history' AND key = 'status'
            """, age)

        verified_before("60 minutes")
        for step in (status.check_status, status.begin_use):
            with self.assertRaisesRegex(NotReady, "more than an hour ago.*legacy.history --help"):
                await step(self.database)
        self.assertIs(await self.status(), Status.READY)
        verified_before("59 minutes")
        await status.begin_use(self.database)
        self.assertIs(await self.status(), Status.IN_USE)
        await status.begin_use(self.database)


class ToolTests(StatusTestCase):
    async def test_what_a_copy_does(self):
        for before in Status:
            with self.subTest(before):
                self.query("TRUNCATE feature_state")
                await self.become(before)
                self.add_message()
                used = before is Status.IN_USE
                self.assertEqual(await status.begin_copy(self.database), not used)
                self.assertEqual(self.stored(), (1, 1) if used else (0, 0))
                self.assertIs(await self.status(), Status.IN_USE if used else Status.UNVERIFIED)
                self.query("TRUNCATE messages CASCADE")

    async def test_what_an_import_and_a_verification_do(self):
        for step, results in (
            (status.withdraw_permission, [Status.NONE, Status.UNVERIFIED, Status.UNVERIFIED, Status.IN_USE]),
            (make_ready, [Status.READY, Status.READY, Status.READY, Status.IN_USE]),
        ):
            for before, after in zip(Status, results, strict=True):
                with self.subTest(step.__name__, before=before):
                    self.query("TRUNCATE feature_state")
                    await self.become(before)
                    await step(self.database)
                    self.assertIs(await self.status(), after)

    async def test_hour_begins_with_the_last_verification(self):
        await self.become(Status.READY)
        self.query("""UPDATE feature_state SET value = '{"name": "ready", "since": "2020-01-01"}' WHERE key = 'status'""")
        await make_ready(self.database)
        await status.begin_use(self.database)

    async def test_permission_needs_the_lock_of_the_tool(self):
        """If its connection has broken, another copy may have emptied the tables since the check."""
        other = await self.enterAsyncContext(Database(self.uri))
        with self.assertRaises(OperationalError):
            async with status.only_tool(self.database) as tool:
                self.query("SELECT pg_terminate_backend(%s, 10000)", tool.info.backend_pid)  # waits until it is gone
                async with status.only_tool(other):
                    await status.begin_copy(other)
                await status.permit_start(self.database, tool)
        self.assertIs(await self.status(), Status.UNVERIFIED)

    async def test_lock_of_the_tool_is_lost_while_the_permission_waits(self):
        other = await self.enterAsyncContext(Database(self.uri))
        with self.assertRaises(OperationalError):
            async with status.only_tool(self.database) as tool:
                async with other.lock():  # as another copy holds it
                    permission = asyncio.create_task(status.permit_start(self.database, tool))
                    await asyncio.sleep(0.2)
                    self.query("SELECT pg_terminate_backend(%s, 10000)", tool.info.backend_pid)  # waits until it is gone
                await permission
        self.assertIs(await self.status(), Status.NONE)

    async def test_start_of_the_last_copy(self):
        self.assertEqual(await status.read_status(self.database), (Status.NONE, None))
        for _ in range(2):
            [[before]] = self.query("SELECT clock_timestamp()")
            await status.begin_copy(self.database)
            [[after]] = self.query("SELECT clock_timestamp()")
            _, began = await status.read_status(self.database)
            self.assertTrue(before <= began <= after)
            await make_ready(self.database)
            await status.withdraw_permission(self.database)
            self.assertEqual((await status.read_status(self.database))[1], began)

    async def test_only_one_tool_at_a_time(self):
        other = await self.enterAsyncContext(Database(self.uri))
        with self.assertRaises(ZeroDivisionError):
            async with asyncio.timeout(10), status.only_tool(self.database):
                with self.assertRaisesRegex(NotReady, "Another tool"):
                    async with status.only_tool(other):
                        self.fail("two tools")
                await self.become(Status.IN_USE)
                async with Database(self.uri) as bot:  # it can start while a tool runs
                    await status.begin_use(bot)
                1 / 0
        async with status.only_tool(other):
            pass


class SimultaneousTests(StatusTestCase):
    async def test_start_and_copy_wait_for_the_lock(self):
        self.add_message()
        async with asyncio.TaskGroup() as tasks:
            async with self.database.lock():
                waiting = [
                    tasks.create_task(status.begin_copy(self.database)), tasks.create_task(make_ready(self.database)),
                    tasks.create_task(status.withdraw_permission(self.database)),
                ]
                done, _ = await asyncio.wait(waiting, timeout=0.3)
                self.assertEqual(done, set())
                self.assertEqual(self.stored(), (1, 1))
        self.assertEqual(self.stored(), (0, 0))

    async def test_start_at_the_same_moment_as_a_copy(self):
        winners = set()
        for number in range(20):
            self.query("TRUNCATE feature_state")
            self.add_message()
            steps = [status.begin_use(self.database), status.begin_copy(self.database)]
            started, emptied = await asyncio.gather(*steps[::(-1) ** number], return_exceptions=True)
            if number % 2:
                started, emptied = emptied, started
            if started is None:
                self.assertIs(emptied, False)
                self.assertEqual((self.stored(), await self.status()), ((1, 1), Status.IN_USE))
            else:
                self.assertIsInstance(started, NotReady)
                self.assertIs(emptied, True)
                self.assertEqual((self.stored(), await self.status()), ((0, 0), Status.UNVERIFIED))
            winners.add(started is None)
            self.query("TRUNCATE messages CASCADE")
        self.assertEqual(winners, {True, False})
