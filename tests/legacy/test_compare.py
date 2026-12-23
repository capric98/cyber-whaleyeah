"""Check the report that compares the old search with the new one."""

import asyncio
import contextlib
import io
import re
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import jieba

from fake_bot import BotTestCase
from fake_export import GROUP_ID, exported
from fake_server import configured
from fake_telegram import FakeTelegram
from legacy.fake_mongodb import ADDRESS, FakeMongoDB, old_import, recorded
from legacy.move import MoveTestCase
from whaleyeah.features.history.store import HistoryStore
from whaleyeah.features.history.words import trim_tokens
from whaleyeah.legacy.history.__main__ import main
from whaleyeah.legacy.history.comparison import compare
from whaleyeah.legacy.history.mongodb import old_history
from whaleyeah.storage.database import Database
from whaleyeah.storage.status import NotReady, only_tool
from whaleyeah.tool import Problem


def searchable(document):
    """Give a document the words by which the old bot finds it."""
    return document | {"tokens": trim_tokens(jieba.lcut_for_search(document["text"]))}


class CompareTests(MoveTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.queries = self.folder / "queries.txt"
        jieba.setLogLevel("WARNING")

    async def fill(self, *documents, export=()):
        self.mongodb.insert(*map(searchable, documents))
        self.export(exported(9999, "end of the export"), *export)
        await self.copy()
        await self.import_export()

    async def compare(self, *queries, answered=True):
        """Return the sections of the report, without times."""
        self.queries.write_text("\n".join(queries))
        with self.captured_output():
            async with old_history(ADDRESS, "whaleyeah") as source:
                self.assertIs(await compare(source, self.database, str(self.queries), chats=[GROUP_ID]), answered)
        [self.written] = self.folder.glob("compare-*.txt")
        summary, legend, *sections = re.sub(r"[\d,]+ ms", "N ms", self.written.read_text()).strip().split("\n\n")
        self.assertEqual(self.output.getvalue().splitlines()[-2 - summary.count("\n"):-1], self.written.read_text().split("\n\n")[0].splitlines())
        self.summary = summary.splitlines()
        self.assertIn("All times are in UTC", legend)
        self.written.unlink()
        return [section.splitlines() for section in sections]

    async def test_what_only_one_search_finds(self):
        await self.fill(
            recorded("今天天气很好", update_id=1, message_id=1), recorded("天气\n预报", update_id=2, message_id=2),
            recorded("iPhone15 到了", update_id=3, message_id=3), recorded("天气", update_id=4, message_id=4, forward_origin={
                "type": "hidden_user", "date": 1, "sender_user_name": "x"}),
            recorded("a photo of 天气", update_id=5, message_id=5), old_import(6, "天气不错"), old_import(7, "天气很差"),
            recorded("雨天", update_id=9, message_id=9),
            export=[exported(6, "天气不错"), exported(8, "未记录的\n天气"), exported(9, "晴天", edited_unixtime="1600000000")],
        )
        [weather, phone, number, nothing, rain] = await self.compare("天气", "  iphone  ", "", "天气 2024", "!", "雨天")
        self.assertEqual(weather, [
            "=== 天气", "old: 6 messages in N ms; words: 天气", "new: 5 messages in N ms", "both: 4 of the newest 100",
            "only the old search:",
            "  2020-01-01 00:04 4 (not in PostgreSQL): 天气",
            "  2020-01-01 00:00 7 (not in PostgreSQL): 天气很差",
            "only the new search:",
            "  2020-01-01 00:08 8: 未记录的 天气",
        ])
        self.assertEqual(phone, [
            "=== iphone", "old: 0 messages in N ms; words: iphone", "new: 1 messages in N ms", "both: 0 of the newest 100",
            "only the new search:", "  2020-01-01 00:03 3: iPhone15 到了",
        ])
        self.assertEqual(number[1], "old: 6 messages in N ms; it takes the 2024 for the number of a page; words: 天气")
        self.assertEqual(number[2], "new: 5 messages in N ms; none match, these come closest")
        self.assertEqual(nothing[1:3], ["old: 0 messages in N ms; words: none, so it answers nothing", "new: 0 messages in N ms"])
        self.assertEqual(rain[4:], ["only the old search:", "  2020-01-01 00:09 9: 雨天"])  # The text has changed since.
        self.assertEqual(self.summary[:2], [
            "5 queries. The two searches find different messages for 4 of them.",
            "1 needed the second search, because no message matches.",
        ])
        self.assertRegex(self.summary[2], r"^The old search took N ms in the middle, and N ms at most\.$")
        self.assertRegex(self.summary[3], r"^The new search took N ms in the middle, and N ms at most\.$")
        self.assertNotRegex(self.output.getvalue(), "天气|iphone")

    async def test_second_search(self):
        await self.fill(recorded("天气预报说有雨", update_id=1, message_id=1))
        [[_, _, new, *_]] = await self.compare("天气预报说有雪")
        self.assertEqual(new, "new: 1 messages in N ms; none match, these come closest")
        self.assertEqual(self.summary[1], "1 needed the second search, because no message matches.")

    async def test_only_the_newest_are_compared(self):
        """The oldest messages of a full list say nothing about what the other search finds before them."""
        def imported(number, text):
            return old_import(number, text) | {"date": recorded("x", update_id=1, message_id=number)["date"]}

        await self.fill(
            *[recorded("天气 下雨", update_id=number, message_id=number) for number in range(1, 131)],
            *[imported(number, "天气") for number in range(201, 226)], *[imported(number, "下雨") for number in range(401, 404)],
            export=[*[exported(number, "天气") for number in range(301, 304)], *[exported(number, "下雨") for number in range(501, 526)]],
        )
        [section, mirrored] = await self.compare("天气", "下雨")
        self.assertEqual(mirrored[1:4], [
            "old: 133 messages in N ms; words: 下雨", "new: 155 messages in N ms", "both: 75 of the newest 100",
        ])
        self.assertEqual([line.split()[2] for line in mirrored[5:8]], ["403", "402", "401"])
        self.assertEqual(mirrored[8], "only the new search:")
        self.assertEqual((len(mirrored[9:]), mirrored[-1]), (21, "  and 5 more"))
        self.assertEqual(section[1:4], [
            "old: 155 messages in N ms; words: 天气", "new: 133 messages in N ms", "both: 75 of the newest 100",
        ])
        old, new = section.index("only the old search:"), section.index("only the new search:")
        self.assertEqual(len(section[old + 1:new]), 21)
        self.assertRegex(section[old + 1], r"225 \(not in PostgreSQL\): 天气$")
        self.assertEqual(section[new - 1], "  and 5 more")
        self.assertEqual([line.split()[2] for line in section[new + 1:]], ["303:", "302:", "301:"])

    async def test_many_results(self):
        await self.fill(*[recorded("天气", update_id=number, message_id=number) for number in range(1, 1011)])
        [section] = await self.compare("天气")
        self.assertEqual(section[1:3], ["old: 1,010 messages in N ms; words: 天气", "new: 1,000 or more messages in N ms"])

    async def test_edited_and_damaged_documents(self):
        document = recorded("天气", update_id=1, message_id=1)
        await self.fill(document, recorded("天气 old", update_id=2, message_id=2), recorded(
            "天气 new", update_id=3, message_id=2, kind="edited_message", edit_date=1600000000), document | {"mid": 5, "json": "{"})
        [section] = await self.compare("天气")
        self.assertEqual(section[1:4], ["old: 4 messages in N ms; words: 天气", "new: 2 messages in N ms", "both: 2 of the newest 100"])
        self.assertEqual(section[4:], ["only the old search:", "  2020-01-01 00:01 5 (not in PostgreSQL): (cannot be read)"])

    async def test_search_that_takes_too_long(self):
        await self.fill(recorded("天气", update_id=1, message_id=1))
        with patch.object(HistoryStore, "search", side_effect=TimeoutError):
            [section] = await self.compare("天气", answered=False)
        self.assertEqual(section[2], "new: 0 messages in N ms; it did not finish in time")
        self.assertEqual(self.summary[-1], "The new search did not finish in time for 1 of them.")

    async def test_problems(self):
        await self.fill(recorded("天气", update_id=1, message_id=1))
        async with old_history(ADDRESS, "whaleyeah") as source:
            for content, pattern in ((None, "cannot be read: No such file"), (b"\xff", "not in UTF-8"), (b"\n \n", "is empty")):
                if content is not None:
                    self.queries.write_bytes(content)
                with self.subTest(pattern), self.assertRaisesRegex(Problem, pattern):
                    await compare(source, self.database, str(self.queries), chats=[GROUP_ID])
            self.queries.write_text("天气")
            self.folder.chmod(0o500)
            self.addCleanup(self.folder.chmod, 0o700)
            with self.assertRaisesRegex(Problem, r"The report .*/compare-\d+-\d+\.txt cannot be written: Permission denied"):
                await compare(source, self.database, str(self.queries), chats=[GROUP_ID])
            self.folder.chmod(0o700)
            async with Database(self.uri) as other, only_tool(other):
                with self.assertRaisesRegex(NotReady, "Another tool"):
                    await compare(source, self.database, str(self.queries), chats=[GROUP_ID])

    async def test_command(self):
        await self.fill(recorded("今天天气很好", update_id=1, message_id=1))
        self.queries.write_text("\N{ZERO WIDTH NO-BREAK SPACE}天气")  # Windows writes this at the beginning.

        def run():
            output, log = io.StringIO(), io.StringIO()
            with configured(FakeTelegram(), log, database={"uri": ADDRESS}) as config, contextlib.redirect_stdout(output):
                with self.assertRaises(SystemExit) as end:
                    main(["compare", "--to", self.uri, str(self.queries), "-c", str(config)])
            return end.exception.code, output.getvalue(), log.getvalue()

        code, output, log = await asyncio.to_thread(run)
        self.assertEqual((code, log), (0, ""), output)
        [report] = self.folder.glob("compare-*.txt")
        self.assertIn(f"The report is in {report}. It contains messages", output)
        self.assertEqual(report.stat().st_mode & 0o777, 0o600)
        self.assertIn("both: 1 of", report.read_text())


class SameSearchTests(BotTestCase):
    async def test_the_old_search_is_that_of_the_bot(self):
        await self.start_bot()
        asked, find = [], self.history.find
        self.history.find = lambda query: asked.append(query) or find(query)
        await self.search("docker 重启天气")

        mongodb = FakeMongoDB()
        mongodb.insert(old_import(1, "x"))
        with mongodb.installed():
            async with old_history(ADDRESS, "whaleyeah") as source:
                await source.search([GROUP_ID], ["docker", "重启", "天气"], 5)
        self.assertEqual(asked, mongodb.queries * 2)  # once for the number, and once for the documents
