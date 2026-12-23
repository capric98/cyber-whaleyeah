"""Check that Telegram may not reuse the answer to an administrator's search."""

from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from telegram import InlineQuery, Update, User

from fake_telegram import FakeTelegram
from whaleyeah import iwaku
from whaleyeah.database import mob


ADMIN = {"id": 42, "is_bot": False, "first_name": "Admin"}


class InlineAnswerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.telegram = FakeTelegram()
        self.telegram.results["getChatAdministrators"] = [{"status": "creator", "user": ADMIN, "is_anonymous": False}]
        self.bot = await self.telegram.make_bot()
        self.history = Mock(count_documents=AsyncMock(return_value=0))
        for patcher in [
            patch.dict(mob.__dict__, {"_history": self.history, "_GROUP_ID": -1001145141919}),
            patch.dict(iwaku._iwaku_uid_whitelist, clear=True),
        ]:
            patcher.start()
            self.addCleanup(patcher.stop)

    async def search(self, user_id):
        update = Update(1, inline_query=InlineQuery("1", User(user_id, "User", False), "天气", ""))
        update.set_bot(self.bot)
        update.inline_query.set_bot(self.bot)
        await iwaku.iwaku_inline_handler().callback(update, SimpleNamespace(bot=self.bot))
        return self.telegram.sent("answerInlineQuery")

    async def test_answer_is_personal_and_not_cached(self):
        [answer] = await self.search(user_id=42)
        self.assertIs(answer["is_personal"], True)
        self.assertEqual(answer["cache_time"], 0)
        self.assertEqual(len(answer["results"]), 1)

    async def test_others_get_no_answer(self):
        self.assertEqual(await self.search(user_id=43), [])
        self.history.find.assert_not_called()


if __name__ == "__main__":
    unittest.main()
