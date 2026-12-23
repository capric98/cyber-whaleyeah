"""Check whose messages a search finds, and who can quote them, if the bot keeps the history of several chats."""

import unittest

from fake_bot import BotTestCase
from fake_telegram import ADMIN, BOT, GROUP, MEMBER
from test_search import imported


FRIENDS = {"id": -1002222222222, "type": "supergroup", "title": "Friends"}
FAMILY = {"id": -1003333333333, "type": "supergroup", "title": "Family"}
OTHER_CHAT = -1009999999999
OWNER = {**ADMIN, "id": 50}


class SearchScopeTests(BotTestCase):
    async def test_only_the_configured_chat_is_searched(self):
        await self.start_bot()
        for number, chat_id in enumerate([GROUP["id"], OTHER_CHAT, 1145141919, MEMBER["id"], -4012345678], 1):
            await self.save(imported(number, f"天气 {number}", chat_id=chat_id))  # which may have been configured before
        info, *found = await self.search("天气")
        self.assertRegex(info["title"], "^找到 1 条消息，")
        self.assertEqual([result["title"] for result in found], ["天气 1"])


class SeveralChatsTests(BotTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        administrators = {GROUP["id"]: [ADMIN, OWNER], FRIENDS["id"]: [MEMBER, OWNER], FAMILY["id"]: [OWNER], OTHER_CHAT: [MEMBER]}
        self.telegram.results["getChatAdministrators"] = lambda parameters: [
            {"status": "creator", "user": user, "is_anonymous": False} for user in administrators[parameters["chat_id"]]
        ]
        await self.start_bot(database={"IWAKU_GROUP_ID": [GROUP["id"], FRIENDS["id"], FAMILY["id"]]})
        for number, chat in enumerate([GROUP, FRIENDS, FAMILY, {**GROUP, "id": OTHER_CHAT}], 1):
            await self.send(f"天气 {number}", chat=chat, message_id=7)  # all at the same time

    async def test_messages_of_all_configured_chats_are_recorded(self):
        self.assertEqual([(version.chat_id, version.text) for version in self.stored()], [
            (FAMILY["id"], "天气 3"), (FRIENDS["id"], "天气 2"), (GROUP["id"], "天气 1"),
        ])

    async def test_everybody_searches_the_chats_that_they_administer(self):
        for user, titles in [(ADMIN, ["天气 1"]), (MEMBER, ["天气 2"]), (OWNER, ["天气 1", "天气 2", "天气 3"])]:
            for query in ["天气", "天气 1 2 3 4", "tianqi 天气"]:  # also the messages that come closest
                with self.subTest(user=user["id"], query=query):
                    _, *found = await self.search(query, user)
                    self.assertEqual([result["title"] for result in found], titles)
                    self.assertEqual(len({result["id"] for result in found}), len(titles))  # The message ids are the same.
        self.assertIsNone(await self.search("天气", {**MEMBER, "id": 51}))

    async def test_offset_of_somebody_else_shows_no_more(self):
        offset = f"1577839999:{FAMILY["id"]}:7"
        self.assertEqual([result["title"] for result in await self.search("天气", ADMIN, offset=offset)], ["天气 1"])

    async def test_everybody_quotes_from_the_chats_that_they_administer(self):
        for user, own in [(ADMIN, [GROUP]), (MEMBER, [FRIENDS]), (OWNER, [GROUP, FRIENDS, FAMILY])]:
            for chat in [GROUP, FRIENDS, FAMILY, {"id": OTHER_CHAT}]:
                with self.subTest(user=user["id"], chat=chat["id"]):
                    quotes = await self.send(f"/portal {chat["id"]} 7", sender=user, via_bot=BOT)
                    self.assertEqual([quote["reply_parameters"]["chat_id"] for quote in quotes], [chat["id"]] if chat in own else [])

    async def test_anonymous_administrator_quotes_only_from_that_chat(self):
        anonymous = {"id": 1087968824, "is_bot": True, "first_name": "Group", "username": "GroupAnonymousBot"}
        for chat, expected in [(FRIENDS, 1), (GROUP, 0)]:
            with self.subTest(chat["id"]):
                quotes = await self.send(
                    f"/portal {chat["id"]} 7", chat=FRIENDS, sender=anonymous, sender_chat=FRIENDS, via_bot=BOT,
                )
                self.assertEqual(len(quotes), expected)


if __name__ == "__main__":
    unittest.main()
