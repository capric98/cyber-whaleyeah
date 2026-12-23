"""Check what an inline query finds, and what it shows of it."""

import asyncio
from datetime import UTC, datetime, timedelta
from time import monotonic
import unittest
from unittest.mock import AsyncMock, patch

import psycopg

from fake_bot import BotTestCase
from fake_telegram import ADMIN, BOT, GROUP, MEMBER, PRIVATE_CHAT, shown
from whaleyeah.features.history.store import Page, Version
from whaleyeah.tg import access


PICTURE = {"file_id": "1", "file_unique_id": "1", "width": 90, "height": 90}
MEDIA = {
    "[图片] ": {"photo": [PICTURE]},
    "[视频] ": {"video": {**PICTURE, "duration": 3}},
    "[动画] ": {"animation": {**PICTURE, "duration": 3}},
    "[音乐] ": {"audio": {**PICTURE, "duration": 3}},
    "[语音] ": {"voice": {**PICTURE, "duration": 3}},
    "[文件] ": {"document": PICTURE},
}


def imported(message_id, text, **changes):
    """A message as an import of an export stores it."""
    return Version(**{
        "chat_id": GROUP["id"], "message_id": message_id, "sender_id": 43, "sender_name": "张三",
        "sent_at": datetime(2020, 1, 1, tzinfo=UTC) + timedelta(minutes=message_id), "edited_at": None,
        "recorded": False, "revision": 1, "kind": "text", "text": text, **changes,
    })


