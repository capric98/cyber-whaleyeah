"""A MongoDB collection in memory instead of a server."""

import re


def matches(document, query):
    """Evaluate just the operators the bot uses."""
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


class FakeCursor:
    def __init__(self, documents):
        self.documents = documents

    def sort(self, field, direction):
        self.documents.sort(key=lambda document: document[field], reverse=direction == -1)
        return self

    def skip(self, count):
        del self.documents[:count]
        return self

    async def next(self):
        return self.documents.pop(0)


class FakeHistory:
    def __init__(self):
        self.documents = []
        self.indexes = []

    async def create_index(self, keys, **options):
        self.indexes.append(keys)

    async def insert_one(self, document):
        self.documents.append(document)

    async def find_one_and_replace(self, query, document):
        for index, stored in enumerate(self.documents):
            if matches(stored, query):
                self.documents[index] = document
                return stored

    def find(self, query):
        return FakeCursor([document for document in self.documents if matches(document, query)])

    async def count_documents(self, query):
        return len(self.find(query).documents)
