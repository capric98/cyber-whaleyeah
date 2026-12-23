"""The conversations behind the answers of an AI command, in PostgreSQL. All SQL for them is here."""

import asyncio
import json
from collections.abc import Sequence

from ...storage.database import Database
from .provider import Json


LIMIT = 5  # seconds; the user waits meanwhile


class ConversationStore:
    """Remembers the newest answers of a command, each with the whole conversation up to it.

    A conversation is a list of turns that ``json.dumps`` accepts. It goes on only for the same command and the same
    service, so what somebody has told one service never reaches another one unnoticed.
    """

    def __init__(self, database: Database, *, commands: Sequence[str], service: str, size: int) -> None:
        """An answer is saved under the first name of the command and found under any, so adding names ends nothing."""
        self._database = database
        self._commands = list(commands)
        self._service = service
        self._size = size

    async def load(self, chat_id: int, message_id: int) -> Sequence[Json] | None:
        """Return the conversation up to the answer in this message, or None if there is none that may go on."""
        if self._size <= 0:
            return None
        async with self._database.connection(LIMIT) as connection:
            # As text, because psycopg would parse the JSON in the event loop.
            cursor = await connection.execute("""
                SELECT items::text FROM ai_memory
                WHERE chat_id = %s AND message_id = %s AND command = ANY(%s) AND provider = %s
            """, [chat_id, message_id, self._commands, self._service])
            row = await cursor.fetchone()
        return await asyncio.to_thread(json.loads, row[0]) if row else None

    async def save(self, chat_id: int, message_id: int, turns: Sequence[Json]) -> None:
        """Remember the conversation up to the answer in this message, and forget the oldest answers beyond the size."""
        items = await asyncio.to_thread(json.dumps, turns)
        async with self._database.connection(LIMIT) as connection:
            if self._size > 0:
                await connection.execute("""
                    INSERT INTO ai_memory (chat_id, message_id, command, provider, items) VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (chat_id, message_id) DO UPDATE
                    SET command = excluded.command, provider = excluded.provider, created_at = excluded.created_at,
                        items = excluded.items
                """, [chat_id, message_id, self._commands[0], self._service, items])
            # The new answer stays in any case, also if the clock was set back. Answers that are saved at the same time do
            # not see each other, so there may be too many until the next one. They leave each other the rows to delete,
            # because two that wait for each other would fail.
            await connection.execute("""
                DELETE FROM ai_memory WHERE (chat_id, message_id) IN (
                    SELECT chat_id, message_id FROM ai_memory
                    WHERE command = ANY(%s) AND (chat_id, message_id) <> (%s, %s)
                    ORDER BY created_at DESC OFFSET %s FOR UPDATE SKIP LOCKED
                )
            """, [self._commands, chat_id, message_id, max(self._size - 1, 0)])
