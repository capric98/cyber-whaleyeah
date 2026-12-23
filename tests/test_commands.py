"""Check which messages are commands for the bot, and what the function behind a command learns of them."""

import unittest

from telegram import Update

from fake_telegram import BOT, MEMBER, message
from whaleyeah.tg.commands import NON_ASCII, Command, CommandHandler, CommandRule


FORWARDED = {"forward_origin": {"type": "user", "sender_user": MEMBER, "date": 1577836800}}
PHOTO = {"photo": [{"file_id": "photo", "file_unique_id": "photo", "width": 90, "height": 90}]}


def update(kind="message", **fields):
    return Update.de_json({"update_id": 1, kind: message(**fields)}, None)


class CommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.calls = []

        def answer(name):
            async def remember(call):
                self.calls.append((name, call))
            return Command(name, remember)

        self.handler = CommandHandler([answer("help"), answer("ai_2"), answer(NON_ASCII)], "whale_bot")
        self.ascii_only = CommandHandler([answer("help")], "whale_bot")

    async def answered(self, handler=None, **fields):
        """Return the name of the command that answers, how it was typed, and the text behind it."""
        self.calls.clear()
        handler = handler or self.handler
        if (call := handler.check_update(update(**fields))) is None:
            return None
        await handler.handle_update(None, None, call, None)
        [(name, call)] = self.calls
        return name, call.command, call.text

    async def test_command_at_the_start_of_a_text_or_caption(self):
        for text, answered in {
            "/help": ("help", "help", ""),
            "/HeLp": ("help", "HeLp", ""),
            "/help@whale_bot": ("help", "help", ""),
            "/help@Whale_Bot  me ": ("help", "help", "me"),
            "/ai_2 a /help b": ("ai_2", "ai_2", "a /help b"),
            "/ai_2\nfirst line\n\n  second line\n": ("ai_2", "ai_2", "first line\n\n  second line"),
            "/ai_2，你好": ("ai_2", "ai_2", "，你好"),
        }.items():
            with self.subTest(text):
                self.assertEqual(await self.answered(text=text), answered)
                self.assertEqual(await self.answered(caption=text, **PHOTO), answered)

    async def test_no_command_for_this_bot(self):
        for text in [
            "/help@other_bot", "/help@whale_bot2", "/helping", "/unknown", "/unknown，你好", "/tmp/help", "see /help",
            " /help", "help", "/", "",
        ]:
            with self.subTest(text):
                self.assertIsNone(await self.answered(text=text))
                self.assertIsNone(await self.answered(caption=text, **PHOTO))
        self.assertIsNone(await self.answered(**PHOTO))

    async def test_any_name_with_other_than_ascii_characters_in_a_text(self):
        for text, answered in {
            "/拍": (NON_ASCII, "拍", ""),
            "/拍 了 一下": (NON_ASCII, "拍", "了 一下"),
            "/拍 /help": (NON_ASCII, "拍", "/help"),
            "/拍\n拍 肩膀\n头": (NON_ASCII, "拍\n拍", "肩膀\n头"),
            "/help你好": (NON_ASCII, "help你好", ""),
        }.items():
            with self.subTest(text):
                self.assertEqual(await self.answered(text=text), answered)
                self.assertIsNone(await self.answered(text=text, handler=self.ascii_only))
                self.assertIsNone(await self.answered(caption=text, **PHOTO))
                self.assertIsNone(await self.answered(text=text, via_bot=BOT))
                self.assertIsNone(await self.answered(text=text, **FORWARDED))
        for text in ["拍 一下", "你好 /拍", "/pat 一下"]:
            with self.subTest(text):
                self.assertIsNone(await self.answered(text=text))

    async def test_marked_commands_may_be_forwarded_or_come_from_an_inline_bot_in_texts_only(self):
        for copied in [{"via_bot": BOT}, FORWARDED]:
            with self.subTest(copied=list(copied)):
                # The first search result inserts /help.
                self.assertEqual(await self.answered(text="/help", **copied), ("help", "help", ""))
                # Who forwards a picture does not ask the bot to do something with it.
                self.assertIsNone(await self.answered(caption="/help", **PHOTO, **copied))

    async def test_new_and_edited_messages_only(self):
        for kind, edited in {"message": False, "edited_message": True}.items():
            with self.subTest(kind):
                await self.answered(kind=kind, text="/help", message_id=7)
                [(_, call)] = self.calls
                self.assertEqual((call.edited, call.message.id), (edited, 7))
        for kind in ["channel_post", "edited_channel_post", "business_message", "edited_business_message"]:
            with self.subTest(kind):
                self.assertIsNone(await self.answered(kind=kind, text="/help"))
        inline_query = {"id": "1", "from": MEMBER, "query": "/help", "offset": ""}
        self.assertIsNone(self.handler.check_update(Update.de_json({"update_id": 1, "inline_query": inline_query}, None)))
        self.assertIsNone(self.handler.check_update("something else"))

    async def test_other_marks_at_the_start_do_not_matter(self):
        fields = message("/help me")
        fields["entities"].insert(0, {"type": "bold", "offset": 0, "length": 8})
        self.assertIsNotNone(self.handler.check_update(Update.de_json({"update_id": 1, "message": fields}, None)))
        fields["entities"] = [{"type": "bold", "offset": 0, "length": 5}]
        self.assertIsNone(self.handler.check_update(Update.de_json({"update_id": 1, "message": fields}, None)))

    def test_rule_for_messages_from_an_export(self):
        rule = CommandRule(["help", NON_ASCII], bot_name=None)
        for text, marked, only_marked, found in [
            ("/help@other_bot me", "/help@other_bot", True, ("help", "me")),
            ("/help me", "", False, None),
            ("/unknown me", "/unknown", False, None),
            ("/拍 一下", "", False, ("拍", "一下")),
            ("/拍 一下", "", True, None),
        ]:
            with self.subTest(text=text, only_marked=only_marked):
                self.assertEqual(rule.match(text, marked, only_marked=only_marked), found)


if __name__ == "__main__":
    unittest.main()
