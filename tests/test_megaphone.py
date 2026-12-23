"""Check how commands such as /拍 become a line about their sender."""

import contextlib
import unittest

from telegram.error import BadRequest

from fake_bot import BotTestCase
from fake_telegram import GROUP, MEMBER, PRIVATE_CHAT, message, shown


class MegaphoneTests(BotTestCase):
    async def asyncSetUp(self):
        await self.start_bot()

    async def test_command_becomes_a_line_about_its_sender(self):
        me, member = "[Admin](tg://user?id=42)", "[李 雷](tg://user?id=43)"
        to_me = {"reply_to_message": message("你好")}
        to_member = {"reply_to_message": message("你好", sender={**MEMBER, "first_name": "李", "last_name": "雷"})}
        elsewhere = {"external_reply": {"origin": {"type": "hidden_user", "sender_user_name": "小红", "date": 0}}}
        for text, reply, line in [
            ("/拍", {}, f"{me} 拍"),
            ("/拍 了 一下", {}, f"{me} 拍 自己 了 一下"),
            ("/拍", to_me, f"{me} 拍"),
            ("/拍 一下", to_me, f"{me} 拍 自己 一下"),
            ("/拍", to_member, f"{me} 拍 {member}"),
            ("/拍 一下", to_member, f"{me} 拍 {member} 一下"),
            ("/拍 一下", elsewhere, f"{me} 拍 小红 一下"),
        ]:
            for chat in [GROUP, PRIVATE_CHAT]:
                with self.subTest(text=text, reply=reply, chat=chat["type"]):
                    [sent] = await self.send(text, message_id=9, chat=chat, **reply)
                    self.assertEqual((sent["chat_id"], shown(sent)), (chat["id"], line))
                    self.assertEqual(self.telegram.sent("deleteMessage"), [{"chat_id": chat["id"], "message_id": 9}])
        self.assertEqual(self.history.documents, [])

    async def test_other_messages_stay(self):
        for text in ["/pat", "/pat 一下", "/tmp/log 满了", "拍 一下", "你好 /拍"]:
            with self.subTest(text=text):
                await self.send(text)
                self.assertEqual(self.telegram.calls, [])

    async def test_line_is_sent_even_if_the_command_cannot_be_deleted(self):
        self.telegram.errors["deleteMessage"] = "Bad Request: message can't be deleted"
        with contextlib.suppress(BadRequest):
            await self.send("/拍 一下")
        self.assertEqual(len(self.telegram.sent("sendMessage")), 1)


if __name__ == "__main__":
    unittest.main()
