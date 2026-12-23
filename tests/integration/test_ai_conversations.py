"""Let the AI commands keep their conversations in PostgreSQL. Most tests are those of the bot without a database."""

import asyncio
from contextlib import contextmanager
from unittest.mock import patch

import psycopg

from fake_ai import PNG, AITestCase, Reply
from integration.test_history_feature import PostgresBotTestCase
import test_ai_chat
from whaleyeah.features.ai import store


class PostgresAITestCase(PostgresBotTestCase):
    @contextmanager
    def without_database(self):
        with patch.object(store, "LIMIT", 0.3), self.without_connections():
            yield


class ConversationTests(PostgresAITestCase, test_ai_chat.ConversationTests):
    pass


class RestartTests(PostgresAITestCase, test_ai_chat.RestartTests):
    pass


class LogTests(PostgresAITestCase, test_ai_chat.LogTests):
    pass


class DatabaseTests(PostgresAITestCase, test_ai_chat.DatabaseTests):
    async def test_picture_arrives_although_the_answer_cannot_be_saved_in_time(self):
        await self.start()
        self.services["gemini"].replies = [Reply(picture=PNG)]
        with patch.object(store, "LIMIT", 0.3), psycopg.connect(self.uri) as other:
            other.execute("LOCK ai_memory")
            async with asyncio.timeout(10):
                text, (_, content, _) = await self.ask("/gemini hi")
        self.assertEqual((text, content), ("Hello world", PNG))
        self.assertRegex(self.log.getvalue(), r"\[WARNING\][^\n]*/gemini: could not remember an answer: TimeoutError")


class SecretTests(PostgresAITestCase, AITestCase):
    async def test_table_does_not_show_the_address(self):
        chat = self.services["chat"]
        await self.start_bot(plugins={"chat": chat.options | {"endpoint": "https://me:address-password@chat.example/v1?key=address-key"}})
        await self.ask("/chat hi")
        [row] = self.query("SELECT ai_memory::text FROM ai_memory")
        self.assertRegex(row[0], "Hello world")
        self.assertNotRegex(row[0], "address-|chat.example")
