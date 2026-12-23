"""A MongoDB in memory. It delivers documents as PyMongo's AsyncMongoClient does, and knows nothing that could write."""

import json
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import bson
from pymongo import AsyncMongoClient
from pymongo.asynchronous.cursor import AsyncCursor

from fake_database import matches
from fake_telegram import message
from whaleyeah.legacy.history import mongodb


ADDRESS = "mongodb://bot:hunter2@whaleyeah-mongodb:27017"


def recorded(text=None, *, update_id, kind="message", **fields):
    """Return a document as the present recorder stores it."""
    sent = message(text, **fields)
    return document_of({"update_id": update_id, kind: sent}, sent)


def document_of(content, sent):
    return {
        "from": sent["from"]["id"], "chat": sent["chat"]["id"], "mid": sent["message_id"],
        "text": sent.get("text") or sent.get("caption"), "date": datetime.fromtimestamp(sent["date"]), "json": json.dumps(content),
        "tokens": ["not", "needed"],
    }


def old_import(message_id, text, *, chat_id=1145141919, sender_id=43):
    """Return a document as recover.py stores it."""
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


class FakeMongoDB:
    """Install it with `with fake_mongodb.installed():`. Documents without an _id get one in the order of their insertion."""

    def __init__(self):
        self.collections = {}
        self.error = None  # raised by the next request
        self.on_batch = lambda: None  # called before each batch

    def insert(self, *documents, name="whaleyeah"):
        for document in documents:
            # Numbers and times come back as they do from a server.
            stored = bson.decode(bson.encode({"_id": bson.ObjectId(), **document}))
            self.collections.setdefault(name, []).append(stored)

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
        return _Cursor(self, *arguments, **options)

    def server_answers(self):
        if error := self.server.error:
            self.server.error = None
            raise error


class _Cursor:
    """Goes through an index: it sees what is added behind its place meanwhile, but not what is added before it."""

    def __init__(self, collection, query, projection, *, sort):
        self.collection, self.query = collection, query
        self.left_out = [field for field, wanted in projection.items() if not wanted]
        [(self.key, self.direction)] = sort
        self.place = None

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
        )[:length]
        if found:
            self.place = found[-1][self.key]
        return [{field: value for field, value in document.items() if field not in self.left_out} for document in found]

    def is_ahead(self, document):
        if self.place is None:
            return True
        return document[self.key] < self.place if self.direction == -1 else document[self.key] > self.place
