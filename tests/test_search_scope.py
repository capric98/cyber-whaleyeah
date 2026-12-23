"""Check whose messages a search finds."""

import unittest

from fake_bot import BotTestCase
from fake_telegram import GROUP, MEMBER
from test_search import imported


class SearchScopeTests(BotTestCase):
    async def test_only_the_configured_chat_is_searched(self):
        await self.start_bot()
        for number, chat_id in enumerate([GROUP["id"], -1009999999999, 1145141919, MEMBER["id"], -4012345678], 1):
            await self.save(imported(number, f"天气 {number}", chat_id=chat_id))  # which may have been configured before
        info, *found = await self.search("天气")
        self.assertRegex(info["title"], "^找到 1 条消息，")
        self.assertEqual([result["title"] for result in found], ["天气 1"])


if __name__ == "__main__":
    unittest.main()
