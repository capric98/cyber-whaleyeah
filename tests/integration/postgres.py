"""Fresh databases for the tests."""

import asyncio
from contextlib import contextmanager
import os
from secrets import token_hex
import unittest

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from whaleyeah.storage.status import only_tool, permit_start


SERVER = os.environ.get("TEST_DATABASE_URL")


def on_server(statement, *parameters):
    """Run a statement outside the databases of the tests."""
    with psycopg.connect(SERVER, autocommit=True) as connection:
        connection.execute(statement, parameters)


def fresh_database(add_cleanup):
    """Create a database, have it dropped in the end, and return its address."""
    name = f"whaleyeah_test_{token_hex(8)}"
    on_server(f"CREATE DATABASE {name}")
    add_cleanup(on_server, f"DROP DATABASE {name} WITH (FORCE)")
    return make_conninfo(SERVER, dbname=name)


async def make_ready(database):
    """Let the bot start, as a final check does that has found no difference."""
    async with only_tool(database) as tool:
        await permit_start(database, tool)


@unittest.skipUnless(SERVER, "TEST_DATABASE_URL is not set")
class DatabaseTestCase(unittest.IsolatedAsyncioTestCase):
    """The tests of a class share a fresh database."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.uri = fresh_database(cls.addClassCleanup)

    async def asyncSetUp(self):
        await super().asyncSetUp()
        asyncio.get_running_loop().slow_callback_duration = 60  # no warnings, although query() blocks the event loop

    def query(self, statement, *parameters):
        """Look into the database on a connection of its own."""
        with psycopg.connect(self.uri, autocommit=True) as connection:
            cursor = connection.execute(statement, parameters)
            return cursor.fetchall() if cursor.description else None

    def of_sessions(self, expression):
        """The value of an SQL expression for every other connection to the database."""
        return self.query(f"""
            SELECT {expression} FROM pg_stat_activity
            WHERE datname = current_database() AND pid <> pg_backend_pid() AND backend_type = 'client backend'
        """)

    @contextmanager
    def without_connections(self):
        """End all connections to the database, and refuse new ones while the block runs."""
        name = conninfo_to_dict(self.uri)["dbname"]
        on_server(f"ALTER DATABASE {name} ALLOW_CONNECTIONS false")
        try:
            on_server("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s", name)
            yield
        finally:
            on_server(f"ALTER DATABASE {name} ALLOW_CONNECTIONS true")

    @contextmanager
    def refusing_changes(self, table):
        """Let every change of a table fail while the block runs, as if the disk were full. It can still be read."""
        self.query("""
            CREATE FUNCTION refuse() RETURNS trigger LANGUAGE plpgsql
            AS $$ BEGIN RAISE SQLSTATE '53100'; END $$
        """)
        self.query(f"""
            CREATE TRIGGER refuse BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE ON {table}
            EXECUTE FUNCTION refuse()
        """)
        try:
            yield
        finally:
            self.query("DROP FUNCTION refuse CASCADE")
