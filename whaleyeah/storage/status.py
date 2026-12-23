"""Whether the bot may start with the history in PostgreSQL.

The history moves there from MongoDB, with tools that can be tried out before, stop halfway, or find a mistake. A status
keeps the bot from starting with a history that is not complete:

    none        nobody has copied anything; the bot starts as a new installation
    unverified  a copy has begun; the bot does not start
    ready       everything has been compared and matches; the bot starts, but only within an hour
    in use      the bot has started; it always may from now on, and no tool deletes what it has recorded

The bot checks the status before it contacts Telegram. Right before it receives updates, it checks again and writes that
the history is in use. So a start that fails in between, perhaps because Telegram rejects the token, changes nothing. A tool
changes the status before it changes anything else. All of them hold the lock of the database meanwhile, so the bot cannot
start just before a copy empties the tables.
"""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import datetime
from enum import Enum
import logging
import math

from psycopg import AsyncConnection

from .database import DEFAULT_LIMIT, Database


logger = logging.getLogger(__name__)

TOOL_LOCK_KEY = 7_236_514_909  # any number except LOCK_KEY of the database


class Status(Enum):
    NONE = None
    UNVERIFIED = "unverified"
    READY = "ready"
    IN_USE = "in use"


class NotReady(Exception):
    """The message tells the owner what to do."""


def names_mongodb(address: str) -> bool:
    return address.startswith(("mongodb://", "mongodb+srv://"))


def check_address(address: str) -> None:
    """Refuse to start the bot with the address of the old database."""
    if names_mongodb(address):
        raise NotReady(
            "database.uri in the configuration still names MongoDB, but this version keeps the history in PostgreSQL. Move the "
            "history first. This command explains how: docker compose run --rm --no-deps whaleyeah python -m "
            "whaleyeah.legacy.history --help. Then set database.uri to the address of PostgreSQL, such as "
            "postgresql://whaleyeah@whaleyeah-postgres/whaleyeah. Nothing has changed so far: the version of the bot that ran "
            "before still works with this configuration."
        )


async def check_status(database: Database) -> None:
    """Raise NotReady if the bot may not start with this history."""
    async with _locked(database) as connection:
        await _check(connection)


async def begin_use(database: Database) -> None:
    """Remember that the bot uses the history from now on. Raise NotReady if a tool has forbidden that since the first check."""
    async with _locked(database) as connection:
        status = await _check(connection)
        if status is Status.NONE and await _is_empty(connection):
            logger.warning("The history is empty. Older messages can be added with: python -m whaleyeah import-history")
        if status is not Status.IN_USE:
            await _write(connection, Status.IN_USE)


@asynccontextmanager
async def only_tool(database: Database) -> AsyncGenerator[AsyncConnection]:
    """Keep other tools out while the block runs, however long that takes, but not the bot.

    The lock belongs to the connection that the block gets. If it breaks, another tool can begin, which nobody notices
    before the connection is used again.
    """
    async with database.connection(limit=math.inf) as connection:
        cursor = await connection.execute("SELECT pg_try_advisory_xact_lock(%s)", [TOOL_LOCK_KEY])
        if await cursor.fetchone() != (True,):
            raise NotReady("Another tool is working with the history. Wait until it has finished.")
        yield connection


async def begin_copy(database: Database) -> bool:
    """Withdraw the permission to start and empty the tables, unless the bot has used them. Return whether they are empty."""
    async with _locked(database) as connection:
        status, _ = await _read(connection)
        if status is not Status.IN_USE:
            await _write(connection, Status.UNVERIFIED)
            await connection.execute("TRUNCATE messages, message_originals")
        await connection.execute(SET_START_OF_COPY)
        return status is not Status.IN_USE


async def withdraw_permission(database: Database) -> None:
    """Keep the bot from starting until the history has been verified again: before an import, and before a new final check."""
    async with _locked(database) as connection:
        status, _ = await _read(connection)
        if status is Status.READY:
            await _write(connection, Status.UNVERIFIED)


async def permit_start(database: Database, tool: AsyncConnection) -> None:
    """Let the bot start, because the history matches its sources. ``tool`` is the connection from ``only_tool``.

    If that one still works, no copy has begun since, and none can begin before the permission is written: it needs both locks.
    """
    async with _locked(database) as connection:
        await tool.execute("SELECT")
        status, _ = await _read(connection)
        if status is not Status.IN_USE:
            await _write(connection, Status.READY)


async def read_status(database: Database) -> tuple[Status, datetime | None]:
    """Return the status, and when the last copy began."""
    async with _locked(database) as connection:
        status, _ = await _read(connection)
        row = await (await connection.execute(GET_START_OF_COPY)).fetchone()
        return status, row[0] if row else None


@asynccontextmanager
async def _locked(database: Database) -> AsyncGenerator[AsyncConnection]:
    """One transaction under the lock."""
    async with database.lock() as connection, asyncio.timeout(DEFAULT_LIMIT), connection.transaction():
        yield connection


async def _check(connection: AsyncConnection) -> Status:
    """Return the status if the bot may start with it. Otherwise raise NotReady."""
    status, is_recent = await _read(connection)
    if status is Status.UNVERIFIED:
        raise NotReady(
            "The history in PostgreSQL has not been verified since the last copy or import, so messages may be missing. "
            'Finish the move with "python -m whaleyeah.legacy.history verify --final", and start the bot within an hour '
            "after that has succeeded. To go on with MongoDB instead, start the old version with its old configuration."
        )
    if status is Status.READY and not is_recent:
        raise NotReady(
            "The history was verified more than an hour ago. If the old bot has run since, its messages are missing here. "
            "Stop it, export the chat again, repeat the copy, the import and the verification, and start this version "
            "within an hour after that."
        )
    return status


async def _read(connection: AsyncConnection) -> tuple[Status, bool]:
    """Return the status, and whether it was set less than an hour ago, by the clock of the database."""
    row = await (await connection.execute(GET_STATUS)).fetchone()
    return (Status(row[0]), row[1]) if row else (Status.NONE, False)


async def _write(connection: AsyncConnection, status: Status) -> None:
    await connection.execute(SET_STATUS, [status.value])


async def _is_empty(connection: AsyncConnection) -> bool:
    return await (await connection.execute("SELECT FROM messages LIMIT 1")).fetchone() is None


GET_STATUS = """
SELECT value->>'name', now() - (value->>'since')::timestamptz < interval '1 hour'
FROM feature_state
WHERE feature = 'history' AND key = 'status'
"""

SET_STATUS = """
INSERT INTO feature_state (feature, key, value)
VALUES ('history', 'status', jsonb_build_object('name', %s::text, 'since', now()))
ON CONFLICT (feature, key) DO UPDATE SET value = excluded.value
"""

GET_START_OF_COPY = """
SELECT (value->>'since')::timestamptz
FROM feature_state
WHERE feature = 'history' AND key = 'last copy'
"""

SET_START_OF_COPY = """
INSERT INTO feature_state (feature, key, value)
VALUES ('history', 'last copy', jsonb_build_object('since', now()))
ON CONFLICT (feature, key) DO UPDATE SET value = excluded.value
"""
