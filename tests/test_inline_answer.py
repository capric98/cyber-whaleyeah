"""Check that Telegram may not reuse the answer to an administrator's search."""

import unittest
from unittest.mock import patch

from fake_bot import BotTestCase
from fake_telegram import ADMIN, MEMBER


class InlineAnswerTests(BotTestCase):
    async def asyncSetUp(self):
        await self.start_bot()

    async def test_answer_is_personal_and_not_cached(self):
        self.assertEqual(len(await self.search("天气", ADMIN)), 1)
        [answer] = self.telegram.sent("answerInlineQuery")
        self.assertIs(answer["is_personal"], True)
        self.assertEqual(answer["cache_time"], 0)

    async def test_others_get_no_answer(self):
        with patch.object(self.history, "search") as search:
            self.assertIsNone(await self.search("天气", MEMBER))
        search.assert_not_called()


if __name__ == "__main__":
    unittest.main()
