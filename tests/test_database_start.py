"""Check how the bot prepares MongoDB when it starts."""

import unittest

from fake_bot import BotTestCase


class DatabaseStartTests(BotTestCase):
    async def test_words_are_indexed(self):
        await self.start_bot()
        self.assertEqual(self.history.indexes, ["tokens"])

    async def test_former_option_use_text_search_is_ignored(self):
        await self.start_bot(database={"use_text_search": True})
        self.assertEqual(self.history.indexes, ["tokens"])


if __name__ == "__main__":
    unittest.main()
