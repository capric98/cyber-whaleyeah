"""The PostgreSQL database that the bot and the command line tools share."""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
import logging
from pathlib import Path
from traceback import extract_tb
from typing import Self

from psycopg import AsyncConnection, Error, OperationalError, ProgrammingError
from psycopg.conninfo import make_conninfo
from psycopg_pool import AsyncConnectionPool, PoolTimeout


logger = logging.getLogger(__name__)

MIGRATIONS = Path(__file__).with_name("migrations")
LOCK_KEY = 7_236_514_908  # any number, as long as all versions of the bot and the tools use the same one

# In seconds.
CONNECT_LIMIT = 10
LOCK_LIMIT = 60
MIGRATION_LIMIT = 3600  # rebuilding the index of a long history takes minutes
DEFAULT_LIMIT = 30


class Database:
    """Open while the `async with` block runs. Opening it first applies the schema files that the database lacks.

    The password is part of the address or stands in the environment variable PGPASSWORD.
    """

    def __init__(self, uri: str) -> None:
        try:
            self._address = make_conninfo(uri, connect_timeout=CONNECT_LIMIT)
        except ProgrammingError:
            # The original error quotes what it does not understand, which may be the password.
            raise ValueError("the address of the database has to look like postgresql://user@host/name") from None
        self._pool = AsyncConnectionPool(
            self._address, name="database", open=False, min_size=1, max_size=5, check=self._check,
            reconnect_timeout=DEFAULT_LIMIT,  # then the next request tries again at once, instead of after minutes
            reconnect_failed=self._reconnect_failed,
        )

    async def __aenter__(self) -> Self:
        async with self.lock() as connection, asyncio.timeout(MIGRATION_LIMIT):
            await _apply_missing_migrations(connection)
        try:
            await self._pool.open(wait=True, timeout=DEFAULT_LIMIT)
        except BaseException:
            await self._pool.close()
            raise
        return self

    async def __aexit__(self, *_: object) -> None:
        await self._pool.close()

    @asynccontextmanager
    async def connection(self, limit: float = DEFAULT_LIMIT) -> AsyncGenerator[AsyncConnection]:
        """Lend a connection for one transaction, which is committed at the end of the block or rolled back after an error.

        If the wait for the connection and the block together take longer than `limit` seconds, the running query is
        cancelled and TimeoutError raised. A server that does not react can delay this by 10 seconds. If there was no
        connection within the limit, or within DEFAULT_LIMIT if that is shorter, PoolTimeout is raised, an OperationalError
        like that of a connection that breaks. So `limit=math.inf` allows a long block, but not a long wait before it.
        """
        lent = False
        try:
            # The pool stops trying to connect at some time. While another block has a connection, only a new request makes it
            # begin again, so without a limit of its own this one could wait forever.
            async with asyncio.timeout(limit), self._pool.connection(timeout=DEFAULT_LIMIT) as connection:
                lent = True
                yield connection
        except TimeoutError:
            if lent:
                raise
            raise PoolTimeout(f"no connection to the database within {limit} seconds") from None

    @asynccontextmanager
    async def lock(self) -> AsyncGenerator[AsyncConnection]:
        """Keep everybody else who wants this lock out while the block runs: another start of the bot, another tool.

        The lock belongs to the connection that the block gets, which is in autocommit mode and not one of the pool.
        Should that connection break, the lock is gone, so changes that rely on the lock are made through it. The block
        needs time limits of its own.
        """
        try:
            # CONNECT_LIMIT does not cover the lookup of the host name. The pool has a limit of its own for all of this.
            async with asyncio.timeout(DEFAULT_LIMIT):
                connection = await AsyncConnection.connect(self._address, autocommit=True)
        except TimeoutError:
            raise TimeoutError(f"no connection to the database within {DEFAULT_LIMIT} seconds") from None
        async with connection:
            try:
                async with asyncio.timeout(LOCK_LIMIT):
                    await connection.execute("SELECT pg_advisory_lock(%s)", [LOCK_KEY])
            except TimeoutError:
                raise TimeoutError(f"something else has kept the database locked for {LOCK_LIMIT} seconds") from None
            yield connection

    async def _check(self, connection: AsyncConnection) -> None:
        """Called by the pool before it lends a connection."""
        try:
            await self._pool.check_connection(connection)
        except Exception:
            # A restart of the server breaks all connections. The pool would find them one by one, with longer and longer
            # pauses in between, so let it look at all of them now.
            await self._pool.check()
            raise

    async def _reconnect_failed(self, pool: AsyncConnectionPool) -> None:
        """Called by the pool when it stops trying to connect. Only a new request would let it try again."""
        if pool.get_stats()["requests_waiting"]:
            await pool.check()


def describe(error: Exception) -> str:
    """Say in a log line what went wrong, without the text of the error, which may quote a message or a query.

    Only the text about a connection that is missing or broken cannot quote anything, and it is the only one with a reason.
    PostgreSQL gives all other errors a code. Of anything else, the line tells the place in the program.
    """
    name = type(error).__name__
    if isinstance(error, Error) and error.sqlstate:
        return f"{name} ({error.sqlstate})"
    if isinstance(error, OperationalError):
        return f"{name}: {" ".join(str(error).split())}"
    place = extract_tb(error.__traceback__)[-1]
    return f"{name} in {place.filename}, line {place.lineno}"


async def _apply_missing_migrations(connection: AsyncConnection) -> None:
    files = await asyncio.to_thread(_read_migrations)
    await connection.execute(
        "CREATE TABLE IF NOT EXISTS schema_version (file text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
    )
    applied = {file for file, in await (await connection.execute("SELECT file FROM schema_version")).fetchall()}
    if unknown := sorted(applied - files.keys()):
        logger.warning("a newer version of this program has already changed the database: %s", ", ".join(unknown))
    for file, statements in files.items():
        if file not in applied:
            async with connection.transaction():
                await connection.execute(statements)
                await connection.execute("INSERT INTO schema_version (file) VALUES (%s)", [file])
            logger.info("applied %s", file)


def _read_migrations() -> dict[str, str]:
    return {path.name: path.read_text() for path in sorted(MIGRATIONS.glob("*.sql"))}
