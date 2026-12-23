"""Check which messages are recorded, and what is stored of them."""

from datetime import UTC, datetime
import json
import threading
import unittest
from unittest.mock import AsyncMock, patch

import jieba
from telegram import Update

from fake_bot import BotTestCase
from fake_telegram import GROUP, MEMBER, message


CHANNEL = {"id": -1008888888888, "type": "channel", "title": "Channel"}
OTHER_BOT = {"id": 654321, "is_bot": True, "first_name": "Other", "username": "other_bot"}
# The placeholders that Telegram names as senders if somebody writes as the group or as a channel.
GROUP_BOT = {"id": 1087968824, "is_bot": True, "first_name": "Group", "username": "GroupAnonymousBot"}
CHANNEL_BOT = {"id": 136817688, "is_bot": True, "first_name": "Channel", "username": "Channel_Bot"}

FILE = {"file_id": "1", "file_unique_id": "1"}
PICTURE = {**FILE, "width": 90, "height": 90}
CLIP = {**PICTURE, "duration": 3}
SOUND = {**FILE, "duration": 3}


class DictionaryTests(BotTestCase):
    async def test_dictionary_is_loaded_in_a_thread_before_the_first_update(self):
        threads = []
        with patch.object(jieba, "initialize", lambda: threads.append(threading.current_thread())):
            await self.start_bot()
        [thread] = threads
        self.assertIsNot(thread, threading.main_thread())


class RecordingTests(BotTestCase):
    async def asyncSetUp(self):
        openai = {"api_key": "openai-key", "model": "test-model", "whitelist_chat": [GROUP["id"]]}
        await self.start_bot(plugins={"openai": openai})

    def stored(self, *fields):
        return [tuple(document[field] for field in fields) for document in self.history.documents]

    async def test_text_is_stored_together_with_what_telegram_sent(self):
        sent = message(
            "今天天气很好", message_id=7, sender=MEMBER, reply_to_message=message("天气怎么样？", message_id=6),
            future_field={"unknown": "to this version of the library"},
        )
        await self.receive("message", sent)
        self.assertEqual(self.telegram.calls, [])
        [document] = self.history.documents
        original = json.loads(document.pop("json"))
        self.assertEqual(document, {
            "from": 43, "chat": GROUP["id"], "mid": 7, "text": "今天天气很好",
            "date": datetime(2020, 1, 1, 0, 7, tzinfo=UTC),
            "tokens": ["今天", "天天", "天气", "今天天气", "很", "好"],
        })
        self.assertEqual(
            Update.de_json(original, None).to_dict(),
            Update.de_json({"update_id": 1, "message": sent}, None).to_dict(),
        )

    async def test_caption_is_stored_after_the_kind_of_the_message(self):
        for kind, media in {
            "[图片]": {"photo": [PICTURE]},
            "[视频]": {"video": CLIP},
            "[动画]": {"animation": CLIP, "document": FILE},  # Telegram sends both
            "[音乐]": {"audio": SOUND},
            "[语音]": {"voice": SOUND},
            "[文件]": {"document": FILE},
        }.items():
            with self.subTest(kind):
                self.history.documents.clear()
                await self.send(caption="今天天气很好", **media)
                self.assertEqual(self.stored("text", "tokens"), [
                    (f"{kind} 今天天气很好", [kind, "今天", "天天", "天气", "今天天气", "很", "好"]),
                ])

    async def test_other_messages_are_left_out(self):
        for reason, fields in {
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
                self.assertEqual(self.history.documents, [])

    async def test_channel_post_is_left_out(self):
        await self.send("今天天气很好", kind="channel_post", chat=CHANNEL, sender=None, sender_chat=CHANNEL)
        self.assertEqual(self.history.documents, [])

    async def test_command_that_this_bot_does_not_answer_is_stored(self):
        for fields, text in [
            ({"text": "/weather 天气"}, "/weather 天气"),
            ({"text": "/help@other_bot 天气"}, "/help@other_bot 天气"),
            ({"text": "天气 /help"}, "天气 /help"),
            ({"caption": "/weather 天气", "photo": [PICTURE]}, "[图片] /weather 天气"),
            ({"caption": "/拍 天气", "photo": [PICTURE]}, "[图片] /拍 天气"),  # This works only in texts.
        ]:
            with self.subTest(text):
                self.history.documents.clear()
                await self.send(**fields)
                self.assertEqual(self.stored("text"), [(text,)])

    async def test_edit_replaces_only_the_stored_version_of_the_same_message(self):
        # Every chat counts its messages from 1.
        self.history.documents.append({"from": 42, "chat": 42, "mid": 7, "text": "private", "tokens": ["private"]})
        await self.send("今天天气很好", message_id=7)
        await self.send(caption="明天呢", message_id=8, photo=[PICTURE])
        await self.send("今天下雨", message_id=7, kind="edited_message", edit_date=1577900000)
        await self.send(caption="后天呢", message_id=8, kind="edited_message", edit_date=1577900000, photo=[PICTURE])
        self.assertEqual(self.stored("chat", "mid", "text", "tokens"), [
            (42, 7, "private", ["private"]),
            (GROUP["id"], 7, "今天下雨", ["今天", "下雨"]),
            (GROUP["id"], 8, "[图片] 后天呢", ["[图片]", "后天", "呢"]),
        ])
        for document in self.history.documents[1:]:
            self.assertEqual(json.loads(document["json"])["edited_message"]["edit_date"], 1577900000)

    async def test_database_error_is_logged_and_not_shown(self):
        down = AsyncMock(side_effect=ConnectionError("database is down"))
        with patch.object(self.history, "insert_one", down):
            await self.send("今天天气很好")
        down.assert_awaited_once()
        self.assertEqual(self.telegram.calls, [])
        self.assertRegex(self.log.getvalue(), r"\[WARNING\].*database is down")


if __name__ == "__main__":
    unittest.main()
