"""Small values that features keep across restarts, in the table ``feature_state``."""

import logging
from collections.abc import Mapping
from typing import Any

from psycopg.types.json import Jsonb

from .database import Database, describe


logger = logging.getLogger(__name__)

LIMIT = 10  # seconds


class State:
    """The values of one feature, each with a key. They tell, for example, what it has announced last, and where.

    Sending a message and saving that it was sent cannot be one step. Send first, and save right after that. Then a
    message comes twice if the bot is killed before the value is saved, or if it still cannot be saved when the bot
    stops. The other way round, it would be lost if the bot is killed or Telegram refuses it, and nobody would notice.
    An ordinary stop does no harm, because it waits for the jobs that run. After them, call close().
    """

    def __init__(self, database: Database, feature: str) -> None:
        self._database = database
        self._feature = feature
        self._unsaved: dict[str, Any] = {}

    async def load(self) -> dict[str, Any]:
        """Return all values by their keys. Raise an error if the database is away."""
        values = await self._read()
        if unsaved := self._unsaved.copy():
            await self.save(unsaved)
        return {key: value for key, value in {**values, **unsaved}.items() if value is not None}

    async def save(self, values: Mapping[str, Any]) -> None:
        """Save some values, and remove those that are None. An error is only logged.

        load() returns what could not be saved all the same, and tries to save it again, as close() does. So a feature
        does not repeat itself while the database is away or full.
        """
        if not values:
            return
        try:
            await self._write(values)
        except Exception as error:
            self._unsaved.update(values)
            logger.warning(f"{self._feature}: could not save {", ".join(values)}: {describe(error)}")
        else:
            for key in values:
                self._unsaved.pop(key, None)

    async def close(self) -> None:
        """Try once more to save what could not be saved. Afterwards it is lost."""
        await self.save(self._unsaved.copy())

    async def _read(self) -> dict[str, Any]:
        async with self._database.connection(LIMIT) as connection:
            return dict(await (await connection.execute(LOAD, [self._feature])).fetchall())

    async def _write(self, values: Mapping[str, Any]) -> None:
        removed = [key for key, value in values.items() if value is None]
        kept = {key: value for key, value in values.items() if value is not None}
        async with self._database.connection(LIMIT) as connection:
            await connection.execute(REMOVE, [self._feature, removed])
            await connection.execute(SAVE, [self._feature, Jsonb(kept)])


LOAD = "SELECT key, value FROM feature_state WHERE feature = %s"

REMOVE = "DELETE FROM feature_state WHERE feature = %s AND key = ANY(%s)"

SAVE = """
INSERT INTO feature_state (feature, key, value)
SELECT %s, key, value FROM jsonb_each(%s)
ON CONFLICT (feature, key) DO UPDATE SET value = excluded.value
"""
