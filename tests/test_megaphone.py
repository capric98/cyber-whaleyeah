"""Check how commands such as /拍 become a line about their sender."""

import unittest

from fake_bot import BotTestCase
from fake_telegram import ADMIN, GROUP, MEMBER, PRIVATE_CHAT, message, shown


CHANNEL = {"id": -1008888888888, "type": "channel", "title": "Channel"}
# Telegram names placeholders as senders if somebody writes as the group or as a channel.
AS_GROUP = {"sender": {"id": 1087968824, "is_bot": True, "first_name": "Group"}, "sender_chat": GROUP}
AS_CHANNEL = {"sender": {"id": 136817688, "is_bot": True, "first_name": "Channel"}, "sender_chat": CHANNEL}
PICTURE = {"photo": [{"file_id": "1", "file_unique_id": "1", "width": 90, "height": 90}]}


def elsewhere(kind, **origin):
    """A reply to a message in another chat, of which Telegram tells only the origin."""
    return {"external_reply": {"origin": {"type": kind, "date": 0, **origin}}}


class MegaphoneTests(BotTestCase):
    async def asyncSetUp(self):
        await self.start_bot()

    async def test_command_becomes_a_line_about_its_sender(self):
        me, member = "[Admin](tg://user?id=42)", "[李 雷](tg://user?id=43)"
        to_me = {"reply_to_message": message("你好")}
        to_member = {"reply_to_message": message("你好", sender={**MEMBER, "first_name": "李", "last_name": "雷"})}
        for text, reply, line in [
            ("/拍", {}, f"{me} 拍"),
            ("/拍 了 一下", {}, f"{me} 拍 自己 了 一下"),
            ("/拍", to_me, f"{me} 拍"),
            ("/拍 一下", to_me, f"{me} 拍 自己 一下"),
            ("/拍", to_member, f"{me} 拍 {member}"),
            ("/拍 一下", to_member, f"{me} 拍 {member} 一下"),
            ("/拍 一下", elsewhere("hidden_user", sender_user_name="小红"), f"{me} 拍 小红 一下"),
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

    async def test_line_is_about_the_author_of_a_message_in_another_chat(self):
        for origin, name in [
            (elsewhere("user", sender_user=MEMBER), "[Member](tg://user?id=43)"),
            (elsewhere("hidden_user", sender_user_name="小红"), "小红"),
            (elsewhere("chat", sender_chat=GROUP, author_signature="Boss"), "Group"),
            (elsewhere("channel", chat=CHANNEL, message_id=5), "Channel"),
            (elsewhere("user", sender_user=ADMIN), "自己"),
        ]:
            with self.subTest(origin=origin):
                [sent] = await self.send("/拍 一下", **origin)
                self.assertEqual(shown(sent), f"[Admin](tg://user?id=42) 拍 {name} 一下")

    async def test_account_without_a_name_is_shown_with_its_id(self):
        # For example deleted accounts
        [sent] = await self.send("/拍 一下", reply_to_message=message("你好", sender={**MEMBER, "first_name": ""}))
        self.assertEqual(shown(sent), "[Admin](tg://user?id=42) 拍 [43](tg://user?id=43) 一下")

    async def test_chats_have_a_title_and_no_link(self):
        for name, sender in {"Group": AS_GROUP, "Channel": AS_CHANNEL}.items():
            with self.subTest(name):
                [sent] = await self.send("/拍 一下", **sender)
                self.assertEqual(shown(sent), f"{name} 拍 自己 一下")
                [sent] = await self.send("/拍 一下", reply_to_message=message("你好", **sender))
                self.assertEqual(shown(sent), f"[Admin](tg://user?id=42) 拍 {name} 一下")
        [sent] = await self.send("/拍 一下", **AS_CHANNEL, reply_to_message=message("你好", **AS_GROUP))
        self.assertEqual(shown(sent), "Channel 拍 Group 一下")

    async def test_names_and_texts_cannot_change_the_formatting(self):
        link = '<a href="https://example.com">x</a> & <b'
        for reply, name in [
            ({"reply_to_message": message("你好", sender={**MEMBER, "first_name": link})}, f"[{link}](tg://user?id=43)"),
            (elsewhere("hidden_user", sender_user_name=link), link),
            (elsewhere("chat", sender_chat={**GROUP, "title": link}), link),
        ]:
            with self.subTest(name=name):
                [sent] = await self.send(f"/拍<i> {link}", sender={**ADMIN, "first_name": link}, **reply)
                self.assertEqual(shown(sent), f"[{link}](tg://user?id=42) 拍<i> {name} {link}")

    async def test_edited_text_becomes_a_line_too(self):
        [sent] = await self.send("/拍 一下", kind="edited_message", message_id=9)
        self.assertEqual(shown(sent), "[Admin](tg://user?id=42) 拍 自己 一下")
        self.assertEqual([deleted["message_id"] for deleted in self.telegram.sent("deleteMessage")], [9])

    async def test_only_texts_that_people_write_become_a_line(self):
        bot = {"id": 654321, "is_bot": True, "first_name": "Other"}
        for reason, fields in {
            "caption": {"caption": "/拍 一下", **PICTURE},
            "bot": {"text": "/拍 一下", "sender": bot},
            "no sender": {"text": "/拍 一下", "sender": None},
            "inline bot": {"text": "/拍 一下", "via_bot": bot},
            "forward": {"text": "/拍 一下", "forward_origin": {"type": "user", "sender_user": MEMBER, "date": 0}},
            "channel": {"text": "/拍 一下", "kind": "channel_post", "chat": CHANNEL, "sender_chat": CHANNEL},
        }.items():
            with self.subTest(reason):
                await self.send(**fields)
                self.assertEqual(self.telegram.calls, [])

    async def test_command_is_deleted_only_after_its_line_is_sent(self):
        await self.send("/拍 一下")
        self.assertEqual([method for method, _ in self.telegram.calls], ["sendMessage", "deleteMessage"])

        self.telegram.errors["sendMessage"] = "Bad Request: not enough rights to send text messages to the chat"
        await self.send("/拍 一下")
        self.assertEqual([method for method, _ in self.telegram.calls], ["sendMessage"])
        self.assertRegex(self.log.getvalue(), r"\[WARNING\].*Not enough rights")
        self.assertNotIn("一下", self.log.getvalue())

    async def test_line_is_sent_even_if_the_command_cannot_be_deleted(self):
        self.telegram.errors["deleteMessage"] = "Bad Request: message can't be deleted"
        self.assertEqual(len(await self.send("/拍 一下")), 1)
        self.assertRegex(self.log.getvalue(), r"\[WARNING\].*Message can't be deleted")


if __name__ == "__main__":
    unittest.main()
