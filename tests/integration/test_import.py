"""Import exports into PostgreSQL."""

import asyncio
import contextlib
import io
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fake_export import GROUP_ID, edited, exported, service, write_export
from fake_server import configured
from fake_telegram import BOT_ID, FakeTelegram
from integration.postgres import DatabaseTestCase, make_ready
from test_history_messages import marked
from whaleyeah.__main__ import main
from whaleyeah.features.history import importer
from whaleyeah.features.history.importer import import_history
from whaleyeah.features.history.store import HistoryStore, Version
from whaleyeah.storage import status
from whaleyeah.storage.database import Database
from whaleyeah.storage.status import NotReady, Status, only_tool
from whaleyeah.tg.commands import CommandRule
from whaleyeah.tool import Problem


class ImportTestCase(DatabaseTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.path = Path(self.enterContext(TemporaryDirectory()), "result.json")
        self.database = await self.enterAsyncContext(Database(self.uri))
        self.store = HistoryStore(self.database)
        self.query("TRUNCATE messages, message_originals, feature_state")
        self.query("ALTER SEQUENCE import_number RESTART")

    async def import_messages(self, *messages, complete=False, bots=()):
        """Import messages, and return the report without its first line."""
        write_export(self.path, messages)
        return await self.import_file(complete=complete, bots=bots)

    async def import_file(self, *, complete=False, bots=()):
        self.output = io.StringIO()
        with contextlib.redirect_stdout(self.output):
            self.assertIs(True, await import_history(
                self.database, self.path, chats=[-1002, GROUP_ID], commands=CommandRule(["help"], None), bots=bots, complete=complete,
            ))
        return [" ".join(line.split()) for line in self.output.getvalue().splitlines()[1:]]

    def stored(self, columns="message_id, text"):
        return self.query(f"SELECT {columns} FROM messages ORDER BY chat_id, message_id")


class ImportTests(ImportTestCase):
    async def test_what_is_stored_and_reported(self):
        report = await self.import_messages(
            exported(1, "hello"), exported(2, ["看 ", {"type": "link", "text": "example.com"}], **edited(300)), service(3),
            exported(4, "forwarded", forwarded_from=None), exported(5, "bot", from_id=f"user{BOT_ID}"), exported(6, marked("/help")),
            exported(7, "", photo="photos/1.jpg"), exported(8, "看图", photo="photos/1.jpg"), {"id": 9, "type": "unsupported"},
            bots=[BOT_ID],
        )
        self.assertEqual(report, [
            "The export contains 9 messages:", "3 new", "1 left out: service messages",
            "1 left out: forwarded",
            "1 left out: sent by a bot, as a channel or as the group itself", "1 left out: that are commands for this bot",
            "1 left out: without text or caption", "1 left out: that the version of Telegram Desktop could not export",
        ])
        self.assertEqual(self.stored("chat_id, message_id, kind, text, recorded, revision"), [
            (GROUP_ID, 1, "text", "hello", False, 1), (GROUP_ID, 2, "text", "看 example.com", False, 1),
            (GROUP_ID, 8, "photo", "看图", False, 1),
        ])
        for shown in ("hello", "看", "Member", "Group"):
            self.assertNotIn(shown, self.output.getvalue())

    async def test_names_stay_as_they_are(self):
        """The bot stores them with their spaces too, and the check compares every character."""
        await self.import_messages(exported(1, "hello", **{"from": " Member  Last "}))
        self.assertEqual(self.stored("sender_name"), [(" Member  Last ",)])

    async def test_newer_import(self):
        await self.import_messages(*[exported(number, "old") for number in (1, 2, 3, 4)], exported(5, "edit", **edited(500)))
        report = await self.import_messages(
            exported(1, "old"), exported(2, "new"), exported(3, "", **edited(500)), exported(5, "older"), exported(6, "more"),
        )
        self.assertEqual(report, [
            "The export contains 5 messages:", "1 new", "2 with another text or kind than before",
            "1 newer than before, but with the same text", "1 for which this or a better version is stored already",
        ])
        self.assertEqual(self.stored(), [(1, "old"), (2, "new"), (3, ""), (4, "old"), (5, "edit"), (6, "more")])
        self.assertEqual(self.stored("revision"), [(2,), (2,), (2,), (1,), (1,), (2,)])

    async def test_messages_that_cannot_be_read(self):
        report = await self.import_messages(
            exported(1, "good"), exported(2, "no sender", from_id=...), exported(3, "no id", id=...), 5, exported(3, "good"),
            exported(4, "huge", from_id=f"user{2**70}"), exported(2**70, "huge"), exported(6, "good"),
        )
        self.assertEqual(report, [
            "The export contains 8 messages:", "3 new",
            f"5 cannot be read: message 2, a message without an id, a message without an id, message {2**70}, message 4",
        ])
        self.assertEqual(self.stored(), [(1, "good"), (3, "good"), (6, "good")])

    async def test_batches(self):
        messages = [exported(number, str(number)) for number in range(1, 26)]
        batches = []
        save = HistoryStore.save

        async def remember(store, versions):
            batches.append(len(versions))
            return await save(store, versions)

        with patch.object(importer, "BATCH", 10), patch.object(HistoryStore, "save", remember):
            report = await self.import_messages(*messages)
        self.assertEqual((batches, report), ([10, 10, 5], ["The export contains 25 messages:", "25 new"]))
        self.assertEqual(self.stored(), [(number, str(number)) for number in range(1, 26)])

    async def test_statistics_are_up_to_date_afterwards(self):
        await self.import_messages(*[exported(number, "text") for number in range(1, 31)])
        self.assertEqual(self.query("SELECT reltuples FROM pg_class WHERE relname = 'messages'"), [(30,)])

    async def test_file_that_is_replaced_meanwhile(self):
        """The messages come from the export whose chat was checked, not from another one that has its name now."""
        write_export(self.path, [exported(1, "right")])
        other = self.path.with_name("other.json")
        write_export(other, [exported(2, "wrong")], chat_id=-1003)
        next_import = HistoryStore.next_import

        async def replace(store):
            other.replace(self.path)
            return await next_import(store)

        with patch.object(HistoryStore, "next_import", replace):
            await self.import_file()
        self.assertEqual(self.stored(), [(1, "right")])

    async def test_empty_export(self):
        with self.assertRaisesRegex(Problem, "contains no messages"):
            await self.import_messages()


class EarlyMessageTests(ImportTestCase):
    """Messages from before the group became a supergroup have negative ids, which differ between accounts."""

    async def test_they_are_left_out_by_default(self):
        report = await self.import_messages(exported(-2, "early"), service(-1), exported(1, "late"))
        self.assertEqual(report, [
            "The export contains 3 messages:", "1 new", "1 left out: service messages",
            "1 from before the group became a supergroup, instead of 0 before:",
            "1 left out: from before the group became a supergroup, which need --complete",
        ])
        self.assertEqual(self.stored(), [(1, "late")])

    async def test_complete_export_replaces_them(self):
        await self.store.save([Version(
            chat_id=-1002, message_id=-1, sender_id=1, sender_name="Other", sent_at=status.datetime.now().astimezone(), edited_at=None,
            recorded=False, revision=1, kind="text", text="other chat",
        )])
        await self.import_messages(exported(-3, "a"), exported(-2, "b"), exported(1, "late"), complete=True)
        report = await self.import_messages(exported(-9, "c"), exported(-8, "d"), exported(-2, "e"), exported(2, "f"), complete=True)
        self.assertEqual(report, [
            "The export contains 4 messages:", "1 new", "3 from before the group became a supergroup, instead of 2 before:", "3 new",
        ])
        self.assertEqual(self.stored(), [(-9, "c"), (-8, "d"), (-2, "e"), (1, "late"), (2, "f"), (-1, "other chat")])

    async def test_export_without_them_is_not_complete(self):
        await self.import_messages(exported(-3, "early"), complete=True)
        with self.assertRaisesRegex(Problem, "1 messages from before .* not complete"):
            await self.import_messages(exported(1, "late"), complete=True)
        self.assertEqual(self.stored(), [(-3, "early"), (1, "late")])

    async def test_export_that_cannot_be_read_completely(self):
        """What cannot be read may be one of the early messages, which would be gone then."""
        await self.import_messages(exported(-3, "a"), exported(-2, "b"), complete=True)
        for unreadable in (exported(-2, "b", from_id="userx"), exported(5, "x", from_id="bot7"), exported(-2, "b", from_id=str(2**70)),
                           exported(-2, "b", from_id=f"user{2**70}")):  # PostgreSQL refuses the last one.
            with self.subTest(unreadable["from_id"]):
                with self.assertRaisesRegex(Problem, f"2 messages .* cannot be read: message {unreadable["id"]}. They stay"):
                    await self.import_messages(exported(-3, "new"), unreadable, exported(1, "late"), complete=True)
                self.assertEqual(self.stored(), [(-3, "a"), (-2, "b"), (1, "late")])
        self.query("DELETE FROM messages WHERE message_id < 0")  # Nothing can be lost now.
        await self.import_messages(exported(-3, "new"), unreadable, complete=True)
        self.assertEqual(self.stored(), [(-3, "new"), (1, "late")])

    async def test_interrupted_import(self):
        old = [exported(-number, "old") for number in (3, 2)]
        new = [*[exported(-number, "new") for number in (40, 30, 20)], *[exported(number, "new") for number in range(1, 30)]]
        await self.import_messages(*old, complete=True)
        write_export(self.path, new)
        whole = self.path.read_text()
        self.path.write_text(whole[:len(whole) * 3 // 4])
        with patch.object(importer, "BATCH", 5):
            with self.assertRaisesRegex(Problem, "damaged or not complete"):
                await self.import_file(complete=True)
            stored = self.stored()
            self.assertEqual(stored[:2], [(-3, "old"), (-2, "old")])  # all or nothing
            self.assertTrue(10 < len(stored) < 31, len(stored))
            self.path.write_text(whole)
            await self.import_file(complete=True)
        interrupted = self.stored()

        self.query("TRUNCATE messages CASCADE")
        await self.import_messages(*new, complete=True)
        self.assertEqual(interrupted, self.stored())


class StatusTests(ImportTestCase):
    async def test_import_withdraws_the_permission_to_start_before_it_changes_anything(self):
        await make_ready(self.database)
        with patch.object(HistoryStore, "save", side_effect=ZeroDivisionError), self.assertRaises(ZeroDivisionError):
            await self.import_messages(exported(1, "hello"))
        self.assertIs((await status.read_status(self.database))[0], Status.UNVERIFIED)

    async def test_running_bot_is_not_disturbed(self):
        await make_ready(self.database)
        await status.check_status(self.database)
        save = HistoryStore.save

        async def save_while_the_bot_restarts(store, versions):
            async with asyncio.timeout(10), Database(self.uri) as bot:
                await status.check_status(bot)
            return await save(store, versions)

        with patch.object(HistoryStore, "save", save_while_the_bot_restarts):
            await self.import_messages(exported(-1, "early"), exported(1, "hello"), complete=True)
        self.assertIs((await status.read_status(self.database))[0], Status.IN_USE)
        self.assertEqual(len(self.stored()), 2)

    async def test_not_at_the_same_time_as_another_tool(self):
        async with Database(self.uri) as other, only_tool(other):
            with self.assertRaisesRegex(NotReady, "Another tool"):
                await self.import_messages(exported(1, "hello"))
        self.assertEqual(self.stored(), [])

    async def test_refused_export_changes_nothing(self):
        await make_ready(self.database)
        write_export(self.path, [exported(1, "hello")], chat_id=-1003)
        with self.assertRaises(Problem):
            await self.import_file()
        self.assertIs((await status.read_status(self.database))[0], Status.READY)


class CommandTests(ImportTestCase):
    """Run the whole command. It starts an event loop itself, so it runs in a thread."""

    async def run_command(self, *options, **settings):
        def run():
            with configured(FakeTelegram(), self.log, **settings) as config, contextlib.redirect_stdout(output):
                try:
                    main(["import-history", "-c", str(config), *options, str(self.path)])
                except SystemExit as end:
                    return end.code

        output, self.log = io.StringIO(), io.StringIO()
        code = await asyncio.to_thread(run)
        return code, output.getvalue()

    async def test_options(self):
        write_export(self.path, [
            exported(-1, "early"), exported(1, "hello"), exported(2, "other bot", from_id="user98"), exported(3, "bot", from_id="user99"),
            exported(4, "this bot", from_id=f"user{BOT_ID}"), exported(5, marked("/ask@any_bot", " me")), exported(6, "/拍 一下"),
        ])
        code, output = await self.run_command(
            "--to", self.uri, "--skip-sender", "98", "--skip-sender", "99", "--complete",
            plugins={"openai": {"command": "ask", "api_key": "x", "model": "x", "whitelist_chat": [1]}},
        )
        self.assertEqual((code, self.log.getvalue()), (0, ""))
        self.assertRegex(output, r"(?s)^Import 1 for the chat -1001145141919:\nThe export contains 7 messages:.*Finished after \d+ s\.\n$")
        self.assertEqual(self.stored(), [(-1, "early"), (1, "hello")])

    async def test_exports_of_several_chats(self):
        chats = {"IWAKU_GROUP_ID": [GROUP_ID, -1002]}
        for chat_id, text in ((GROUP_ID, "one"), (-1002, "two"), (-1002, "two again")):
            write_export(self.path, [exported(-1, f"early {text}"), exported(1, text)], chat_id=chat_id)
            code, output = await self.run_command("--to", self.uri, "--complete", database=chats)
            self.assertEqual(code, 0, output)
        self.assertEqual(self.stored("chat_id, message_id, text"), [
            (GROUP_ID, -1, "early one"), (GROUP_ID, 1, "one"), (-1002, -1, "early two again"), (-1002, 1, "two again"),
        ])
        write_export(self.path, [exported(1, "three")], chat_id=-1003)
        code, output = await self.run_command("--to", self.uri, database=chats)
        self.assertEqual(code, 1)
        self.assertIn(f"This is an export of the chat -1003, but the configuration names {GROUP_ID}, -1002.", output)

    async def test_database_of_the_configuration(self):
        write_export(self.path, [exported(-1, "early"), exported(1, "hello")])
        code, _ = await self.run_command(database={"uri": self.uri})
        self.assertEqual((code, self.stored()), (0, [(1, "hello")]))
