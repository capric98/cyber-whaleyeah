"""Check whose messages a search finds."""

import unittest
from unittest.mock import patch

from fake_bot import BotTestCase
from fake_telegram import GROUP, MEMBER
from test_search import imported
from whaleyeah.database import init_database, mob


class SearchScopeTests(BotTestCase):
    async def test_only_the_configured_chat_is_searched(self):
        await self.start_bot()
        for number, chat_id in enumerate([GROUP["id"], -1009999999999, 1145141919, MEMBER["id"], -4012345678], 1):
            await self.save(imported(number, f"天气 {number}", chat_id=chat_id))  # which may have been configured before
        info, *found = await self.search("天气")
        self.assertRegex(info["title"], "^找到 1 条消息，")
        self.assertEqual([result["title"] for result in found], ["天气 1"])


class GroupIdTests(unittest.TestCase):
    def setUp(self):
        for patcher in [
            patch.dict(mob.__dict__),
            patch("whaleyeah.database.AsyncIOMotorClient"),
        ]:
            self.client = patcher.start()
            self.addCleanup(patcher.stop)

    def init(self, group_id):
        init_database({"uri": "mongodb://127.0.0.1", "db_name": "test", "IWAKU_GROUP_ID": group_id})

    def test_numeric_string_becomes_an_integer(self):
        for group_id in [-1001145141919, "-1001145141919"]:
            with self.subTest(group_id=group_id):
                self.init(group_id)
                self.assertIs(type(mob.GROUP_ID), int)
                self.assertEqual(mob.GROUP_ID, -1001145141919)

    def test_anything_else_is_refused(self):
        for group_id in ["@my_group", "", "-1001145141919.0", -1001145141919.5, True, None, [-1001145141919]]:
            with self.subTest(group_id=group_id), self.assertRaisesRegex(ValueError, "IWAKU_GROUP_ID must be a numeric"):
                self.init(group_id)
        self.client.assert_not_called()


if __name__ == "__main__":
    unittest.main()
