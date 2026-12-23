"""Check who can make the bot quote which messages with /portal."""

import unittest

from fake_bot import BotTestCase
from fake_telegram import ADMIN, BOT, GROUP, MEMBER, shown


GROUP_ID = GROUP["id"]
OTHER_GROUP = {"id": -1009999999999, "type": "supergroup", "title": "Other group"}
CHANNEL = {"id": -1008888888888, "type": "channel", "title": "Channel"}
OTHER_BOT = {"id": 654321, "is_bot": True, "first_name": "Other", "username": "other_bot"}
# Telegram's placeholder for anonymous administrators
ANONYMOUS = {"id": 1087968824, "is_bot": True, "first_name": "Group", "username": "GroupAnonymousBot"}


class PortalTests(BotTestCase):
    async def asyncSetUp(self):
        await self.start_bot()

    async def quote(self, text=f"/portal {GROUP_ID} 7", **fields):
        """Return the message ids that the bot quoted, and the chats they came from and went to."""
        quotes = await self.send(text, **{"via_bot": BOT, **fields})
        self.assertEqual(len(self.telegram.sent("deleteMessage")), len(quotes))
        return [
            (quote["reply_parameters"]["chat_id"], quote["reply_parameters"]["message_id"], quote["chat_id"])
            for quote in quotes
        ]

    async def test_administrator_can_quote_a_search_result_anywhere(self):
        for chat in [GROUP, OTHER_GROUP]:
            with self.subTest(chat=chat["id"]):
                self.assertEqual(await self.quote(f"/portal {GROUP_ID} 7", chat=chat), [(GROUP_ID, 7, chat["id"])])

    async def test_anonymous_administrator_of_the_group_can_quote(self):
        self.assertEqual(await self.quote(sender=ANONYMOUS, sender_chat=GROUP), [(GROUP_ID, 7, GROUP_ID)])

    async def test_name_cannot_change_the_formatting(self):
        [quote] = await self.send(
            f"/portal {GROUP_ID} 7", via_bot=BOT, sender={**ADMIN, "first_name": "<b>A_d*m[i]n", "last_name": "& Co"},
        )
        self.assertEqual(shown(quote), "^ (by [<b>A_d*m[i]n & Co](tg://user?id=42))")

    async def test_account_without_a_name_is_shown_with_its_id(self):
        [quote] = await self.send(f"/portal {GROUP_ID} 7", via_bot=BOT, sender={**ADMIN, "first_name": ""})
        self.assertEqual(shown(quote), "^ (by [42](tg://user?id=42))")

    async def test_other_senders_are_ignored(self):
        for name, fields in {
            "member": {"sender": MEMBER},
            "anonymous administrator of another group": {
                "chat": OTHER_GROUP, "sender": ANONYMOUS, "sender_chat": OTHER_GROUP,
            },
            "channel without a user": {
                "kind": "channel_post", "chat": CHANNEL, "sender": None, "sender_chat": CHANNEL,
            },
        }.items():
            with self.subTest(name):
                self.assertEqual(await self.quote(**fields), [])

    async def test_edited_command_is_ignored(self):
        self.assertEqual(await self.quote(kind="edited_message", edit_date=1577900000), [])
        self.assertEqual(self.telegram.calls, [])

    async def test_other_inline_bots_are_ignored(self):
        self.assertEqual(await self.quote(via_bot=OTHER_BOT), [])
        self.assertEqual(await self.send(f"/portal {GROUP_ID} 7"), [])
        self.assertEqual(self.telegram.calls, [])

    async def test_other_chats_and_malformed_commands_are_ignored(self):
        for text in [
            "/portal -1009999999999 7", "/portal 43 7",
            "/portal 1145141919 7", "/portal 1919 7",  # the end of the configured id
            "/portal", f"/portal {GROUP_ID}", f"/portal {GROUP_ID} 7 8", f"/portal {GROUP_ID} x",
            f"/portal {GROUP_ID} -7", "/portal @my_group 7", f"/portals {GROUP_ID} 7",
        ]:
            with self.subTest(text=text):
                self.assertEqual(await self.quote(text), [])


if __name__ == "__main__":
    unittest.main()
