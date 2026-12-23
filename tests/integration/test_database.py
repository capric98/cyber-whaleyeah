"""Check the connection to PostgreSQL and the changes of its tables."""

import asyncio
from contextlib import suppress
import math
import os
from pathlib import Path
from secrets import token_hex
from tempfile import TemporaryDirectory
import threading
from time import monotonic
from traceback import format_exception
from unittest.mock import patch

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg_pool import PoolTimeout

from integration.postgres import DatabaseTestCase, fresh_database, on_server
from whaleyeah.storage.database import MIGRATIONS, Database


MODULE = "whaleyeah.storage.database"


class MigrationTests(DatabaseTestCase):
    def setUp(self):
        super().setUp()
        self.uri = fresh_database(self.addCleanup)  # each of these tests creates other tables

    def use_migrations(self, files):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        for name, statements in files.items():
            Path(folder.name, name).write_text(statements)
        replaced = patch(f"{MODULE}.MIGRATIONS", Path(folder.name))
        replaced.start()
        self.addCleanup(replaced.stop)

    def applied(self):
        return self.query("SELECT file, applied_at FROM schema_version ORDER BY applied_at")

    def tables(self):
        return {name for name, in self.query("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")}

    async def test_fresh_database_gets_all_tables_once(self):
        with self.assertLogs(MODULE, "INFO") as logs:
            async with Database(self.uri) as database, database.connection() as connection:
                await connection.execute("SELECT text FROM messages")
        applied = self.applied()
        self.assertEqual([file for file, _ in applied], sorted(path.name for path in MIGRATIONS.iterdir()))
        self.assertEqual([record.levelname for record in logs.records], ["INFO"] * len(applied))
        self.assertEqual(self.tables(), {"messages", "message_originals", "feature_state", "ai_memory", "schema_version"})

        with self.assertNoLogs(MODULE):
            async with Database(self.uri):
                pass
        self.assertEqual(self.applied(), applied)

    async def test_two_starts_at_the_same_time_apply_each_file_once(self):
        # A sequence notices every attempt, even one that is rolled back.
        self.query("CREATE SEQUENCE attempts")
        self.use_migrations({"0001_slow.sql": "SELECT nextval('attempts'), pg_sleep(0.3); CREATE TABLE slow ();"})

        async def start():
            async with Database(self.uri):
                return self.tables()

        self.assertEqual(await asyncio.gather(start(), start()), [{"schema_version", "slow"}] * 2)
        self.assertEqual(self.query("SELECT last_value FROM attempts"), [(1,)])

    async def test_file_that_fails_halfway_leaves_nothing_behind(self):
        files = {
            "0002_b.sql": "ALTER TABLE a ADD b int; CREATE TABLE b (); SELECT 1 / 0;",
            "0001_a.sql": "CREATE TABLE a ();",
            "0003_c.sql": "CREATE TABLE c ();",
        }
        self.use_migrations(files)
        with self.assertRaises(psycopg.errors.DivisionByZero):
            async with Database(self.uri):
                self.fail("opened in spite of the error")
        self.assertEqual(self.tables(), {"schema_version", "a"})
        self.assertEqual([file for file, _ in self.applied()], ["0001_a.sql"])

        self.use_migrations({**files, "0002_b.sql": "ALTER TABLE a ADD b int; CREATE TABLE b ();"})
        async with Database(self.uri):
            pass
        self.assertEqual(self.tables(), {"schema_version", "a", "b", "c"})
        self.assertEqual([file for file, _ in self.applied()], ["0001_a.sql", "0002_b.sql", "0003_c.sql"])

    async def test_file_is_applied_and_recorded_or_neither(self):
        self.use_migrations({"0001_a.sql": "CREATE TABLE a (); INSERT INTO schema_version (file) VALUES ('0001_a.sql');"})
        with self.assertRaises(psycopg.errors.UniqueViolation):
            async with Database(self.uri):
                self.fail("opened in spite of the error")
        self.assertEqual(self.tables(), {"schema_version"})

    async def test_older_program_goes_on_with_a_newer_database(self):
        self.use_migrations({"0001_a.sql": "CREATE TABLE a ();", "0002_b.sql": "CREATE TABLE b ();"})
        async with Database(self.uri):
            pass
        self.use_migrations({"0001_a.sql": "CREATE TABLE a ();"})
        with self.assertLogs(MODULE, "WARNING") as logs:
            async with Database(self.uri) as database, database.connection() as connection:
                await connection.execute("SELECT FROM a")
        self.assertIn("0002_b.sql", logs.output[0])
        self.assertNotIn("0001_a.sql", logs.output[0])


