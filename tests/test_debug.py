"""Check the features for debugging."""

import unittest

from fake_bot import BotTestCase
from fake_telegram import GROUP, MEMBER, message, shown


CHANNEL = {"id": -1008888888888, "type": "channel", "title": "Channel"}


class ChatterboxTests(BotTestCase):
    async def asyncSetUp(self):
        await self.start_bot(plugins={"chatterbox": {}})

    async def test_message_is_described(self):
        forwarded = {"forward_origin": {"type": "hidden_user", "sender_user_name": "Hidden", "date": 0}}
        for kind, fields, description in [
            ("message", {"text": "a_b < *c*"}, ["supergroup", GROUP["id"], 7, 42, False, False, "a_b < *c*"]),
            ("edited_message", {"text": "hi"}, ["supergroup", GROUP["id"], 7, 42, False, True, "hi"]),
            ("message", {"text": "hi", **forwarded}, ["supergroup", GROUP["id"], 7, 42, True, False, "hi"]),
            ("message", {"new_chat_title": "Whales"}, ["supergroup", GROUP["id"], 7, 42, False, False, None]),
            ("channel_post", {"text": "hi", "chat": CHANNEL, "sender": None, "sender_chat": CHANNEL},
             ["channel", CHANNEL["id"], 7, None, False, False, "hi"]),
        ]:
            with self.subTest(kind=kind, fields=fields):
                details, greeting = await self.send(kind=kind, message_id=7, **fields)
                names = ["chat_type", "chat_id", "msg_id", "from_user", "is_forward", "is_edited", "content"]
                self.assertEqual(
                    shown(details).splitlines(),
                    [f"{name} = {value}" for name, value in zip(names, description, strict=True)],
                )
                self.assertEqual(details["reply_parameters"]["message_id"], 7)
                self.assertEqual((greeting["chat_id"], shown(greeting)), (details["chat_id"], "Hello World!"))

    async def test_pressed_button_is_not_a_message(self):
        await self.receive("callback_query", {
            "id": "1", "from": MEMBER, "chat_instance": "1", "data": "x", "message": message("hi"),
        })
        self.assertEqual(self.telegram.calls, [])


class InlineExampleTests(BotTestCase):
    async def test_query_is_offered_in_three_formats(self):
        await self.start_bot(plugins={"inlineexample": {}})
        self.assertEqual({result["title"]: result["input_message_content"] for result in await self.search("a < b")}, {
            "Caps": {"message_text": "A < B"},
            "Bold": {"message_text": "<b>a &lt; b</b>", "parse_mode": "HTML"},
            "Italic": {"message_text": "<i>a &lt; b</i>", "parse_mode": "HTML"},
        })
        self.assertIsNone(await self.search(""))


if __name__ == "__main__":
    unittest.main()
