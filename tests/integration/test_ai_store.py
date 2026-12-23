"""Check what PostgreSQL remembers of the conversations with AI services."""

import asyncio
from unittest.mock import patch

import psycopg

from integration.postgres import DatabaseTestCase
from whaleyeah.features.ai import store
from whaleyeah.features.ai.store import ConversationStore
from whaleyeah.storage.database import Database


CHAT = -1001145141919


def turns(text):
    return [{"text": text, "files": []}, {"items": [{"role": "assistant", "content": "Hello"}]}]


class StoreTests(DatabaseTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.database = await self.enterAsyncContext(Database(self.uri))
        self.query("TRUNCATE ai_memory")

    def store(self, *commands, service="chat 1", size=10, database=None):
        return ConversationStore(database or self.database, commands=commands or ["ask"], service=service, size=size)

    def remembered(self):
        """The messages with a conversation, from old to new."""
        return [message_id for message_id, in self.query("SELECT message_id FROM ai_memory ORDER BY created_at")]

    async def test_conversation_outlives_the_bot(self):
        conversation = [
            {"text": "看图 \0 \ud83d 👩‍👩‍👧", "files": [{"file_id": "photo", "size": 7}]},
            {"items": [{"type": "model_output", "content": [{"data": "QUJD" * 2**20}], "score": 0.1, "done": True, "x": None}]},
            {"items": [{"id": 9007199254740993}]},  # no float can hold it
        ]
        await self.store().save(CHAT, 7, conversation)
        async with Database(self.uri) as database:
            self.assertEqual(await self.store(database=database).load(CHAT, 7), conversation)

    async def test_other_messages_have_no_conversation(self):
        await self.store().save(CHAT, 7, turns("hi"))
        for chat_id, message_id in [(CHAT, 8), (42, 7)]:
            self.assertIsNone(await self.store().load(chat_id, message_id))

    async def test_only_the_same_command_and_service_continue_a_conversation(self):
        await self.store("ask", "a").save(CHAT, 7, turns("hi"))
        for commands, service, goes_on in [
            (["ask"], "chat 1", True), (["ask", "a", "b"], "chat 1", True), (["b", "ask"], "chat 1", True),
            (["b"], "chat 1", False), (["ask"], "chat 2", False), (["ask"], "responses 1", False),
        ]:
            with self.subTest(commands=commands, service=service):
                self.assertEqual(
                    await self.store(*commands, service=service).load(CHAT, 7), turns("hi") if goes_on else None,
                )

    async def test_answer_that_is_saved_again(self):
        """Another bot in the same private chat may count the messages from the beginning."""
        await self.store("other", service="chat 2").save(42, 7, turns("old"))
        await self.store().save(42, 8, turns("hi"))
        await self.store().save(42, 7, turns("new"))
        self.assertEqual(await self.store().load(42, 7), turns("new"))
        self.assertEqual(self.remembered(), [8, 7])

    async def test_each_command_keeps_its_newest_answers(self):
        await self.store("other").save(CHAT, 1, turns("hi"))
        for message_id in [9, 8, 7, 6]:
            await self.store(size=3).save(CHAT, message_id, turns("hi"))
        self.assertEqual(self.remembered(), [1, 8, 7, 6])
        # Another service does not get a share of its own, and neither does another name.
        await self.store("new", "ask", service="chat 2", size=3).save(CHAT, 5, turns("hi"))
        self.assertEqual(self.remembered(), [1, 7, 6, 5])

    async def test_smaller_size_counts_from_the_next_answer(self):
        for message_id in [1, 2, 3, 4]:
            await self.store().save(CHAT, message_id, turns("hi"))
        self.assertEqual(await self.store(size=2).load(CHAT, 1), turns("hi"))
        await self.store(size=2).save(CHAT, 5, turns("hi"))
        self.assertEqual(self.remembered(), [4, 5])

    async def test_no_memory(self):
        await self.store("other").save(CHAT, 1, turns("hi"))
        for size in [0, -1]:
            with self.subTest(size=size):
                await self.store().save(CHAT, 2, turns("hi"))
                self.assertIsNone(await self.store(size=size).load(CHAT, 2))
                await self.store(size=size).save(CHAT, 3, turns("hi"))
                self.assertEqual(self.remembered(), [1])

    async def test_clock_that_was_set_back(self):
        for message_id in [1, 2]:
            await self.store().save(CHAT, message_id, turns("hi"))
        self.query("UPDATE ai_memory SET created_at = created_at + interval '1 hour'")
        await self.store(size=2).save(CHAT, 3, turns("hi"))
        self.assertCountEqual(self.remembered(), [2, 3])

    async def test_answers_that_are_saved_at_the_same_time(self):
        for message_id in range(5):
            await self.store().save(CHAT, message_id, turns("hi"))
        async with asyncio.TaskGroup() as group:
            for message_id in range(5, 45):
                group.create_task(self.store(size=5).save(CHAT, message_id, turns("hi")))
        self.assertGreaterEqual(len(self.remembered()), 5)
        await self.store(size=5).save(CHAT, 45, turns("hi"))
        self.assertEqual(len(self.remembered()), 5)

    async def test_nobody_waits_for_an_old_answer_that_another_one_deletes(self):
        for message_id in [1, 2]:
            await self.store().save(CHAT, message_id, turns("hi"))
        with psycopg.connect(self.uri) as other:
            other.execute("DELETE FROM ai_memory WHERE message_id = 1")
            await self.store(size=2).save(CHAT, 3, turns("hi"))
        self.assertEqual(self.remembered(), [2, 3])

    async def test_failed_deletion_takes_the_new_answer_back(self):
        await self.store().save(CHAT, 1, turns("hi"))
        self.query("CREATE FUNCTION fail() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE 'no'; END $$")
        self.query("CREATE TRIGGER fail BEFORE DELETE ON ai_memory EXECUTE FUNCTION fail()")
        try:
            with self.assertRaises(psycopg.errors.RaiseException):
                await self.store(size=1).save(CHAT, 2, turns("hi"))
        finally:
            self.query("DROP FUNCTION fail CASCADE")
        self.assertEqual(self.remembered(), [1])

    async def test_nobody_waits_long(self):
        await self.store().save(CHAT, 1, turns("hi"))
        with patch.object(store, "LIMIT", 0.2), psycopg.connect(self.uri) as other:
            other.execute("LOCK ai_memory")
            async with asyncio.timeout(5):
                with self.assertRaises(TimeoutError):
                    await self.store().load(CHAT, 1)
                with self.assertRaises(TimeoutError):
                    await self.store().save(CHAT, 2, turns("hi"))
