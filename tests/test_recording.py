"""Check which messages are recorded, and what is stored of them."""

from dataclasses import replace
from datetime import UTC, datetime
import json
import unittest
from unittest.mock import AsyncMock, patch

import psycopg
from telegram import Update

from fake_bot import BotTestCase
from fake_telegram import ADMIN, GROUP, MEMBER, PRIVATE_CHAT, message
from whaleyeah.features.history.store import Version


OTHER_GROUP = {"id": -1009999999999, "type": "supergroup", "title": "Other group"}
CHANNEL = {"id": -1008888888888, "type": "channel", "title": "Channel"}
OTHER_BOT = {"id": 654321, "is_bot": True, "first_name": "Other", "username": "other_bot"}
# The placeholders that Telegram names as senders if somebody writes as the group or as a channel.
GROUP_BOT = {"id": 1087968824, "is_bot": True, "first_name": "Group", "username": "GroupAnonymousBot"}
CHANNEL_BOT = {"id": 136817688, "is_bot": True, "first_name": "Channel", "username": "Channel_Bot"}

FILE = {"file_id": "1", "file_unique_id": "1"}
PICTURE = {**FILE, "width": 90, "height": 90}
CLIP = {**PICTURE, "duration": 3}
SOUND = {**FILE, "duration": 3}
EDIT = 1577900000


