"""The chat history in PostgreSQL: saving messages and searching them. All SQL of the history is here."""

from collections import Counter
from collections.abc import AsyncGenerator, Awaitable, Callable, Collection, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from functools import partial
import math
import re
from typing import Any, Literal

from psycopg import AsyncConnection
from psycopg.rows import class_row, scalar_row

from whaleyeah.features.history.rules import NearCondition, first_search, second_search
from whaleyeah.storage.database import Database


PAGE = 20
NEWEST = 5000  # so many messages are searched without the index
MOST_COUNTED = 1001  # one more than the number that is shown, to tell "1000" from "more than 1000"
SEARCH_LIMIT = 5  # seconds, for the first and the second search together
VACUUM_LIMIT = 3600

type Kind = Literal["text", "photo", "video", "animation", "audio", "voice", "document", "other"]
# What saving a version did: the message is new, its text or kind has changed, a higher version has the same text, or the
# stored version stays.
type Outcome = Literal["new", "changed", "same", "kept"]


@dataclass(frozen=True, slots=True, kw_only=True)
class Version:
    """A message as it was sent, or as it was after an edit."""

    chat_id: int
    message_id: int
    sender_id: int
    sender_name: str
    sent_at: datetime
    edited_at: datetime | None
    recorded: bool  # the bot saw this version; otherwise it comes from an export
    revision: int  # update id of a recorded version, number of the import of an imported one
    kind: Kind
    text: str  # empty if an edit left nothing to search
    original: str | None = None  # the JSON that Telegram sent; saved only for a recorded version


@dataclass(frozen=True, slots=True, kw_only=True)
class Message:
    """A message that a search found."""

    chat_id: int
    message_id: int
    sender_name: str
    sent_at: datetime
    kind: Kind
    text: str


@dataclass(frozen=True, slots=True, kw_only=True)
class Position:
    """The place of a message in the results, which go from new to old."""

    sent_at: datetime
    chat_id: int
    message_id: int


type Save = Callable[[Iterable[Version]], Awaitable[Counter[Outcome]]]


@dataclass(frozen=True, slots=True, kw_only=True)
class Page:
    messages: list[Message]
    total: int | None = None  # of all pages, counted up to MOST_COUNTED; only the first page has it
    nearest: bool = False  # no message matches the query, and these come closest
    next: Position | None = None  # where the next page starts, unless this is the last one


class HistoryStore:
    def __init__(self, database: Database) -> None:
        self._database = database

    async def save(self, versions: Iterable[Version]) -> Counter[Outcome]:
        """Save one or many versions of messages in one transaction. Return how many of them had which outcome.

        Of several versions of a message the one with the later edit stays, and any edit wins over none. If this does not
        decide, a recorded version wins over an imported one, and then the higher revision wins. The original is that
        of the recorded version that wins by the same rule, even if an imported one has a later text. So text and original
        do not depend on the order in which the versions are saved.

        The name can depend on it. It is stored with the first version, and after that only a recorded version that replaces
        the stored one changes it.

        Save at most about 1,000 versions at a time. All of them share the time limit of Database.connection(), and the
        event loop stands still while they are prepared, for tens of milliseconds if there are thousands of long texts.
        """
        async with self._database.connection() as connection:
            return await _save(connection, versions)

    @asynccontextmanager
    async def replacing_early_messages(
        self, chat_id: int,
    ) -> AsyncGenerator[tuple[int, Save]]:
        """Replace the messages of a chat from before it became a supergroup, which have negative ids.

        The block gets the number of old messages and a function that saves like ``save``. Everything is one transaction,
        however long it takes: if the block fails, the old messages stay.
        """
        async with self._database.connection(limit=math.inf) as connection:
            deleted = await connection.execute("DELETE FROM messages WHERE chat_id = %s AND message_id < 0", [chat_id])
            yield deleted.rowcount, partial(_save, connection)

    async def vacuum(self) -> None:
        """After many changes, give PostgreSQL the statistics by which it finds fast ways to search."""
        async with self._database.connection(VACUUM_LIMIT) as connection:
            await connection.set_autocommit(True)  # VACUUM is not possible in a transaction
            try:
                await connection.execute("VACUUM (ANALYZE) messages, message_originals")
            finally:
                await connection.set_autocommit(False)

    async def next_import(self) -> int:
        """The number for a new import, higher than all before."""
        async with self._database.connection() as connection:
            [number] = await _fetch(connection, scalar_row, "SELECT nextval('import_number')")
            return number

    async def search(self, chats: Collection[int], query: str, after: Position | None = None) -> Page:
        """Find messages in these chats, the newest first. `after` is what the page before names as `next`.

        If the first page is empty, it shows the messages that come closest instead. Raises TimeoutError after
        SEARCH_LIMIT seconds, or psycopg's OperationalError if there is no connection to the database.
        """
        async with self._database.connection(SEARCH_LIMIT) as connection:
            # The first one is in case the server is not told that nobody waits any more. The second one is for the time
            # after an import: until PostgreSQL has new statistics, it would sort a whole chat to find the newest messages.
            await connection.execute(f"SET LOCAL statement_timeout = '{SEARCH_LIMIT}s'; SET LOCAL enable_sort = off")
            words = await _fetch(connection, scalar_row, SPELL, {"words": clean(query).split()})
            wanted = first_search(words)
            if wanted is None:
                return Page(messages=[])

            parameters = {
                "chats": list(set(chats)), "keys": wanted.keys, "patterns": wanted.patterns,
                "sent_at": after.sent_at if after else "infinity",
                "chat_id": after.chat_id if after else 0,
                "message_id": after.message_id if after else 0,
            }
            found = class_row(Message)
            messages = await _fetch(connection, found, FIND_AMONG_THE_NEWEST, parameters)
            if len(messages) < PAGE:
                messages = await _fetch(connection, found, FIND_WITH_THE_INDEX, parameters)
            if len(messages) == PAGE:
                last = messages[-1]
                following = Position(sent_at=last.sent_at, chat_id=last.chat_id, message_id=last.message_id)
                total = None if after else (await _fetch(connection, scalar_row, COUNT, parameters))[0]
                return Page(messages=messages, total=total, next=following)
            if messages or after:
                return Page(messages=messages, total=None if after else len(messages))

            conditions = second_search(words)
            if conditions:
                messages = await _fetch(connection, found, *find_nearest(conditions, parameters["chats"]))
            return Page(messages=messages, total=len(messages), nearest=bool(messages))