class LockTests(DatabaseTestCase):
    async def test_lock_keeps_other_programs_and_starts_out(self):
        events = []

        async def other(use):
            async with use():
                events.append("other")

        for use in (Database(self.uri).lock, lambda: Database(self.uri)):
            events.clear()
            with suppress(ZeroDivisionError):
                async with Database(self.uri).lock():
                    waiting = asyncio.create_task(other(use))
                    await asyncio.sleep(0.3)
                    events.append("released")
                    1 / 0  # also an error releases it
            async with asyncio.timeout(5):
                await waiting
            self.assertEqual(events, ["released", "other"])

    async def test_wait_for_the_lock_is_limited(self):
        async with Database(self.uri).lock():
            started = monotonic()
            with patch(f"{MODULE}.LOCK_LIMIT", 0.2), self.assertRaisesRegex(TimeoutError, "locked for 0.2 seconds"):
                async with Database(self.uri).lock():
                    self.fail("locked twice")
            self.assertLess(monotonic() - started, 2)

    async def test_lookup_of_the_host_name_is_limited(self):
        answer = threading.Event()
        # The event loop waits for this thread in the end, so it has to go on after the test.
        self.addCleanup(answer.set)
        database = Database(make_conninfo(self.uri, host="database.invalid"))
        with patch("socket.getaddrinfo", side_effect=lambda *_, **__: answer.wait(10) and []) as lookup:
            for use in (database.lock, lambda: database):
                started = monotonic()
                with patch(f"{MODULE}.DEFAULT_LIMIT", 0.2):
                    with self.assertRaisesRegex(TimeoutError, "no connection to the database within 0.2 seconds"):
                        async with use():
                            self.fail("connected")
                self.assertLess(monotonic() - started, 2)
            self.assertEqual(lookup.call_count, 2)

    async def test_block_works_with_the_connection_that_has_the_lock(self):
        async with Database(self.uri).lock() as connection:
            holder = await (await connection.execute("""
                SELECT pid = pg_backend_pid() FROM pg_locks JOIN pg_database AS d ON d.oid = database
                WHERE locktype = 'advisory' AND datname = current_database()
            """)).fetchall()
            self.assertEqual(holder, [(True,)])
            await connection.execute("VACUUM")  # is not possible in a transaction


class ConnectionTests(DatabaseTestCase):
    async def borrow_all(self, database):
        """Use five connections at the same time, so that the pool has grown to its full size."""
        everybody = asyncio.Barrier(5)

        async def borrow():
            async with database.connection(limit=5) as connection:
                await everybody.wait()
                return connection.info.backend_pid

        return set(await asyncio.gather(*(borrow() for _ in range(5))))

    async def test_block_is_a_transaction(self):
        async with Database(self.uri) as database:
            async with database.connection() as connection:
                await connection.execute("CREATE TABLE kept ()")
            with self.assertRaises(ZeroDivisionError):
                async with database.connection() as connection:
                    await connection.execute("CREATE TABLE dropped ()")
                    1 / 0
        self.assertEqual(self.query("SELECT to_regclass('kept')::text, to_regclass('dropped')::text"), [("kept", None)])

    async def test_five_connections_at_most_and_none_after_the_end(self):
        async with Database(self.uri) as database:
            self.assertEqual(len(self.of_sessions("pid")), 1)
            self.assertEqual(len(await self.borrow_all(database)), 5)
            async with asyncio.TaskGroup() as others:
                release = asyncio.Event()
                taken = asyncio.Barrier(6)

                async def keep():
                    async with database.connection():
                        await taken.wait()
                        await release.wait()

                for _ in range(5):
                    others.create_task(keep())
                await taken.wait()
                started = monotonic()
                with self.assertRaisesRegex(PoolTimeout, "no connection to the database within 0.2 seconds"):
                    async with database.connection(limit=0.2):
                        self.fail("a sixth connection")
                self.assertLess(monotonic() - started, 2)
                release.set()
        self.assertEqual(self.of_sessions("pid"), [])

    async def test_block_without_a_limit_does_not_wait_forever_for_its_connection(self):
        name = conninfo_to_dict(self.uri)["dbname"]
        self.addCleanup(on_server, f"ALTER DATABASE {name} ALLOW_CONNECTIONS true")
        async with Database(self.uri) as database, database.connection(limit=math.inf) as connection:
            on_server(f"ALTER DATABASE {name} ALLOW_CONNECTIONS false")
            with (
                patch(f"{MODULE}.DEFAULT_LIMIT", 0.5), self.assertLogs("psycopg.pool", "WARNING"),
                self.assertRaises(PoolTimeout),
            ):
                async with asyncio.timeout(10), database.connection(limit=math.inf):
                    self.fail("connected")
            await connection.execute("SELECT 1")  # The other block can go on.

    async def test_limit_cancels_the_query(self):
        async with Database(self.uri) as database:
            started = monotonic()
            with self.assertRaises(TimeoutError):
                async with database.connection(limit=0.2) as connection:
                    await connection.execute("SELECT pg_sleep(60)")
            self.assertLess(monotonic() - started, 5)
            self.assertNotIn(("active",), self.of_sessions("state"))
            async with database.connection() as connection:
                await connection.execute("SELECT 1")

    async def test_connections_that_the_server_closed_are_replaced_at_once(self):
        async with Database(self.uri) as database:
            before = await self.borrow_all(database)
            self.of_sessions("pg_terminate_backend(pid)")
            with self.assertLogs("psycopg.pool", "WARNING"):
                async with database.connection(limit=3) as connection:
                    await connection.execute("SELECT 1")
            self.assertTrue(before.isdisjoint(await self.borrow_all(database)))

    async def test_request_waits_longer_than_the_pool_tries_to_connect(self):
        async def use():
            async with database.connection(limit=30) as connection:
                await connection.execute("SELECT 1")

        name = conninfo_to_dict(self.uri)["dbname"]
        with patch(f"{MODULE}.DEFAULT_LIMIT", 1):
            database = Database(self.uri)
        async with database:
            await self.borrow_all(database)
            on_server(f"ALTER DATABASE {name} ALLOW_CONNECTIONS false")
            on_server("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s", name)
            with self.assertLogs("psycopg.pool", "WARNING") as logs:
                waiting = asyncio.create_task(use())
                async with asyncio.timeout(20):
                    # Five connections were lost, and the request itself can make the pool try once more.
                    while sum("reconnection attempt" in line for line in logs.output) < 7:
                        await asyncio.sleep(0.05)
                on_server(f"ALTER DATABASE {name} ALLOW_CONNECTIONS true")
                await waiting


