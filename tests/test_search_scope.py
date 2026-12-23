"""Search recorded and imported messages in a fake history."""

from datetime import UTC, datetime
import re
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from telegram import Chat, InlineQuery, Message, Update, User

from database import recover
from fake_telegram import FakeTelegram
from whaleyeah import iwaku
from whaleyeah.database import init_database, mob


# (Bot API id, id in a Telegram Desktop export)
GROUPS = [
    (-1001145141919, 1145141919),
    (-1001145141919810, 1000145141919810),  # not always "-100" and ten digits
    (-1000000000005, 5),
    (-4012345678, 4012345678),  # basic group
]


def matches(document, query):
    """Evaluate just the operators the search uses."""
    for field, condition in query.items():
        match field, condition:
            case "$or", [*alternatives]:
                matched = any(matches(document, alternative) for alternative in alternatives)
            case "$text", {"$search": words, **rest} if not rest:
                matched = any(word in document["tokens"] for word in words.split())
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


class Cursor:
    def __init__(self, documents):
        self.documents = documents

    def sort(self, field, direction):
        self.documents.sort(key=lambda document: document[field], reverse=direction == -1)
        return self

    async def next(self):
        return self.documents.pop(0)


class History:
    def __init__(self):
        self.documents = []

    async def insert_one(self, document):
        self.documents.append(document)

    def find(self, query):
        return Cursor([document for document in self.documents if matches(document, query)])

    async def count_documents(self, query):
        return len(self.find(query).documents)


class SearchScopeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.telegram = FakeTelegram()
        self.bot = await self.telegram.make_bot()
        self.history = History()
        for patcher in [
            patch.dict(mob.__dict__, {"_history": self.history}),
            patch.object(iwaku, "_has_iwaku_privilege", AsyncMock(return_value=True)),
            patch.object(iwaku, "plugins_from_server", {}),
        ]:
            patcher.start()
            self.addCleanup(patcher.stop)

    async def record(self, message_id, chat_id, user_id, text, kind="message"):
        chat = Chat(chat_id, Chat.PRIVATE if chat_id > 0 else Chat.SUPERGROUP)
        message = Message(message_id, datetime.now(UTC), chat, from_user=User(user_id, "User", False), text=text)
        await iwaku.iwaku_history_handler().callback(Update(message_id, **{kind: message}), SimpleNamespace())

    def import_message(self, message_id, exported_id, user_id, text):
        self.history.documents.append(recover.history_document({
            "id": message_id, "type": "message", "date_unixtime": "1577836800",
            "from": "张三", "from_id": f"user{user_id}", "text": text,
        }, exported_id))

    async def search(self, words):
        self.telegram.calls.clear()
        update = Update(1, inline_query=InlineQuery("1", User(42, "Admin", False), words, ""))
        update.set_bot(self.bot)
        update.inline_query.set_bot(self.bot)
        await iwaku.iwaku_inline_handler().callback(update, SimpleNamespace(bot=self.bot))
        [answer] = self.telegram.sent("answerInlineQuery")
        info, *found = answer["results"]
        return info["title"], {result["title"] for result in found}

    async def test_only_the_configured_group_is_searched(self):
        for group_id, exported_id in GROUPS:
            self.history.documents.clear()
            await self.record(1, group_id, 42, "今天天气很好 in the group")
            self.import_message(2, exported_id, 42, "今天天气很好 imported")
            # The exported id can also be the id of a user, even of a member.
            await self.record(3, group_id, exported_id, "今天天气很好 by that member")
            self.import_message(4, exported_id, exported_id, "今天天气很好 by that member, imported")
            await self.record(5, exported_id, exported_id, "今天天气很好 in a private chat with that user")
            # A connected business account wrote to that user.
            await self.record(
                6, exported_id, 44, '今天天气很好 in a private chat {"type": "message"}', kind="business_message",
            )
            await self.record(7, 43, 43, "今天天气很好 in another private chat")
            await self.record(8, -1009999999999, 42, "今天天气很好 in another group")
            self.assertEqual(len(self.history.documents), 8)

            for use_text_search in [False, True]:
                with (
                    self.subTest(group_id=group_id, use_text_search=use_text_search),
                    patch.dict(mob.__dict__, {"_GROUP_ID": group_id, "_use_text_search": use_text_search}),
                ):
                    info, found = await self.search("天气")
                    self.assertEqual(found, {
                        "今天天气很好 in the group", "今天天气很好 imported",
                        "今天天气很好 by that member", "今天天气很好 by that member, imported",
                    })
                    self.assertIn("Find 4 records", info)

                    info, found = await self.search("private")
                    self.assertEqual(found, set())
                    self.assertIn("Find 0 records", info)


class GroupIdTests(unittest.TestCase):
    def setUp(self):
        for patcher in [
            patch.dict(mob.__dict__),
            patch("whaleyeah.database.AsyncIOMotorClient"),
        ]:
            self.client = patcher.start()
            self.addCleanup(patcher.stop)

    def init(self, group_id):
        init_database({"uri": "mongodb://127.0.0.1", "db_name": "test", "IWAKU_GROUP_ID": group_id})

    def test_numeric_string_becomes_an_integer(self):
        for group_id in [-1001145141919, "-1001145141919"]:
            with self.subTest(group_id=group_id):
                self.init(group_id)
                self.assertIs(type(mob.GROUP_ID), int)
                self.assertEqual(mob.GROUP_ID, -1001145141919)

    def test_anything_else_is_refused(self):
        for group_id in ["@my_group", "", "-1001145141919.0", -1001145141919.5, True, None, [-1001145141919]]:
            with self.subTest(group_id=group_id), self.assertRaisesRegex(ValueError, "IWAKU_GROUP_ID must be a numeric"):
                self.init(group_id)
        self.client.assert_not_called()


if __name__ == "__main__":
    unittest.main()
