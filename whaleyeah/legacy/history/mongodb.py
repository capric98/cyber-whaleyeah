"""Reads the old history in MongoDB.

No tool may ever change it. So this is the only module that uses PyMongo, and what it gives away can only read.
"""

from collections.abc import AsyncGenerator, AsyncIterator, Collection, Sequence
from contextlib import asynccontextmanager
from typing import Any

from pymongo import AsyncMongoClient
from pymongo.errors import ConfigurationError, ConnectionFailure, PyMongoError

from ...storage.status import names_mongodb
from ...tool import Problem


CONNECT_LIMIT = 10  # seconds
ANSWER_LIMIT = 600  # seconds, because MongoDB has to read the whole collection to count it
BATCH = 1000


class OldHistory:
    """The collection with one document for each recorded or imported message."""

    def __init__(self, client: AsyncMongoClient, name: str) -> None:
        self.__collection = client.get_database(name).get_collection("history")

    async def count(self) -> int:
        return await self.__collection.count_documents({})

    async def batches(self, *, newest_first: bool) -> AsyncIterator[list[dict[str, Any]]]:
        """Read all documents by their ids, which grow with the time. Those that are added meanwhile come only at the end."""
        # The words for the present search are large, and only that search needs them.
        async with self.__collection.find({}, {"tokens": False}, sort=[("_id", -1 if newest_first else 1)]) as cursor:
            while documents := await cursor.to_list(BATCH):
                yield documents

    async def search(self, chats: Collection[int], words: Sequence[str], number: int) -> tuple[int, list[dict[str, Any]]]:
        """Search as the old bot does. Return how many documents have all these words, and the newest of them."""
        query = {
            "$or": [
                *[{"chat": chat} for chat in chats],
                # The old script stored a part of the id, which can also be that of a user. Only its chat type is certain.
                *[{"chat": -(10**12) - chat, "json": {"$regex": '"type": "message"'}} for chat in chats],
            ],
            "tokens": {"$all": list(words)},
        }
        count = await self.__collection.count_documents(query)
        async with self.__collection.find(query, {"tokens": False}, sort=[("date", -1)], limit=number) as cursor:
            return count, await cursor.to_list(number)


@asynccontextmanager
async def old_history(address: str, name: str) -> AsyncGenerator[OldHistory]:
    """Open the collection in the database with this name, and refuse an empty one."""
    if not names_mongodb(address):
        raise Problem("Name the MongoDB database with --from, such as --from mongodb://whaleyeah-mongodb:27017.")
    try:
        client = AsyncMongoClient(address, serverSelectionTimeoutMS=1000 * CONNECT_LIMIT, socketTimeoutMS=1000 * ANSWER_LIMIT)
    except (ConfigurationError, ValueError):  # Its text may quote a part of the password.
        raise Problem("PyMongo does not accept the address of the MongoDB database.") from None
    try:
        async with client:
            history = OldHistory(client, name)
            if not await history.count():
                raise Problem(f"MongoDB has no messages in the database {name}. Is database.db_name in the configuration right?")
            yield history
    except ConnectionFailure as error:
        raise Problem(f"The connection to MongoDB failed: {error}") from None
    except PyMongoError as error:  # Its text may quote what was read.
        raise Problem(f"MongoDB reports {type(error).__name__} {getattr(error, "code", None) or ""}".rstrip()) from None