class RecordingTests(BotTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        openai = {"api_key": "openai-key", "model": "test-model", "whitelist_chat": [GROUP["id"]]}
        await self.start_bot(plugins={"openai": openai})
        self.addCleanup(lambda: self.assertNotIn("could not be saved", self.log.getvalue()))

    def texts(self):
        return {version.message_id: version.text for version in self.stored()}

    async def test_text_is_stored_together_with_what_telegram_sent(self):
        sent = message(
            "今天天气很好", message_id=7, sender={**MEMBER, "last_name": "Lee"},
            reply_to_message=message("天气怎么样？", message_id=6), future_field={"unknown": "to this version of the library"},
        )
        await self.receive("message", sent)
        self.assertEqual(self.telegram.calls, [])
        [version] = self.stored()
        self.assertEqual(replace(version, original=None), Version(
            chat_id=GROUP["id"], message_id=7, sender_id=43, sender_name="Member Lee",
            sent_at=datetime(2020, 1, 1, 0, 7, tzinfo=UTC), edited_at=None, recorded=True, revision=1,
            kind="text", text="今天天气很好",
        ))
        self.assertEqual(
            Update.de_json(json.loads(version.original), None).to_dict(),
            Update.de_json({"update_id": 1, "message": sent}, None).to_dict(),
        )

    async def test_caption_is_stored_with_the_kind_of_the_message(self):
        for number, (kind, media) in enumerate({
            "photo": {"photo": [PICTURE]},
            "video": {"video": CLIP},
            "animation": {"animation": CLIP, "document": FILE},  # Telegram sends both
            "audio": {"audio": SOUND},
            "voice": {"voice": SOUND},
            "document": {"document": FILE},
        }.items(), 1):
            with self.subTest(kind):
                await self.send(caption="今天天气很好", message_id=number, **media)
                version = self.stored()[-1]
                self.assertEqual((version.message_id, version.kind, version.text), (number, kind, "今天天气很好"))

    async def test_other_messages_are_left_out(self):
        for reason, fields in {
            "private chat": {"chat": PRIVATE_CHAT},
            "chat that is not configured": {"chat": OTHER_GROUP},
            "command": {"text": "/help"},
            "forbidden command": {"text": "/openai 今天天气", "sender": MEMBER},
            "command in a caption": {"text": None, "caption": "/openai 今天天气", "photo": [PICTURE], "sender": MEMBER},
            "command for a line": {"text": "/拍 天气"},
            "bot": {"sender": OTHER_BOT},
            "anonymous administrator": {"sender": GROUP_BOT, "sender_chat": GROUP},
            "channel in the group": {"sender": CHANNEL_BOT, "sender_chat": CHANNEL},
            "inline bot": {"via_bot": OTHER_BOT},
            "forward": {"forward_origin": {"type": "hidden_user", "sender_user_name": "Hidden", "date": 0}},
            "picture without a caption": {"text": None, "photo": [PICTURE]},
            "service message": {"text": None, "new_chat_title": "天气"},
        }.items():
            with self.subTest(reason):
                await self.send(**{"text": "今天天气很好", **fields})
                self.assertEqual(self.stored(), [])

    async def test_other_kinds_of_updates_are_left_out(self):
        for kind in [
            "channel_post", "edited_channel_post", "business_message", "edited_business_message", "guest_message",
        ]:
            with self.subTest(kind):
                await self.send("今天天气很好", kind=kind)  # as if it came from the configured chat
                self.assertEqual(self.stored(), [])

    async def test_command_that_this_bot_does_not_answer_is_stored(self):
        for number, (fields, text) in enumerate([
            ({"text": "/weather 天气"}, "/weather 天气"),
            ({"text": "/help@other_bot 天气"}, "/help@other_bot 天气"),
            ({"text": "天气 /help"}, "天气 /help"),
            ({"caption": "/weather 天气", "photo": [PICTURE]}, "/weather 天气"),
            ({"caption": "/拍 天气", "photo": [PICTURE]}, "/拍 天气"),  # This works only in texts.
        ], 1):
            with self.subTest(text):
                await self.send(message_id=number, **fields)
                self.assertEqual(self.texts()[number], text)

    async def test_edit_replaces_only_the_same_message(self):
        await self.send("今天天气很好", message_id=7)
        await self.send(caption="明天呢", message_id=8, photo=[PICTURE])
        await self.send("今天下雨", message_id=7, kind="edited_message", edit_date=EDIT)
        self.assertEqual(self.texts(), {7: "今天下雨", 8: "明天呢"})
        edited, other = self.stored()
        self.assertEqual((edited.edited_at, other.edited_at), (datetime.fromtimestamp(EDIT, UTC), None))
        self.assertEqual(json.loads(edited.original)["edited_message"]["edit_date"], EDIT)

    async def test_edit_of_an_unknown_message_is_stored(self):
        await self.send("今天下雨", message_id=7, kind="edited_message", edit_date=EDIT)
        self.assertEqual(self.texts(), {7: "今天下雨"})

    async def test_edit_that_leaves_nothing_to_search_removes_the_text(self):
        await self.send(caption="今天天气很好", message_id=7, photo=[PICTURE])
        await self.send("今天天气很好", message_id=8)
        await self.send(message_id=7, kind="edited_message", edit_date=EDIT, photo=[PICTURE])
        await self.send("/help", message_id=8, kind="edited_message", edit_date=EDIT)
        self.assertEqual(self.texts(), {7: "", 8: ""})

    async def test_order_of_arrival_does_not_matter(self):
        await self.send("今天下雨", message_id=7, kind="edited_message", edit_date=EDIT)
        await self.send("今天天气很好", message_id=7)
        await self.send("昨天下雨", message_id=7, kind="edited_message", edit_date=EDIT - 1)
        self.assertEqual(self.texts(), {7: "今天下雨"})

    async def test_later_update_wins_if_two_edits_have_the_same_time(self):
        for message_id, order in [(7, [101, 102]), (8, [102, 101])]:  # The bot handles updates at the same time.
            with self.subTest(order):
                for update_id in order:
                    edited = message(f"第{update_id}次", message_id=message_id, edit_date=EDIT)
                    update = Update.de_json({"update_id": update_id, "edited_message": edited}, self.application.bot)
                    await self.application.update_queue.put(update)
                    await self.handled()
                version = self.stored()[-1]
                self.assertEqual((version.message_id, version.text, version.revision), (message_id, "第102次", 102))
                original = json.loads(version.original)
                self.assertEqual((original["update_id"], original["edited_message"]["text"]), (102, "第102次"))


class FailureTests(BotTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.start_bot()

    async def send_with(self, *results):
        """Send a message, while the store does this. Return what the bot logs."""
        with patch.object(self.history, "save", AsyncMock(side_effect=results)) as save:
            await self.send("今天天气很好", message_id=7, sender=ADMIN)
        self.assertEqual(save.await_count, len(results))
        self.assertEqual({call.args[0][0].text for call in save.await_args_list}, {"今天天气很好"})
        self.assertEqual(self.telegram.calls, [])
        return self.log.getvalue()

    async def test_message_that_cannot_be_saved_is_named_without_its_text(self):
        lost = psycopg.OperationalError("the connection\nis lost")
        for results, reason in [
            ([psycopg.errors.CheckViolation("Failing row contains (今天天气很好)")], r"CheckViolation \(23514\)"),
            ([psycopg.DataError("今天天气很好 is no text")], r"DataError in \S*mock\.py, line \d+"),
            ([RuntimeError("今天天气很好")], r"RuntimeError in \S*mock\.py, line \d+"),
            ([TimeoutError(), TimeoutError()], r"TimeoutError in \S*mock\.py, line \d+"),
            ([lost, lost], "OperationalError: the connection is lost"),
            ([lost, psycopg.errors.DiskFull("今天天气很好")], r"DiskFull \(53100\)"),
        ]:
            with self.subTest(reason):
                self.log.seek(0)
                self.log.truncate()
                self.assertRegex(await self.send_with(*results), (
                    rf"^\[WARNING\] [^\n]*recorder - message 7 in chat {GROUP["id"]} could not be saved: {reason}\n$"
                ))

    async def test_message_is_saved_again_if_the_connection_breaks_or_hangs(self):
        for error in [psycopg.errors.AdminShutdown("terminating connection"), TimeoutError()]:
            with self.subTest(type(error).__name__):
                self.assertNotIn("could not be saved", await self.send_with(error, None))


if __name__ == "__main__":
    unittest.main()
