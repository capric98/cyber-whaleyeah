"""Check the raw Bot API calls for rich messages, the plain text of received ones, and the completion of drafts."""

import unittest

from telegram import Update

from fake_telegram import GROUP, PRIVATE_CHAT, FakeTelegram, message
from whaleyeah.tg.rich_text import (
    complete_markdown_draft,
    extract_message_text,
    reply_rich_message,
    send_rich_message_draft,
)


class RichMessageCallTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.telegram = FakeTelegram()
        self.telegram.results["sendRichMessage"] = message("Hello", message_id=8)
        self.bot = await self.telegram.make_bot()

    def receive(self, text="/openai hi", **fields):
        return Update.de_json({"update_id": 1, "message": message(text, message_id=7, **fields)}, self.bot).message

    async def test_draft_is_sent_with_completed_markdown(self):
        for topic in [{}, {"message_thread_id": 3}]:
            with self.subTest(topic):
                self.telegram.calls.clear()
                await send_rich_message_draft(self.bot, chat_id=42, draft_id=5, markdown="**not closed", **topic)
                self.assertEqual(self.telegram.calls, [("sendRichMessageDraft", {
                    "chat_id": 42, "draft_id": 5, "rich_message": {"markdown": "**not closed**"}, **topic,
                })])

    async def test_reply_goes_where_the_message_came_from(self):
        for place, fields, parameters in [
            ("group", {}, {}),
            ("private chat", {"chat": PRIVATE_CHAT}, {"chat_id": 42}),
            ("forum topic", {"message_thread_id": 3, "is_topic_message": True}, {"message_thread_id": 3}),
            ("topic of direct messages", {"direct_messages_topic": {"topic_id": 9}}, {"direct_messages_topic_id": 9}),
            ("business account", {"business_connection_id": "b1"}, {"business_connection_id": "b1"}),
        ]:
            with self.subTest(place):
                self.telegram.calls.clear()
                sent = await reply_rich_message(self.receive(**fields), markdown="**not closed")
                self.assertEqual(self.telegram.calls, [("sendRichMessage", {
                    "chat_id": GROUP["id"], "reply_parameters": {"message_id": 7},
                    "rich_message": {"markdown": "**not closed"}, **parameters,
                })])
                self.assertEqual((sent.id, sent.chat_id, sent.text), (8, GROUP["id"], "Hello"))
                self.assertIs(sent.get_bot(), self.bot)


class PlainTextTests(unittest.TestCase):
    def text_of(self, text=None, **fields):
        return extract_message_text(Update.de_json({"update_id": 1, "message": message(text, **fields)}, None).message)

    def text_of_blocks(self, *blocks):
        return self.text_of(rich_message={"blocks": list(blocks)})

    def test_text_and_caption_come_before_the_rich_message(self):
        rich_message = {"blocks": [{"type": "paragraph", "text": "rich"}]}
        self.assertEqual(self.text_of(" plain\n", rich_message=rich_message), "plain")
        self.assertEqual(self.text_of(caption=" caption ", rich_message=rich_message), "caption")
        self.assertEqual(self.text_of(" ", rich_message=rich_message), "rich")
        self.assertEqual(self.text_of(new_chat_title="no text at all"), "")

    def test_every_kind_of_block(self):
        for kind, block, text in [
            ("paragraph", {"text": "Hello"}, "Hello"),
            ("formatted text", {"text": ["a ", {"type": "bold", "text": ["b", {"type": "italic", "text": "c"}]}, " d"]}, "a bc d"),
            ("custom emoji", {"text": {"type": "custom_emoji", "alternative_text": "👍"}}, "👍"),
            ("formula in a text", {"text": ["so ", {"type": "math", "expression": "x^2"}]}, "so x^2"),
            ("reference", {"text": {"type": "reference", "label": "[1]"}}, "[1]"),
            ("formula", {"expression": "E = mc^2"}, "E = mc^2"),
            ("quote", {"blocks": [{"text": "first"}, {"text": "second"}]}, "first\nsecond"),
            ("list", {"items": [{"blocks": [{"text": "one"}]}, {"blocks": [{"text": "two"}]}, {}]}, "one\ntwo"),
            ("table", {"cells": [[{"text": "a"}, {"text": "b"}], [{}, {"text": ["c", "d"]}]]}, "a\tb\n\tcd"),
            ("picture", {"photo": [], "caption": "A whale"}, "A whale"),
            ("unknown", {"future": "content"}, ""),
        ]:
            with self.subTest(kind):
                self.assertEqual(self.text_of_blocks({"type": kind, **block}), text)

    def test_blocks_become_lines_without_empty_ones(self):
        blocks = [{"text": " Title"}, {"type": "divider"}, {"text": "Text", "caption": "Source"}, "loose text"]
        self.assertEqual(self.text_of_blocks(*blocks), "Title\nText\nSource\nloose text")


class DraftCompletionTests(unittest.TestCase):
    def test_open_markdown_is_closed(self):
        for partial, completed in {
            "```python\nprint(1)": "```python\nprint(1)\n```",
            "text\n````\ncode": "text\n````\ncode\n````",
            "~~~\ncode": "~~~\ncode\n~~~",
            "call `print": "call `print`",
            "a **bold": "a **bold**",
            "an __underlined": "an __underlined__",
            "a ~~deleted": "a ~~deleted~~",
            "**bold `code": "**bold `code`**",
            "see [the page": "see [the page]",
            "see [the page](https://example.com/a": "see [the page](https://example.com/a)",
        }.items():
            with self.subTest(partial):
                self.assertEqual(complete_markdown_draft(partial), completed)

    def test_complete_markdown_stays_as_it_is(self):
        for markdown in [
            "", "plain text", "```\ncode\n```", "~~~\ncode\n~~~", "`code` and ``more code``",
            "**bold** __underlined__ ~~deleted~~", "[page](https://example.com) (and more)",
        ]:
            with self.subTest(markdown):
                self.assertEqual(complete_markdown_draft(markdown), markdown)


if __name__ == "__main__":
    unittest.main()
