"""Exercise the dependency interfaces used by the bot without external services."""

import asyncio
import io
import json
import unittest
from unittest.mock import Mock, patch

import ijson
from motor.motor_asyncio import AsyncIOMotorClient
from telegram import Bot
from telegram.ext import Application
from telegram.ext._utils.webhookhandler import WebhookAppClass
from telegram.request import HTTPXRequest
from tornado.testing import AsyncHTTPTestCase

from whaleyeah.database import init_database, mob


class RuntimeCompatibilityTests(unittest.TestCase):
    def test_streaming_json_preserves_unicode_and_null_values(self):
        documents = [{"text": "你好", "reply_to_message_id": None}, {"id": 42}]
        stream = io.BytesIO(json.dumps({"messages": documents}).encode("utf-8"))
        self.assertEqual(list(ijson.items(stream, "messages.item")), documents)

    def test_motor_client_and_collections_initialize_without_an_event_loop(self):
        previous = mob.__dict__.copy()
        client = AsyncIOMotorClient("mongodb://127.0.0.1:27017", connect=False)
        self.addCleanup(client.close)
        try:
            with patch("whaleyeah.database.AsyncIOMotorClient", return_value=client):
                init_database({
                    "uri": "mongodb://127.0.0.1:27017",
                    "db_name": "compatibility",
                    "IWAKU_GROUP_ID": -1001234567890,
                })
            self.assertEqual(mob.GROUP_ID, -1001234567890)
            self.assertEqual(mob.history.full_name, "compatibility.history")
            self.assertEqual(mob.tokens.full_name, "compatibility.tokens")
            cursor = mob.history.find({"tokens": "hello"}).sort("_id", -1).limit(10)
            self.assertIs(cursor.collection, mob.history)
        finally:
            mob.__dict__.clear()
            mob.__dict__.update(previous)


class JobQueueCompatibilityTests(unittest.IsolatedAsyncioTestCase):
    async def test_telegram_job_queue_executes_a_scheduled_callback(self):
        application = Application.builder().token("123456:test-token").build()
        queue = application.job_queue
        self.assertIsNotNone(queue)
        called = asyncio.Event()

        async def callback(context):
            self.assertEqual(context.job.data, "test-data")
            called.set()

        queue.run_once(callback, when=0, data="test-data")
        await queue.start()
        try:
            await asyncio.wait_for(called.wait(), timeout=5)
        finally:
            await queue.stop()
            for request in application.bot._request:
                await request.shutdown()


class WebhookCompatibilityTests(AsyncHTTPTestCase):
    def get_app(self):
        self.queue = asyncio.Queue()
        self.request = HTTPXRequest()
        bot = Bot("123456:test-token", request=self.request, get_updates_request=self.request)
        return WebhookAppClass("/bot", bot, self.queue, secret_token="test-secret")

    def tearDown(self):
        try:
            self.io_loop.run_sync(self.request.shutdown)
        finally:
            super().tearDown()

    def test_valid_webhook_delivers_a_telegram_update(self):
        response = self.fetch("/bot", method="POST", body=json.dumps({"update_id": 42}), headers={
            "Content-Type": "application/json", "X-Telegram-Bot-Api-Secret-Token": "test-secret",
        })
        self.assertEqual(response.code, 200)
        self.assertEqual(self.queue.get_nowait().update_id, 42)

    def test_invalid_webhook_secret_does_not_queue_an_update(self):
        response = self.fetch("/bot", method="POST", body=json.dumps({"update_id": 42}), headers={
            "Content-Type": "application/json", "X-Telegram-Bot-Api-Secret-Token": "wrong-secret",
        })
        self.assertEqual(response.code, 403)
        self.assertTrue(self.queue.empty())
