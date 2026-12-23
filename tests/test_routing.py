"""Check which part of the bot answers an update."""

import asyncio
import unittest
from unittest.mock import ANY, Mock, patch

from telegram import Update

from fake_bot import BotTestCase
from fake_server import start_server
from fake_telegram import ADMIN, GROUP, MEMBER, PRIVATE_CHAT, message, shown


CHANNEL = {"id": -1008888888888, "type": "channel", "title": "Channel"}
PHOTO = {"photo": [{"file_id": "photo", "file_unique_id": "photo", "width": 90, "height": 90}]}
SAUCENAO = {"api_key": "sauce-key"}
OPENAI = {"api_key": "openai-key", "model": "test-model", "whitelist_chat": [GROUP["id"]]}


class RoutingTests(BotTestCase):
    async def test_start_and_help_answer_in_every_chat(self):
        await self.start_bot(plugins={"saucenao": SAUCENAO, "openai": OPENAI})
        for chat in [GROUP, PRIVATE_CHAT]:
            with self.subTest(chat=chat["type"]):
                [reply] = await self.send("/start", chat=chat)
                self.assertEqual((reply["chat_id"], shown(reply)), (chat["id"], "Hello World!"))
                [reply] = await self.send("/help", chat=chat)
                self.assertEqual(reply["chat_id"], chat["id"])
                self.assertRegex(shown(reply), r"(?s)^Enabled Plugins:.*\bsaucenao\b.*\bopenai\b.*\biwaku\b")

    async def test_command_may_name_the_bot_and_use_capitals(self):
        await self.start_bot()
        for text in ["/help", "/help@whale_bot", "/help@Whale_Bot", "/HELP", "/help me please"]:
            with self.subTest(text=text):
                self.assertEqual(len(await self.send(text)), 1)
        for text in ["/help@other_bot", "/helping", "see /help", "help"]:
            with self.subTest(text=text):
                self.assertEqual(await self.send(text), [])

    async def test_every_entry_of_a_module_answers_its_own_command(self):
        await self.start_bot(plugins={
            "openai": OPENAI,
            "gpt": {"__module_name__": "openai_compatible", **OPENAI},
            "anthropic": {"__module_name__": "openai_compatible", "command": "claude", **OPENAI},
        })
        for command in ["openai", "gpt", "claude"]:
            with self.subTest(command=command):
                [reply] = await self.send(f"/{command}")
                self.assertEqual(reply["text"], f"食用方式：/{command} 你好")
        self.assertEqual(await self.send("/anthropic"), [])

    async def test_plugin_that_cannot_be_loaded_is_left_out(self):
        await self.start_bot(plugins={"missing_plugin": {}, "openai": {"model": "no key"}, "saucenao": SAUCENAO})
        [reply] = await self.send("/saucenao")
        self.assertEqual(reply["text"], "没有发现图片文件哦🤨")
        [reply] = await self.send("/help")
        self.assertIn("saucenao", shown(reply))
        for name, problem in {"missing_plugin": "missing_plugin", "openai": "api_key"}.items():
            self.assertNotIn(name, shown(reply))
            self.assertRegex(self.log.getvalue(), rf"\[WARNING\].*{problem}")

    async def test_command_in_a_caption_reaches_its_plugin(self):
        await self.start_bot(plugins={"openai": OPENAI})
        for caption in ["/openai", "/openai@whale_bot"]:
            with self.subTest(caption=caption):
                [reply] = await self.send(caption=caption, **PHOTO)
                self.assertEqual(reply["text"], "食用方式：/openai@whale_bot 你好")
        self.assertEqual(self.history.documents, [])

        self.assertEqual(await self.send(caption="/unknown", **PHOTO), [])
        self.assertEqual(len(self.history.documents), 1)

    async def test_edited_ai_command_is_refused(self):
        await self.start_bot(plugins={"openai": OPENAI})
        for fields in [{"text": "/openai hi"}, {"caption": "/openai hi", **PHOTO}]:
            with self.subTest(fields=list(fields)):
                [reply] = await self.send(kind="edited_message", **fields)
                self.assertEqual(reply["text"], "暂不支持更新对话内容！请重新发送更新后的对话内容。")

    async def test_unknown_and_forbidden_commands_get_no_answer(self):
        await self.start_bot(plugins={"openai": OPENAI})
        for text, sender in [("/unknown", ADMIN), ("/openai hi", MEMBER)]:
            with self.subTest(text=text):
                self.assertEqual(await self.send(text, sender=sender), [])

    async def test_commands_in_channels_and_business_chats_are_ignored(self):
        await self.start_bot()
        for kind, fields in {
            "channel_post": {"chat": CHANNEL, "sender": None, "sender_chat": CHANNEL},
            "business_message": {"chat": PRIVATE_CHAT, "business_connection_id": "1"},
        }.items():
            with self.subTest(kind=kind):
                self.assertEqual(await self.send("/help", kind=kind, **fields), [])

    async def test_debug_plugins_answer_before_the_history(self):
        await self.start_bot(plugins={"chatterbox": {}, "inlineexample": {}})
        details, greeting = await self.send("hi", message_id=7)
        self.assertEqual([document["text"] for document in self.history.documents], ["hi"])
        for detail in [f"chat_id = {GROUP["id"]}", "msg_id = 7", "from_user = 42", "content = hi"]:
            self.assertIn(detail, shown(details))
        self.assertEqual(greeting["chat_id"], GROUP["id"])

        await self.receive("inline_query", {"id": "1", "from": MEMBER, "query": "a < b", "offset": ""})
        [answer] = self.telegram.sent("answerInlineQuery")
        self.assertEqual(
            {result["title"]: result["input_message_content"]["message_text"] for result in answer["results"]},
            {"Caps": "A < B", "Bold": "<b>a &lt; b</b>", "Italic": "<i>a &lt; b</i>"},
        )

    async def test_slow_update_does_not_hold_up_the_next_one(self):
        await self.start_bot()
        recording, finish = asyncio.Event(), asyncio.Event()

        async def insert_slowly(document):
            recording.set()
            await finish.wait()

        with patch.object(self.history, "insert_one", insert_slowly):
            try:
                async with asyncio.timeout(5):
                    self.queue("message", message("hello"))
                    await recording.wait()
                    self.queue("message", message("/help"))
                    while not self.telegram.sent("sendMessage"):
                        await asyncio.sleep(0.001)
            finally:
                finish.set()
                await self.application.update_queue.join()


class UpdateSourceTests(unittest.TestCase):
    def test_webhook_and_polling_ask_for_every_kind_of_update(self):
        run = Mock()
        start_server(run, webhook="https://bot.example.com/some/path", listen="127.0.0.1:8443", secret="secret")
        self.assertEqual(run.call_args.kwargs, {
            "listen": "127.0.0.1", "port": 8443,
            "webhook_url": "https://bot.example.com/some/path", "url_path": "some/path",
            "secret_token": "secret", "allowed_updates": Update.ALL_TYPES,
        })
        start_server(run)
        self.assertEqual(run.call_args.kwargs, {"allowed_updates": Update.ALL_TYPES, "error_callback": ANY})


if __name__ == "__main__":
    unittest.main()
