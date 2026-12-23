"""A MongoDB in memory. It delivers documents as PyMongo's AsyncMongoClient does, and knows nothing that could write."""

import itertools
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import bson
from pymongo import AsyncMongoClient
from pymongo.asynchronous.cursor import AsyncCursor

from fake_telegram import MEMBER, message
from whaleyeah.legacy.history import mongodb


ADDRESS = "mongodb://bot:hunter2@whaleyeah-mongodb:27017"


def recorded(text=None, *, update_id, kind="message", sender=MEMBER, **fields):
    """Return a document as the old bot stored it."""
    sent = message(text, sender=sender, **fields)
    return document_of({"update_id": update_id, kind: sent}, sent)


def document_of(content, sent):
    return {
        "from": sent["from"]["id"], "chat": sent["chat"]["id"], "mid": sent["message_id"],
        "text": sent.get("text") or sent.get("caption"), "date": datetime.fromtimestamp(sent["date"], UTC), "json": json.dumps(content),
        "tokens": ["not", "needed"],
    }


def old_import(message_id, text, *, chat_id=1145141919, sender_id=43):
    """Return a document as the old import script stored it."""
    sent = {
        "message_id": message_id, "date": 1577836800, "chat": {"id": chat_id, "type": "message"}, "text": text,
        "from": {"id": sender_id, "is_bot": False, "first_name": "Member"},
    }
    return document_of({"update_id": message_id, "message": sent}, sent)


def examples():
    """One document of every shape that a past version has written, with the commit and what should become of it."""
    examples = json.loads(Path(__file__).with_name("documents.json").read_text())
    for example in examples:
        example["document"]["date"] = datetime.fromisoformat(example["document"]["date"])
    return examples


def matches(document, query):
    """Evaluate just the operators that the tools use."""
    for field, condition in query.items():
        match field, condition:
            case "$or", [*alternatives]:
                matched = any(matches(document, alternative) for alternative in alternatives)
            case "$and", [*parts]:
                matched = all(matches(document, part) for part in parts)
            case _, {"$all": values, **rest} if not rest:
                matched = all(value in document[field] for value in values)
            case _, {"$regex": pattern, **rest} if not rest:
                matched = re.search(pattern, document[field]) is not None
            case _, int():
                matched = document[field] == condition
            case _:
                raise NotImplementedError(f"{field}: {condition}")
        if not matched:
            return False
    return True


class FakeMongoDB:
    """Install it with `with mongodb.installed():`."""

    def __init__(self):
        self.collections = {}
        self.clock = datetime(2026, 1, 1, tzinfo=UTC)  # when documents are inserted, which their ids tell
        self.counter = itertools.count(1)
        self.queries = []  # of all calls of find()
        self.error = None  # raised by the next request
        self.on_batch = lambda: None  # called before each batch

    def insert(self, *documents, name="whaleyeah"):
        for document in documents:
            # Numbers and times come back as they do from a server.
            stored = bson.decode(bson.encode({"_id": self.next_id(), **document}))
            self.collections.setdefault(name, []).append(stored)

    def next_id(self):
        return bson.ObjectId(int(self.clock.timestamp()).to_bytes(4) + next(self.counter).to_bytes(8))

    @property
    def documents(self):
        return self.collections.setdefault("whaleyeah", [])

    def installed(self):
        return patch.object(mongodb, "AsyncMongoClient", self._connect)

    def _connect(self, address, **options):
        self.real_client = AsyncMongoClient(address, **options)  # checks both, but does not connect yet
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        pass

    def get_database(self, name):
        return _Database(self, name)


class _Database:
    def __init__(self, server, name):
        self.server, self.name = server, name

    def get_collection(self, collection):
        assert collection == "history"
        real = self.server.real_client.get_database(self.name).get_collection(collection)
        return _Collection(self.server, real, self.server.collections.get(self.name, []))


class _Collection:
    def __init__(self, server, real, documents):
        self.server, self.real, self.documents = server, real, documents

    async def count_documents(self, query):
        self.server_answers()
        return sum(matches(document, query) for document in self.documents)

    def find(self, *arguments, **options):
        AsyncCursor(self.real, *arguments, **options)  # checks the arguments
        self.server.queries.append(arguments[0])
        return _Cursor(self, *arguments, **options)

    def server_answers(self):
        if error := self.server.error:
            self.server.error = None
            raise error


class _Cursor:
    """Goes through an index: it sees what is added behind its place meanwhile, but not what is added before it."""

    def __init__(self, collection, query, projection, *, sort, limit=None):
        self.collection, self.query = collection, query
        self.left_out = [field for field, wanted in projection.items() if not wanted]
        [(self.key, self.direction)] = sort
        self.place = None
        self.limit = limit

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        pass

    async def to_list(self, length):
        self.collection.server.on_batch()
        self.collection.server_answers()
        found = sorted(
            [document for document in self.collection.documents if self.is_ahead(document) and matches(document, self.query)],
            key=lambda document: document[self.key], reverse=self.direction == -1,
        )[:length if self.limit is None else min(length, self.limit)]
        if found:
            self.place = found[-1][self.key]
        return [{field: value for field, value in document.items() if field not in self.left_out} for document in found]

    def is_ahead(self, document):
        if self.place is None:
            return True
        return document[self.key] < self.place if self.direction == -1 else document[self.key] > self.place
