"""Check who can make the bot quote which messages with /portal."""

from datetime import UTC, datetime
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from telegram import Chat, Message, MessageEntity, Update, User

from fake_telegram import BOT_ID, FakeTelegram
from whaleyeah import iwaku
from whaleyeah.database import mob


GROUP_ID = -1001145141919
GROUP = Chat(GROUP_ID, Chat.SUPERGROUP)
OTHER_GROUP = Chat(-1009999999999, Chat.SUPERGROUP)
CHANNEL = Chat(-1008888888888, Chat.CHANNEL)
ADMIN = User(42, "Admin", False)
MEMBER = User(43, "Member", False)
ANONYMOUS = User(1087968824, "Group", True)  # Telegram's placeholder for anonymous administrators


class PortalTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.telegram = FakeTelegram()
        self.telegram.results["getChatAdministrators"] = [
            {"status": "creator", "user": ADMIN.to_dict(), "is_anonymous": False},
        ]
        self.bot = await self.telegram.make_bot()
        for patcher in [
            patch.dict(mob.__dict__, {"_GROUP_ID": GROUP_ID}),
            patch.dict(iwaku._iwaku_uid_whitelist, clear=True),
        ]:
            patcher.start()
            self.addCleanup(patcher.stop)

    async def send(self, text=f"/portal {GROUP_ID} 7", *, chat=GROUP, user=ADMIN, sender_chat=None, via=BOT_ID):
        """Return the message ids that the bot quoted, and the chats they came from and went to."""
        self.telegram.calls.clear()
        message = Message(
            1, datetime.now(UTC), chat, from_user=user, sender_chat=sender_chat, text=text,
            via_bot=User(via, "Bot", True) if via else None,
            entities=[MessageEntity(MessageEntity.BOT_COMMAND, 0, len(text.split()[0]))],
        )
        update = Update(1, **{"channel_post" if chat.type == Chat.CHANNEL else "message": message})
        update.set_bot(self.bot)
        message.set_bot(self.bot)
        handler = iwaku.iwaku_locate_handler()
        self.assertTrue(handler.check_update(update))
        await handler.callback(update, SimpleNamespace(bot=self.bot))

        quotes = self.telegram.sent("sendMessage")
        self.assertEqual(len(self.telegram.sent("deleteMessage")), len(quotes))
        return [
            (quote["reply_parameters"]["chat_id"], quote["reply_parameters"]["message_id"], quote["chat_id"])
            for quote in quotes
        ]

    async def test_administrator_can_quote_a_search_result_anywhere(self):
        for chat in [GROUP, OTHER_GROUP]:
            # Imported messages offer the exported form of the id.
            for source in [GROUP_ID, 1145141919]:
                with self.subTest(chat=chat.id, source=source):
                    self.assertEqual(await self.send(f"/portal {source} 7", chat=chat), [(GROUP_ID, 7, chat.id)])

    async def test_anonymous_administrator_of_the_group_can_quote(self):
        self.assertEqual(await self.send(user=ANONYMOUS, sender_chat=GROUP), [(GROUP_ID, 7, GROUP_ID)])

    async def test_other_senders_are_ignored(self):
        for name, sender in {
            "member": {"user": MEMBER},
            "anonymous administrator of another group": {
                "chat": OTHER_GROUP, "user": ANONYMOUS, "sender_chat": OTHER_GROUP,
            },
            "channel without a user": {"chat": CHANNEL, "user": None, "sender_chat": CHANNEL},
        }.items():
            with self.subTest(name):
                self.assertEqual(await self.send(**sender), [])

    async def test_other_inline_bots_are_ignored(self):
        self.assertEqual(await self.send(via=654321), [])
        self.assertEqual(await self.send(via=None), [])
        self.assertEqual(self.telegram.calls, [])

    async def test_other_chats_and_malformed_commands_are_ignored(self):
        for text in [
            "/portal -1009999999999 7", "/portal 43 7",
            "/portal 1919 7", "/portal 9 7",  # the end of the configured id
            "/portal", f"/portal {GROUP_ID}", f"/portal {GROUP_ID} 7 8", f"/portal {GROUP_ID} x",
            f"/portal {GROUP_ID} -7", "/portal @my_group 7", f"/portals {GROUP_ID} 7",
        ]:
            with self.subTest(text=text):
                self.assertEqual(await self.send(text), [])


if __name__ == "__main__":
    unittest.main()