class PasswordTests(DatabaseTestCase):
    """The role of these tests may do nothing but log in and use its own database, which is also enough for the bot."""

    @classmethod
    def setUpClass(cls):
        role, cls.password = f"whaleyeah_test_{token_hex(8)}", token_hex(16)
        on_server(f"CREATE ROLE {role} LOGIN PASSWORD '{cls.password}'")
        cls.addClassCleanup(on_server, f"DROP ROLE {role}")
        super().setUpClass()  # after the role, so that its database is dropped before it
        address = conninfo_to_dict(cls.uri)
        on_server(f"ALTER DATABASE {address['dbname']} OWNER TO {role}")
        cls.address = make_conninfo(**{**address, "user": role, "password": None})

    async def test_password_comes_from_the_address_or_the_environment(self):
        in_address = make_conninfo(self.address, password=self.password)
        for uri, environment in ((in_address, "wrong"), (self.address, self.password)):
            with patch.dict(os.environ, PGPASSWORD=environment):
                async with Database(uri) as database, database.connection() as connection:
                    self.assertEqual(connection.info.password, self.password)

    def test_address_that_cannot_be_read_is_not_shown(self):
        for uri in (
            f"mongodb://bot:{self.password}@db/history", f"postgresql://bot:{self.password}%zz@db/history",
            f"password={self.password} host",
        ):
            with self.assertRaisesRegex(ValueError, "address of the database") as caught:
                Database(uri)
            self.assertNotIn(self.password, "".join(format_exception(caught.exception)))

    async def test_server_that_is_away_for_a_moment(self):
        uri = make_conninfo(self.address, password=self.password)
        name = conninfo_to_dict(uri)["dbname"]
        async with Database(uri) as database:
            on_server(f"ALTER DATABASE {name} ALLOW_CONNECTIONS false")
            on_server("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s", name)
            with self.assertLogs(level="INFO") as logs:
                with self.assertRaises(PoolTimeout) as caught:
                    async with database.connection(limit=0.5):
                        self.fail("connected")
                with self.assertRaises(psycopg.OperationalError) as refused:
                    async with Database(uri):
                        self.fail("connected")
                on_server(f"ALTER DATABASE {name} ALLOW_CONNECTIONS true")
                async with database.connection(limit=10) as connection:
                    await connection.execute("SELECT 1")
        self.assertIn("error connecting", "".join(logs.output))
        for text in (*logs.output, *format_exception(caught.exception), *format_exception(refused.exception)):
            self.assertNotIn(self.password, text)