def clean(text: str) -> str:
    """Remove what PostgreSQL does not accept: NUL characters and unpaired surrogates."""
    return re.sub("[\0\ud800-\udfff]", "", text)


async def _save(connection: AsyncConnection, versions: Iterable[Version]) -> Counter[Outcome]:
    # In the same order everywhere, so that two batches cannot wait for each other.
    versions = sorted(versions, key=lambda version: (version.chat_id, version.message_id))
    outcomes: Counter[Outcome] = Counter()
    # The transaction inside that of the connection allows to go on after an error.
    async with connection.transaction(), connection.cursor(row_factory=scalar_row) as cursor:
        await cursor.executemany(SAVE_MESSAGE, [
            (
                version.chat_id, version.message_id, version.sender_id, clean(version.sender_name), version.sent_at,
                version.edited_at, version.recorded, version.revision, version.kind, clean(version.text),
            )
            for version in versions
        ], returning=True)
        async for result in cursor.results():
            outcomes.update(await result.fetchall())
        await cursor.executemany(SAVE_ORIGINAL, [
            (version.chat_id, version.message_id, version.edited_at, version.revision, version.original)
            for version in versions if version.recorded and version.original is not None
        ])
    outcomes["kept"] = len(versions) - outcomes.total()
    return outcomes


async def _fetch(
    connection: AsyncConnection, row_factory: Any, query: str, parameters: dict[str, Any] | None = None,
) -> list[Any]:
    async with connection.cursor(row_factory=row_factory) as cursor:
        # Not prepared, because the best plan depends on how common the keys are.
        await cursor.execute(query, parameters, prepare=False)
        return await cursor.fetchall()


SAVE_MESSAGE = """
INSERT INTO messages AS m (chat_id, message_id, sender_id, sender_name, sent_at, edited_at, recorded, revision, kind, text)
VALUES (%s, %s, %s, %s, %s, coalesce(%s, '-infinity'::timestamptz), %s, %s, %s, %s)
ON CONFLICT (chat_id, message_id) DO UPDATE
SET sender_name = CASE WHEN excluded.recorded THEN excluded.sender_name ELSE m.sender_name END,
    edited_at   = excluded.edited_at,
    recorded    = excluded.recorded,
    revision    = excluded.revision,
    kind        = excluded.kind,
    text        = excluded.text
WHERE (excluded.edited_at, excluded.recorded, excluded.revision) > (m.edited_at, m.recorded, m.revision)
RETURNING CASE
    WHEN old.message_id IS NULL THEN 'new'
    WHEN (old.kind, old.text) = (new.kind, new.text) THEN 'same'
    ELSE 'changed'
END
"""

SAVE_ORIGINAL = """
INSERT INTO message_originals AS o (chat_id, message_id, edited_at, revision, data)
VALUES (%s, %s, coalesce(%s, '-infinity'::timestamptz), %s, %s)
ON CONFLICT (chat_id, message_id) DO UPDATE
SET edited_at = excluded.edited_at,
    revision  = excluded.revision,
    data      = excluded.data
WHERE (excluded.edited_at, excluded.revision) > (o.edited_at, o.revision)
"""

