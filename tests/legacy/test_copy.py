"""Copy the old history from a fake MongoDB to PostgreSQL."""

import asyncio
import contextlib
import io
import json
from unittest.mock import patch

from fake_server import configured
from fake_telegram import FakeTelegram
from integration.postgres import DatabaseTestCase
from legacy.fake_mongodb import ADDRESS, FakeMongoDB, document_of, examples, old_import, recorded
from whaleyeah.features.history.store import HistoryStore
from whaleyeah.legacy.history import mongodb
from whaleyeah.legacy.history.__main__ import main
from whaleyeah.legacy.history.copying import copy, read_document
from whaleyeah.legacy.history.mongodb import old_history
from whaleyeah.storage import status
from whaleyeah.storage.database import Database
from whaleyeah.storage.status import NotReady, Status, only_tool
from whaleyeah.tg.commands import NON_ASCII, CommandRule


GROUP_ID = -1001145141919


class MoveTestCase(DatabaseTestCase):
    """An old history in a fake MongoDB and empty tables."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.mongodb = FakeMongoDB()
        self.enterContext(self.mongodb.installed())
        self.database = await self.enterAsyncContext(Database(self.uri))
        self.query("TRUNCATE messages, message_originals, feature_state")

    async def copy(self):
        """Copy the documents, and return the report without its first line."""
        self.output = io.StringIO()
        with contextlib.redirect_stdout(self.output):
            async with old_history(ADDRESS, "whaleyeah") as source:
                self.assertIs(True, await copy(
                    source, self.database, chats=[GROUP_ID, -1002], commands=CommandRule(["help", "gemini", NON_ASCII], None),
                ))
        return [" ".join(line.split()) for line in self.output.getvalue().splitlines()[1:]]

    async def status(self):
        return (await status.read_status(self.database))[0]

    def stored(self, columns="message_id, text"):
        return self.query(f"""
            SELECT {columns} FROM messages LEFT JOIN message_originals AS o USING (chat_id, message_id) ORDER BY chat_id, message_id
        """)


class CopyTests(MoveTestCase):
    async def test_shapes_of_the_past(self):
        self.mongodb.insert(*[example["document"] for example in examples()])
        report = await self.copy()
        self.assertEqual(report, [
            "MongoDB contains 29 documents:", "5 new", "5 for which this or a better version is stored already",
            "7 left out: imported by the old script, a new export replaces them", "5 left out: that are commands for this bot",
            "2 left out: forwarded", "2 left out: from chats that are not configured",
            "2 left out: sent by a bot, as a channel or as the group itself", "1 left out: sent through an inline bot",
        ])
        self.assertEqual(self.stored("message_id, kind, text, sender_name, recorded, messages.revision, o.revision"), [
            (1, "text", "今天天气很好，数据库迁移完成了", "李雷 Li", True, 1000, 1000),
            (5, "photo", "看图 数据库迁移", "李雷 Li", True, 1004, 1004),
            (18, "text", "改过的字", "李雷 Li", True, 1018, 1018),
            (21, "text", "回复", "李雷 Li", True, 1022, 1022),
            (23, "other", "付费图", "李雷 Li", True, 0, 0),
        ])
        self.assertNotRegex(self.output.getvalue(), "数据|李雷|改过")

    async def test_original_is_stored_as_it_was_sent(self):
        document = recorded("a\0b \ud83d c", update_id=5, message_id=3, future={"b": 1, "a": 1.50})
        document |= {"text": "not what Telegram sent", "json": document["json"].replace(": ", ":  ")}
        self.mongodb.insert(document)
        await self.copy()
        self.assertEqual(self.stored("data::text"), [(document["json"],)])
        self.assertEqual(self.stored(), [(3, "ab  c")])

    async def test_two_versions(self):
        def edit(text, update_id, **fields):
            return recorded(text, update_id=update_id, kind="edited_message", **fields)

        self.mongodb.insert(
            # the later edit
            edit("1 second edit", 12, message_id=1, edit_date=1600000009), recorded("1 sent", update_id=10, message_id=1),
            edit("1 first edit", 11, message_id=1, edit_date=1600000005),
            # the same second: the higher update id
            edit("2 second edit", 22, message_id=2, edit_date=1600000005), edit("2 first edit", 21, message_id=2, edit_date=1600000005),
            # The first documents have none: the one that was stored later.
            *[document_of(sent := json.loads(edit(text, 0, message_id=3, edit_date=1600000005)["json"])["edited_message"], sent)
              for text in ("3 first edit", "3 second edit")],
        )
        await self.copy()
        self.assertEqual(self.stored(), [(1, "1 second edit"), (2, "2 second edit"), (3, "3 second edit")])

    async def test_documents_that_cannot_be_read(self):
        good, wrong = recorded("good", update_id=1, message_id=1), recorded("wrong", update_id=2, message_id=2)
        self.mongodb.insert(
            good, wrong | {"json": "{"}, wrong | {"json": None}, {"text": "secret"}, wrong | {"mid": 5}, wrong | {"json": "5"},
            recorded("NaN", update_id=2, message_id=3, future=float("nan")), recorded("good", update_id=2, message_id=4),
        )
        report = await self.copy()
        self.assertEqual(report[1], "2 new")
        ids = [document["_id"] for document in self.mongodb.documents]
        unreadable = [f"document {ids[index]}" for index in (5, 4, 3, 2, 1)]
        self.assertEqual(report[2], f"6 cannot be read: {", ".join([*unreadable, "message 3"])}")
        self.assertEqual(self.stored(), [(1, "good"), (4, "good")])

    async def test_statistics_are_up_to_date_afterwards(self):
        self.mongodb.insert(*[recorded("text", update_id=number, message_id=number) for number in range(1, 31)])
        await self.copy()
        self.assertEqual(self.query("SELECT reltuples FROM pg_class WHERE relname = 'message_originals'"), [(30,)])


class RepetitionTests(MoveTestCase):
    async def test_copy_replaces_a_rehearsal(self):
        self.mongodb.insert(recorded("one", update_id=1, message_id=1), recorded("two", update_id=2, message_id=2))
        await self.copy()
        self.assertIs(await self.status(), Status.UNVERIFIED)
        self.mongodb.documents.pop(0)
        await self.copy()
        self.assertEqual(self.stored(), [(2, "two")])
        self.assertIn("The tables are empty now", self.output.getvalue())

    async def test_copy_only_adds_after_the_new_bot_has_started(self):
        self.mongodb.insert(recorded("one", update_id=1, message_id=1))
        await self.copy()
        await status.end_verification(self.database, matches=True)
        await status.check_status(self.database)
        self.mongodb.documents.clear()
        self.mongodb.insert(recorded("two", update_id=2, message_id=2))
        await self.copy()
        self.assertEqual(self.stored(), [(1, "one"), (2, "two")])
        self.assertIs(await self.status(), Status.IN_USE)
        self.assertIn("only added", self.output.getvalue())

    async def test_interrupted_copy(self):
        self.mongodb.insert(*[recorded(f"old {number}", update_id=number, message_id=number) for number in range(1, 31)])
        self.mongodb.insert(*[
            recorded(f"edit {number}", update_id=100 + number, message_id=number, kind="edited_message", edit_date=1600000000)
            for number in range(1, 31, 3)
        ])
        await self.copy()
        whole = self.stored("messages::text, o::text")
        await status.end_verification(self.database, matches=True)

        save = HistoryStore.save
        with patch.object(mongodb, "BATCH", 7), patch.object(HistoryStore, "save") as interrupted:
            left = iter([True, True, False])

            async def save_twice(versions):
                if not next(left):
                    raise ZeroDivisionError
                return await save(HistoryStore(self.database), versions)

            interrupted.side_effect = save_twice
            with self.assertRaises(ZeroDivisionError):
                await self.copy()
        self.assertEqual(len(self.stored()), 13)
        self.assertIs(await self.status(), Status.UNVERIFIED)
        await self.copy()
        self.assertEqual(self.stored("messages::text, o::text"), whole)

    async def test_nothing_is_emptied_if_there_is_nothing_to_copy(self):
        self.mongodb.insert(recorded("one", update_id=1, message_id=1))
        await self.copy()
        self.mongodb.documents.clear()
        with self.assertRaisesRegex(Exception, "no messages in the database"):
            await self.copy()
        self.assertEqual(self.stored(), [(1, "one")])

    async def test_not_at_the_same_time_as_another_tool(self):
        self.mongodb.insert(recorded("one", update_id=1, message_id=1))
        async with Database(self.uri) as other, only_tool(other):
            with self.assertRaisesRegex(NotReady, "Another tool"):
                await self.copy()
        self.assertIs(await self.status(), Status.NONE)


class SimultaneousTests(MoveTestCase):
    async def test_old_bot_goes_on_recording(self):
        self.mongodb.insert(*[recorded(str(number), update_id=number, message_id=number) for number in range(1, 21)])
        numbers = iter(range(100, 200))

        def record():
            number = next(numbers)
            self.mongodb.insert(recorded(str(number), update_id=number, message_id=number))

        self.mongodb.on_batch = record
        with patch.object(mongodb, "BATCH", 5):
            await self.copy()
        self.assertEqual([number for number, _ in self.stored()], [*range(1, 21), 100])

    async def test_new_bot_records_meanwhile(self):
        """In every order, the later version stays."""
        self.query("INSERT INTO feature_state VALUES ('history', 'status', '{\"name\": \"in use\", \"since\": \"2026-01-01\"}')")
        versions = {number: [
            recorded(f"{number} sent", update_id=number, message_id=number),
            recorded(f"{number} edited", update_id=1000 + number, message_id=number, kind="edited_message", edit_date=1600000000),
        ] for number in range(1, 200)}
        # The old document of a message is the later one for every second message.
        self.mongodb.insert(*[pair[number % 2] for number, pair in versions.items()])
        store = HistoryStore(self.database)
        live = [read_document(pair[1 - number % 2], [GROUP_ID], CommandRule([], None)) for number, pair in versions.items()]

        async def bot():
            for version in live:
                await store.save([version])

        with patch.object(mongodb, "BATCH", 10):
            await asyncio.gather(self.copy(), bot())
        self.assertEqual(self.stored(), [(number, f"{number} edited") for number in versions])
        self.assertEqual(self.stored("o.revision"), [(1000 + number,) for number in versions])


class CommandTests(MoveTestCase):
    async def test_command(self):
        def run():
            with configured(FakeTelegram(), log, database={"uri": ADDRESS}, plugins=plugins) as config, contextlib.redirect_stdout(output):
                try:
                    main(["copy", "--to", self.uri, "-c", str(config)])
                except SystemExit as end:
                    return end.code

        plugins = {"openai": {"command": "ask", "api_key": "x", "model": "x", "whitelist_chat": [1]}}
        self.mongodb.insert(
            recorded("hello", update_id=1, message_id=1), recorded("/ask@any_bot me", update_id=2, message_id=2), old_import(3, "old"),
            recorded("other", update_id=4, chat={"id": -1002, "type": "supergroup", "title": "Other"}),
        )
        output, log = io.StringIO(), io.StringIO()
        self.assertEqual((await asyncio.to_thread(run), log.getvalue()), (0, ""))
        self.assertRegex(output.getvalue(), r"Finished after \d+ s\.\n$")
        self.assertEqual(self.stored(), [(1, "hello")])
