"""Reads the tables for the check. This is SQL of its own, because the check must not believe the store."""

import math
from collections.abc import AsyncGenerator, AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import Any, NamedTuple

from psycopg import AsyncConnection

from ...features.history.rules import first_search
from ...storage.database import Database
from .expectation import State


BATCH = 5000


class Row(NamedTuple):
    chat: int
    id: int
    state: State


class Full(NamedTuple):
    """A message with the original from which it should have been made."""

    chat: int
    id: int
    edited: float
    recorded: bool
    revision: int
    sent: float
    sender: int
    kind: str
    name: str
    text: str
    original_edited: float
    original_revision: int
    original: str


class Tables:
    """The tables as they are at one moment."""

    def __init__(self, connection: AsyncConnection) -> None:
        self._connection = connection

    async def rows(self) -> AsyncIterator[list[Row]]:
        async with self._connection.cursor("rows") as cursor:
            await cursor.execute(READ_ROWS, binary=True)
            while rows := await cursor.fetchmany(BATCH):
                yield [Row(chat, message_id, State(*state)) for chat, message_id, *state in rows]

    async def full(self, chat: int, ids: Sequence[int]) -> list[Full]:
        """Return the messages with these ids that have an original."""
        cursor = await self._connection.execute(READ_FULL, [chat, list(ids)])
        return [Full(*row) for row in await cursor.fetchall()]

    async def existing(self, chat: int, ids: Sequence[int]) -> list[int]:
        cursor = await self._connection.execute("SELECT message_id FROM messages WHERE chat_id = %s AND message_id = ANY (%s)", [chat, list(ids)])
        return [message_id for message_id, in await cursor.fetchall()]

    async def has_index(self) -> bool:
        return (await self._one(HAS_INDEX))[0]

    async def sample_texts(self, number: int) -> list[str]:
        cursor = await self._connection.execute(SAMPLE, [number])
        return [text for text, in await cursor.fetchall()]

    async def search(self, words: Sequence[str]) -> tuple[Any, Any] | None:
        """Search with and without the condition for the index. Return for both how many messages there are, and a digest."""
        wanted = first_search(words)
        if wanted is None:
            return None
        parameters = {"keys": wanted.keys, "patterns": wanted.patterns}
        # The index in question knows only one kind of scan. Without the others PostgreSQL has to use it.
        await self._connection.execute(OTHER_SCANS.format("off"))
        with_index = await self._one(f"{COUNT_FOUND} WHERE search_keys(text) @> %(keys)s AND {MATCHES}", parameters)
        await self._connection.execute(OTHER_SCANS.format("on"))
        return with_index, await self._one(f"{COUNT_FOUND} WHERE {MATCHES}", parameters)

    async def _one(self, query: str, parameters: Any = None) -> Any:
        return await (await self._connection.execute(query, parameters, prepare=False)).fetchone()


@asynccontextmanager
async def tables_at_one_moment(database: Database) -> AsyncGenerator[Tables]:
    async with database.connection(limit=math.inf) as connection:
        await connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        await connection.execute("SET LOCAL statement_timeout = '10min'")
        yield Tables(connection)


# An export does not tell the number of its import. But the last import has the highest one, so 0 means that one here, and a
# negative number one before. This needs a row from the last import, such as a message that is older than the bot.
READ_ROWS = """
SELECT chat_id, message_id, extract(epoch FROM m.edited_at)::float8, m.recorded,
       CASE WHEN m.recorded THEN m.revision ELSE m.revision - last_import.revision END,
       extract(epoch FROM m.sent_at)::float8, m.sender_id, m.kind, decode(md5(m.sender_name), 'hex'), decode(md5(m.text), 'hex'),
       coalesce(extract(epoch FROM o.edited_at)::float8, '-inf'), coalesce(o.revision, -1),
       coalesce(decode(md5(o.data::text), 'hex'), '')
FROM messages AS m
LEFT JOIN message_originals AS o USING (chat_id, message_id)
LEFT JOIN (
    SELECT chat_id, max(revision) AS revision FROM messages WHERE NOT recorded GROUP BY chat_id
) AS last_import USING (chat_id)
"""

READ_FULL = """
SELECT chat_id, message_id, extract(epoch FROM m.edited_at)::float8, m.recorded, m.revision,
       extract(epoch FROM m.sent_at)::float8, m.sender_id, m.kind, m.sender_name, m.text,
       extract(epoch FROM o.edited_at)::float8, o.revision, o.data::text
FROM messages AS m
JOIN message_originals AS o USING (chat_id, message_id)
WHERE chat_id = %s AND message_id = ANY (%s)
"""

HAS_INDEX = """
SELECT count(*) = 1
FROM pg_index
WHERE indexrelid = to_regclass('messages_search') AND indrelid = 'messages'::regclass AND indisvalid AND indisready
"""

SAMPLE = "SELECT spelling FROM messages WHERE text <> '' ORDER BY random() LIMIT %s"

OTHER_SCANS = "SET LOCAL enable_seqscan = {0}; SET LOCAL enable_indexscan = {0}; SET LOCAL enable_indexonlyscan = {0}"
COUNT_FOUND = "SELECT count(*), md5(string_agg(chat_id || ' ' || message_id, ',' ORDER BY chat_id, message_id)) FROM messages"
MATCHES = "spelling ~ ALL (%(patterns)s)"