SPELL = "SELECT search_text(word) FROM unnest(%(words)s::text[]) WITH ORDINALITY AS words (word, place) ORDER BY place"

# A search first looks at the newest messages one by one. That finds a page of any common word at once, while the index
# would have to deliver all messages with it before they can be sorted.
FIND_AMONG_THE_NEWEST = f"""
SELECT chat_id, message_id, sender_name, sent_at, kind, text
FROM (
    SELECT m.*
    FROM unnest(%(chats)s::bigint[]) AS chat (id)
    CROSS JOIN LATERAL (
        SELECT *
        FROM messages
        WHERE chat_id = chat.id
          AND sent_at <= %(sent_at)s::timestamptz  -- lets the index messages_newest start at the right place
          AND (sent_at, chat_id, message_id) < (%(sent_at)s::timestamptz, %(chat_id)s, %(message_id)s)
        ORDER BY sent_at DESC, message_id DESC
        LIMIT {NEWEST}
    ) AS m
    ORDER BY sent_at DESC, chat_id DESC, message_id DESC
    LIMIT {NEWEST}
) AS newest
WHERE spelling ~ ALL (%(patterns)s::text[])
ORDER BY sent_at DESC, chat_id DESC, message_id DESC
LIMIT {PAGE}
"""

# The keys are what the index messages_search knows; the patterns decide. MATERIALIZED keeps the sorting and the limit
# out of the plan for the inner part. Otherwise PostgreSQL may prefer to read the messages from new to old and compute
# the keys of each one, which takes minutes if the word was only common long ago. For the same reason all searches with
# keys say chat_id + 0: this keeps them away from the other indexes, which would deliver the whole chat.
FIND_WITH_THE_INDEX = f"""
WITH matches AS MATERIALIZED (
    SELECT chat_id, message_id, sender_name, sent_at, kind, text
    FROM messages
    WHERE search_keys(text) @> %(keys)s::text[]
      AND chat_id + 0 = ANY (%(chats)s::bigint[])
      AND (sent_at, chat_id, message_id) < (%(sent_at)s::timestamptz, %(chat_id)s, %(message_id)s)
      AND spelling ~ ALL (%(patterns)s::text[])
)
SELECT *
FROM matches
ORDER BY sent_at DESC, chat_id DESC, message_id DESC
LIMIT {PAGE}
"""

COUNT = f"""
SELECT count(*)
FROM (
    SELECT
    FROM messages
    WHERE search_keys(text) @> %(keys)s::text[]
      AND chat_id + 0 = ANY (%(chats)s::bigint[])
      AND spelling ~ ALL (%(patterns)s::text[])
    LIMIT {MOST_COUNTED}
) AS matches
"""


def find_nearest(conditions: list[NearCondition], chats: list[int]) -> tuple[str, dict[str, Any]]:
    """The query for the messages that fulfil the most conditions, and of these the ones with the fewest mistakes.

    It looks for each condition on its own and then counts how often it met each message. So a message is only compared
    with the conditions whose keys it has.
    """
    parameters: dict[str, Any] = {"chats": chats}
    parts = []
    for number, condition in enumerate(conditions):
        parameters |= {f"exact_{number}": condition.exact, f"near_{number}": condition.near}
        parameters |= {f"keys_{number}_{index}": list(keys) for index, keys in enumerate(condition.keys)}
        has_keys = " OR ".join(
            f"search_keys(text) @> %(keys_{number}_{index})s::text[]" for index in range(len(condition.keys))
        )
        parts.append(f"""
    SELECT chat_id, message_id, sent_at, spelling ~ %(exact_{number})s AS exact
    FROM messages
    WHERE ({has_keys})
      AND chat_id + 0 = ANY (%(chats)s::bigint[])
      AND spelling ~ %(near_{number})s
""")
    return f"""
WITH met AS ({"    UNION ALL".join(parts)}),
counted AS (
    SELECT chat_id, message_id, sent_at, count(*) AS fulfilled, count(*) FILTER (WHERE exact) AS without_mistake
    FROM met
    GROUP BY chat_id, message_id, sent_at
),
nearest AS (
    SELECT chat_id, message_id
    FROM counted
    WHERE (fulfilled, without_mistake) = (
        SELECT fulfilled, without_mistake FROM counted ORDER BY fulfilled DESC, without_mistake DESC LIMIT 1
    )
    ORDER BY sent_at DESC, chat_id DESC, message_id DESC
    LIMIT {PAGE}
)
SELECT chat_id, message_id, sender_name, sent_at, kind, text
FROM nearest
JOIN messages USING (chat_id, message_id)
ORDER BY sent_at DESC, chat_id DESC, message_id DESC
""", parameters