class SearchTests(BotTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.start_bot()
        self.addCleanup(lambda: self.assertNotIn("could not", self.log.getvalue()))

    async def titles(self, words):
        _, *found = await self.search(words)
        return [result["title"] for result in found]

    async def pages(self, words):
        """Scroll through all results. Return the rows of each page."""
        pages, offset = [await self.search(words)], ""
        while offset := self.telegram.sent("answerInlineQuery")[0]["next_offset"]:
            self.assertLessEqual(len(offset.encode()), 64)
            self.assertLess(len(pages), 10)
            pages.append(await self.search(words, offset=offset))
        return pages

    async def test_result_shows_the_message_and_quotes_it_when_picked(self):
        sender = {**MEMBER, "first_name": "李", "last_name": "雷"}
        await self.send("今天天气很好", message_id=7, sender=sender)
        info, result = await self.search("天气")
        self.assertRegex(info["title"], r"^找到 1 条消息，用时 \d+ 毫秒$")
        self.assertEqual(info["input_message_content"], {"message_text": "/help"})
        self.assertEqual(result["title"], "今天天气很好")
        self.assertEqual(result["description"].split(), ["2020-01-01", "李", "雷"])
        self.assertEqual(result["input_message_content"], {"message_text": f"/portal {GROUP["id"]} 7"})

    async def test_account_without_a_name(self):
        await self.send("今天天气很好", message_id=7, sender={**MEMBER, "first_name": ""})
        await self.save(imported(-7, "昨天天气不好", sender_name=""))
        _, result, early = await self.search("天气")
        self.assertEqual(result["description"].split(), ["2020-01-01", "Deleted", "Account"])
        self.assertEqual(early["input_message_content"], {"message_text": "昨天天气不好「From 」"})

    async def test_title_is_the_kind_and_the_beginning_of_the_text(self):
        await self.send("天气" * 60)
        self.assertEqual(await self.titles("天气"), ["天气" * 50])
        for number, (mark, media) in enumerate(MEDIA.items(), 1):
            with self.subTest(mark):
                await self.send(caption="照片" * 60, message_id=number, **media)
                self.assertEqual((await self.titles("照片"))[0], mark + "照片" * 50)
        await self.save(imported(99, "其他照片", kind="other"))
        self.assertEqual((await self.titles("照片"))[0], "其他照片")

    async def test_message_has_to_contain_all_words(self):
        for text in ["docker 又重启了", "docker 升级了", "nginx 重启了"]:
            await self.send(text)
        for words, expected in {
            "docker 重启": ["docker 又重启了"],
            "重启docker": ["docker 又重启了"],
            "Docker!": ["docker 升级了", "docker 又重启了"],
        }.items():
            with self.subTest(words=words):
                self.assertEqual(await self.titles(words), expected)

    async def test_nothing_found(self):
        await self.send("今天天气很好")
        [info] = await self.search("下雨")
        self.assertRegex(info["title"], r"^没有找到消息，用时 \d+ 毫秒$")
        self.assertEqual(info["input_message_content"], {"message_text": "/help"})

    async def test_nearest_messages_if_none_fits(self):
        for text in ["docker 又重启了", "docker 升级了", "nginx 重启了"]:
            await self.send(text)
        info, *found = await self.search("dokcer 重启")
        self.assertEqual(info["title"], "没有完全匹配，以下是最接近的消息")
        self.assertEqual([result["title"] for result in found], ["docker 又重启了"])

    async def test_scrolling_shows_every_message_once_the_newest_first(self):
        # Always three in the same second, and not saved in the order of their dates
        await self.save(*[
            imported(number, f"第{number}天的天气", sent_at=datetime(2020, 1, 1, tzinfo=UTC) + timedelta(days=number // 3))
            for number in [*range(23, 46), *range(1, 23)]
        ])
        first, *others = await self.pages("天气")
        self.assertRegex(first[0]["title"], "^找到 45 条消息，")
        self.assertEqual([len(page) for page in [first, *others]], [21, 20, 5])
        rows = [*first[1:], *[row for page in others for row in page]]
        self.assertEqual([row["title"] for row in rows], [f"第{number}天的天气" for number in range(45, 0, -1)])
        self.assertEqual(len({row["id"] for row in rows}), 45)

    async def test_scrolling_ends_behind_a_full_page(self):
        await self.save(*[imported(number, "天气") for number in range(1, 21)])
        first, last = await self.pages("天气")
        self.assertEqual((len(first), last), (21, []))

    async def test_number_of_messages_is_not_counted_beyond_a_thousand(self):
        await self.save(*[imported(number, "天气") for number in range(1, 1001)])
        for number, title in [(1001, "找到 1000 条消息，"), (1002, "找到超过 1000 条消息，"), (1003, "找到超过 1000 条消息，")]:
            info, *_ = await self.search("天气")
            self.assertEqual(info["title"].partition("用时")[0], title)
            await self.save(imported(number, "天气"))

    async def test_telegram_shows_no_answer_from_its_cache(self):
        """The next one who asks the same may have no right to see it."""
        await self.save(*[imported(number, "天气") for number in range(1, 22)], imported(22, "docker"))
        await self.search("天气")
        [first] = self.telegram.sent("answerInlineQuery")
        for name, words, offset, rows in [
            ("first page", "天气", "", 21), ("following page", "天气", first["next_offset"], 1), ("nearest", "dokcer", "", 2),
            ("nothing", "下雨", "", 1),
        ]:
            with self.subTest(name):
                self.assertEqual(len(await self.search(words, offset=offset)), rows)
                [answer] = self.telegram.sent("answerInlineQuery")
                self.assertEqual((answer["is_personal"], answer["cache_time"]), (True, 0))

    async def test_offset_that_the_bot_did_not_write_is_ignored(self):
        await self.send("今天天气很好")
        for offset in [
            "1", "20", "x" * 64, "1:2", "1:2:3:4", "1:x:3", "-1:2:3", "1:2:3\n", " 1:2:3", "１:2:3", "infinity:0:0",
            "9" * 11 + ":2:3", "1:" + "9" * 19 + ":3", "1:2:" + "9" * 40,
        ]:
            with self.subTest(offset):
                self.assertEqual(len(await self.search("天气", offset=offset)), 2)
        self.assertEqual(await self.search("天气", offset="9999999999:0:0"), (await self.search("天气"))[1:])

    async def test_edited_message_is_found_by_its_new_text(self):
        await self.send("今天天气很好", message_id=7)
        await self.send("今天下雨", message_id=7, kind="edited_message", edit_date=1577900000)
        self.assertEqual(await self.titles("下雨"), ["今天下雨"])
        self.assertEqual(await self.titles("天气"), [])

    async def test_message_that_cannot_be_quoted_is_inserted_as_text(self):
        # Exports give negative ids to messages from before the group became a supergroup.
        await self.save(imported(-5, "天气 < 0 & <b>下雪</b>", sender_name="张三 & 李四"))
        _, result = await self.search("天气")
        self.assertEqual(result["title"], "天气 < 0 & <b>下雪</b>")
        self.assertEqual(
            result["input_message_content"], {"message_text": "天气 < 0 & <b>下雪</b>「From 张三 & 李四」"},
        )

    async def test_inserted_text_is_not_too_long_for_a_message(self):
        author = "「From 张三😀」"  # has a length of 11 in UTF-16, which leaves 4085
        for number, (text, kept) in enumerate([
            ("天气！" * 1361 + "天气", "天气！" * 1361 + "天气"), ("天气" * 2048, "天气" * 2042 + "天"),
            ("天气！" + "😀" * 2046, "天气！" + "😀" * 2041), ("天气" + "😀" * 2047, "天气" + "😀" * 2041),
        ]):
            with self.subTest(number):
                await self.save(imported(-5, text, sender_name="张三😀", revision=number))
                _, result = await self.search("天气")
                self.assertEqual(result["input_message_content"]["message_text"], kept + author)


class AnswerTests(BotTestCase):
    """What does not depend on the database."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.start_bot()

    async def test_query_that_asks_for_nothing_costs_nothing(self):
        with patch.object(self.history, "search") as search:
            for words in ["", " ", "!", "a", "A", "Ａ", "？", "1 b", "a ? b"]:
                with self.subTest(words=words):
                    self.assertIsNone(await self.search(words))
        search.assert_not_called()
        self.assertEqual(self.telegram.calls, [])
        for words in ["ab", "猫", "a，b", "😂", "。"]:
            with self.subTest(words=words):
                self.assertIsNotNone(await self.search(words))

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

    async def test_failed_search_is_reported_without_the_query(self):
        for error, title, reason in [
            (TimeoutError(), "搜索用时过长，请换个更具体的关键词", "TimeoutError in "),
            (psycopg.errors.QueryCanceled("天气"), "搜索用时过长，请换个更具体的关键词", "QueryCanceled (57014)"),
            (psycopg.OperationalError("the connection is lost"), "暂时无法搜索，请稍后再试", "OperationalError: the connection is lost"),
            (psycopg.errors.InvalidRegularExpression("invalid: 天气"), "暂时无法搜索，请稍后再试", "InvalidRegularExpression (2201B)"),
            (ValueError("天气"), "暂时无法搜索，请稍后再试", "ValueError in "),
        ]:
            for offset in ["", "1577836800:-1001145141919:7"]:
                with self.subTest(reason, offset=offset), patch.object(self.history, "search", AsyncMock(side_effect=error)):
                    [info] = await self.search("天气", offset=offset)
                    self.assertEqual((info["title"], info["input_message_content"]), (title, {"message_text": "/help"}))
                    [answer] = self.telegram.sent("answerInlineQuery")
                    self.assertEqual((answer["is_personal"], answer["cache_time"]), (True, 0))
                    self.assertNotIn("next_offset", answer)
                    self.assertIn(f"could not search the history: {reason}", self.log.getvalue())
                    self.assertNotIn("天气", self.log.getvalue())

    async def test_answer_that_telegram_rejects_is_logged_without_its_content(self):
        await self.send("今天天气很好")
        self.telegram.errors["answerInlineQuery"] = "Bad Request: cannot parse 今天天气很好"
        await self.search("天气")
        self.assertRegex(self.log.getvalue(), r"\[WARNING\].*an inline query could not be answered: BadRequest in ")
        self.assertNotIn("天气", self.log.getvalue())

    async def test_next_query_of_the_same_user_ends_the_search_before(self):
        other = {**ADMIN, "id": 44}
        self.telegram.results["getChatAdministrators"].append({"status": "creator", "user": other, "is_anonymous": False})
        running, finish = [], asyncio.Event()

        async def search_slowly(chats, query, after):
            running.append(query)
            try:
                await finish.wait()
            finally:
                running.remove(query)
            return Page(messages=[], total=0)

        self.telegram.calls.clear()
        with patch.object(self.history, "search", search_slowly):
            async with asyncio.timeout(5):
                for number, (query, user, expected) in enumerate([
                    ("天", ADMIN, ["天"]), ("雨", other, ["天", "雨"]), ("天气", ADMIN, ["雨", "天气"]), ("天气很", ADMIN, ["雨", "天气很"]),
                ]):
                    self.queue("inline_query", {"id": str(number), "from": user, "query": query, "offset": ""})
                    while running != expected:
                        await asyncio.sleep(0)
                finish.set()
                await self.handled()
        answered = [answer["inline_query_id"] for answer in self.telegram.sent("answerInlineQuery")]
        self.assertCountEqual(answered, ["1", "3"])
        self.assertIsNotNone(await self.search("天气"))


class PickedResultTests(BotTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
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
