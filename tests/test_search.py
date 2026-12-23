"""Check what an inline query finds, and what it shows of it."""

from time import monotonic
import unittest
from unittest.mock import patch

from database import recover
from fake_bot import BotTestCase
from fake_telegram import ADMIN, BOT, GROUP, MEMBER, PRIVATE_CHAT, shown
from whaleyeah.tg import access


PHOTO = {"photo": [{"file_id": "photo", "file_unique_id": "photo", "width": 90, "height": 90}]}


class SearchTests(BotTestCase):
    async def asyncSetUp(self):
        await self.start_bot()

    async def titles(self, words):
        _, *found = await self.search(words)
        return [result["title"] for result in found]

    async def test_result_shows_the_message_and_quotes_it_when_picked(self):
        sender = {**MEMBER, "first_name": "李", "last_name": "雷"}
        await self.send("今天天气很好", message_id=7, sender=sender)
        info, result = await self.search("天气")
        self.assertRegex(info["title"], r"^Page 1 of 1 \(Find 1 records in \d+ms\)\.$")
        self.assertEqual(info["input_message_content"], {"message_text": "/help"})
        self.assertEqual(result["title"], "今天天气很好")
        self.assertEqual(result["description"].split(), ["2020-01-01", "李", "雷"])
        self.assertEqual(result["input_message_content"], {"message_text": f"/portal {GROUP["id"]} 7"})

    async def test_account_without_a_name_is_shown_with_its_id(self):
        await self.send("今天天气很好", message_id=7, sender={**MEMBER, "first_name": ""})
        _, result = await self.search("天气")
        self.assertEqual(result["description"].split(), ["2020-01-01", "43"])

    async def test_title_is_the_beginning_of_the_text_or_caption(self):
        await self.send("天气" * 60)
        self.assertEqual(await self.titles("天气"), ["天气" * 50])
        await self.send(caption="一张照片", **PHOTO)
        self.assertEqual(await self.titles("照片"), ["一张照片"])

    async def test_message_has_to_contain_all_words(self):
        for text in ["docker 又重启了", "docker 升级了", "nginx 重启了"]:
            await self.send(text)
        for words, expected in {
            "docker 重启": ["docker 又重启了"],
            "重启docker": ["docker 又重启了"],
            "docker!": ["docker 升级了", "docker 又重启了"],
            "重启 升级": [],
        }.items():
            with self.subTest(words=words):
                self.assertEqual(await self.titles(words), expected)

    async def test_newest_messages_come_first_ten_on_a_page(self):
        for number in [*range(13, 26), *range(1, 13)]:  # not in the order of their dates
            await self.send(f"第{number}天的天气", message_id=number)
        for page, newest in {"": 25, " 2": 15, " 3": 5}.items():
            with self.subTest(page=page):
                info, *found = await self.search(f"天气{page}")
                self.assertRegex(info["title"], rf"^Page {page.strip() or 1} of 3 \(Find 25 records in ")
                self.assertEqual(
                    [result["title"] for result in found][:10],
                    [f"第{number}天的天气" for number in range(newest, max(newest - 10, 0), -1)],
                )

    async def test_edited_message_is_found_by_its_new_text(self):
        await self.send("今天天气很好", message_id=7)
        await self.send("今天下雨", message_id=7, kind="edited_message", edit_date=1577900000)
        self.assertEqual(await self.titles("下雨"), ["今天下雨"])
        self.assertEqual(await self.titles("天气"), [])

    async def test_imported_message_that_cannot_be_quoted_is_inserted_as_text(self):
        # Exports give negative ids to messages from before the group became a supergroup.
        self.history.documents.append(recover.history_document({
            "id": -5, "type": "message", "date_unixtime": "1577836800",
            "from": "张三 & 李四", "from_id": "user43", "text": "天气 < 0 & 下雪",
        }, 1145141919))
        _, result = await self.search("天气")
        self.assertEqual(result["title"], "天气 < 0 & 下雪")
        content = result["input_message_content"]
        self.assertEqual(content["message_text"], "天气 &lt; 0 &amp; 下雪<a>「From 张三 &amp; 李四」</a>")
        self.assertEqual(content["parse_mode"].upper(), "HTML")

    async def test_query_without_words_gets_no_answer(self):
        await self.send("今天天气很好!")
        for words in ["", " ", "!"]:
            with self.subTest(words=words):
                self.assertIsNone(await self.search(words))

    async def test_change_of_administrators_counts_after_five_minutes(self):
        self.assertIsNotNone(await self.search("天气", ADMIN))
        self.assertIsNone(await self.search("天气", MEMBER))
        self.telegram.results["getChatAdministrators"][0]["user"] = MEMBER
        for seconds, administrator, other in [(290, ADMIN, MEMBER), (310, MEMBER, ADMIN)]:
            with self.subTest(seconds=seconds), patch.object(access, "monotonic", lambda: monotonic() + seconds):
                self.assertIsNotNone(await self.search("天气", administrator))
                self.assertIsNone(await self.search("天气", other))

    async def test_failed_lookup_of_administrators_gives_no_answer_until_it_works_again(self):
        self.telegram.errors["getChatAdministrators"] = "Bad Request: chat not found"
        self.assertIsNone(await self.search("天气"))
        self.assertRegex(self.log.getvalue(), r"\[WARNING\].*Chat not found")
        self.telegram.errors.clear()
        self.assertIsNotNone(await self.search("天气"))


class PickedResultTests(BotTestCase):
    async def asyncSetUp(self):
        await self.start_bot()
        await self.send("今天天气很好", message_id=7, sender=MEMBER)
        _, result = await self.search("天气")
        self.command = result["input_message_content"]["message_text"]

    async def test_result_becomes_a_reply_to_the_message(self):
        for chat in [GROUP, PRIVATE_CHAT]:
            with self.subTest(chat=chat["type"]):
                [quote] = await self.send(self.command, message_id=9, chat=chat, via_bot=BOT)
                self.assertEqual(self.telegram.sent("deleteMessage"), [{"chat_id": chat["id"], "message_id": 9}])
                self.assertEqual(quote["chat_id"], chat["id"])
                self.assertEqual(quote["reply_parameters"], {"chat_id": GROUP["id"], "message_id": 7})
                self.assertEqual(shown(quote), "^ (by [Admin](tg://user?id=42))")

    async def test_nothing_is_said_if_the_message_no_longer_exists(self):
        self.telegram.errors["sendMessage"] = "Bad Request: message to be replied not found"
        attempts = await self.send(self.command, via_bot=BOT)
        self.assertEqual(len(attempts), 1)
        self.assertEqual(len(self.telegram.sent("deleteMessage")), 1)
        self.assertRegex(self.log.getvalue(), r"\[WARNING\].*Message to be replied not found")

    async def test_reply_is_sent_even_if_the_command_cannot_be_deleted(self):
        self.telegram.errors["deleteMessage"] = "Bad Request: message can't be deleted"
        [quote] = await self.send(self.command, via_bot=BOT)
        self.assertEqual(quote["reply_parameters"], {"chat_id": GROUP["id"], "message_id": 7})
        self.assertRegex(self.log.getvalue(), r"\[WARNING\].*Message can't be deleted")


if __name__ == "__main__":
    unittest.main()
