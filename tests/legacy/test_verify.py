"""Check that `verify` accepts what is right, and notices everything that is not."""

import asyncio
import contextlib
import json
from datetime import UTC, datetime, timedelta
import io
import threading
from unittest.mock import patch

from psycopg.errors import ReadOnlySqlTransaction

from fake_export import GROUP_ID, edited, exported, service, write_export
from fake_server import configured
from fake_telegram import BOT_ID, MEMBER, FakeTelegram, message
from integration.postgres import make_ready
from legacy.fake_mongodb import ADDRESS, document_of, examples, old_import, recorded
from legacy.move import MoveTestCase, with_sorted_ids
from test_history_messages import marked
from whaleyeah.features.history.store import HistoryStore, Version
from whaleyeah.legacy.history import mongodb, verification
from whaleyeah.legacy.history.__main__ import main
from whaleyeah.legacy.history.tables import tables_at_one_moment
from whaleyeah.storage import status
from whaleyeah.storage.database import Database
from whaleyeah.storage.status import NotReady, Status, only_tool
from whaleyeah.tool import Problem


def too_old(number, chat):
    return (
        f"- {number} recorded documents are newer than the last message in the export of the chat {chat}, so it is old. Export the chat "
        "again, or add --old-export if the old bot has recorded every message since then"
    )


class VerifyTestCase(MoveTestCase):
    async def move(self):
        """A small history that contains every kind of row, copied and imported."""
        self.mongodb.insert(
            recorded("only recorded", update_id=1, message_id=1), recorded("recorded and exported", update_id=2, message_id=2),
            recorded("sent", update_id=3, message_id=3), recorded("edited", update_id=4, message_id=3, kind="edited_message", edit_date=1600000000),
            recorded("later edited", update_id=5, message_id=4), recorded(caption="看图", update_id=6, message_id=5, photo=[{
                "file_id": "f", "file_unique_id": "u", "width": 1, "height": 1,
            }]), old_import(6, "old"),
        )
        self.export(
            exported(-3, "early"), service(9), exported(2, "recorded and exported"), exported(3, "edited", edited_unixtime="1600000000"),
            exported(4, "after the edit", edited_unixtime="1600000005"), exported(5, "看图", photo="x"), exported(6, "only exported"),
            exported(7, marked("/help")),
        )
        await self.copy()
        await self.import_export()

    def assert_reported(self, *lines):
        for line in lines:
            self.assertIn(line, [with_sorted_ids(line) for line in self.report])


class DifferenceTests(VerifyTestCase):
    async def test_everything_is_right(self):
        await self.move()
        self.assertTrue(await self.verify())
        self.assert_reported(
            f"The export of the chat {GROUP_ID} has 8 messages. The first one is -3, sent 2020-01-01 00:03 UTC, the last one 6, "
            "sent 2020-01-01 00:06 UTC.",
            "6 belong into the history", "1 no message, or one that Telegram Desktop does not know", "1 a command, or without text",
            "MongoDB has 7 documents:", "6 belong into the history", "1 imported by the old script",
            "So the tables should have 7 messages: 4 as recorded, 3 as exported.",
            "1 recorded messages are in no export. They are newer, or were deleted, or the export is not complete: 1",
            "The tables have 7 messages. 7 of them are exactly as they should be.",
        )
        self.assertEqual(self.report[-1], "Everything matches. This check was not final, so it does not let the new bot start.")
        self.assertRegex(self.output.getvalue(), r"\n7 searches for words from the messages found \d+ messages without the index.\n")
        self.assertNotRegex(self.output.getvalue(), "Member|Admin|edited\"|看图|only")

    async def test_every_difference_is_noticed(self):
        await self.move()
        self.query("CREATE TABLE right_messages AS SELECT * FROM messages")
        self.query("CREATE TABLE right_originals AS SELECT * FROM message_originals")
        self.addCleanup(self.query, "DROP TABLE right_messages, right_originals")
        columns = "chat_id, message_id, sender_id, sender_name, sent_at, edited_at, recorded, revision, kind, text"

        change = "UPDATE messages SET {} WHERE message_id = {}".format
        change_original = "UPDATE message_originals SET {} WHERE message_id = {}".format
        for statement, reason in (
            ("DELETE FROM messages WHERE message_id = 1", "1 messages are missing: 1"),
            ("DELETE FROM messages WHERE message_id = 6", "1 messages are missing: 6"),
            ("DELETE FROM messages WHERE message_id = -3", "1 messages from before the group became a supergroup are missing: -3"),
            ("DELETE FROM messages", "no search could be tried"),
            ("DELETE FROM messages", "6 messages are missing: 2, 3, 4, 5, 6, 1"),
            (change("text = 'edited '", 3), "1 messages have another text: 3"),
            (change("text = ''", 6), "1 messages have another text: 6"),
            (change("sender_name = 'Other'", 2), "1 messages have another name of the sender: 2"),
            (change("sender_id = 5", 2), "1 messages have another sender: 2"),
            (change("kind = 'text'", 5), "1 messages have another kind: 5"),
            (change("sent_at = sent_at + interval '1 second'", 1), "1 messages have another time: 1"),
            (change("sent_at = sent_at + interval '1 millisecond'", 1), "1 messages have another time: 1"),
            (change("edited_at = '-infinity'", 3), "1 messages have an older version than they should: 3"),
            (change("recorded = false", 2), "1 messages have an older version than they should: 2"),
            (change("revision = 1", 2), "1 messages have an older version than they should: 2"),
            (change("edited_at = now()", 1), "1 messages have a newer version than they should: 1"),
            (change("recorded = true", 6), "1 messages have a newer version than they should: 6"),
            (change("revision = 9", 1), "1 messages have a newer version than they should: 1"),
            (change("message_id = 8", 6), "1 messages should not be there: 8"),
            (change("chat_id = -1002", 6), "1 messages should not be there: 6"),
            (change_original("data = '{}'", 4), "1 messages have another original: 4"),
            (change_original("data = data::jsonb", 4), "1 messages have another original: 4"),
            (change_original("revision = 6", 4), "1 messages have another revision of the original: 4"),
            (change_original("edited_at = now()", 4), "1 messages have another edit time of the original: 4"),
            ("DELETE FROM message_originals WHERE message_id = 4", "1 messages have another original: 4"),
        ):
            with self.subTest(statement):
                self.query("TRUNCATE messages, message_originals")
                self.query(f"INSERT INTO messages ({columns}) SELECT {columns} FROM right_messages")
                self.query("INSERT INTO message_originals SELECT * FROM right_originals")
                self.query("ALTER TABLE message_originals DROP CONSTRAINT message_originals_chat_id_message_id_fkey")
                try:
                    self.query(statement)
                    if "DELETE FROM messages" in statement:
                        self.query("DELETE FROM message_originals AS o WHERE NOT EXISTS (SELECT FROM messages AS m WHERE m.message_id = o.message_id)")
                    self.assertFalse(await self.verify())
                    self.assertIn(f"- {reason}", self.report)
                finally:
                    self.query("TRUNCATE message_originals")
                    self.query("ALTER TABLE message_originals ADD FOREIGN KEY (chat_id, message_id) REFERENCES messages ON DELETE CASCADE")

    async def test_the_index(self):
        await self.move()
        self.query("UPDATE pg_index SET indisvalid = false WHERE indexrelid = 'messages_search'::regclass")
        self.assertFalse(await self.verify())
        self.assert_reported("- the index messages_search is missing or damaged")
        self.query("DROP INDEX messages_search")
        self.assertFalse(await self.verify())
        self.assert_reported("- the index messages_search is missing or damaged")
        # An index that lacks some messages.
        self.query("CREATE INDEX messages_search ON messages USING gin (search_keys(text)) WHERE text <> 'only recorded'")
        self.query("UPDATE pg_index SET indpred = NULL WHERE indexrelid = 'messages_search'::regclass")
        try:
            self.assertFalse(await self.verify())
            self.assertRegex(self.output.getvalue(), r"- a search found \d+ messages with the index, but \d+ without it")
        finally:
            self.query("DROP INDEX messages_search")
            self.query("CREATE INDEX messages_search ON messages USING gin (search_keys(text)) WITH (fastupdate = off)")

    async def test_two_versions_with_the_same_rank(self):
        """The first documents have no update id. The one that was stored later has to win."""
        sent = [
            {"message_id": 1, "date": 1577836860, "edit_date": 1600000000, "chat": {"id": GROUP_ID, "type": "supergroup"}, "text": text,
             "from": {"id": 43, "is_bot": False, "first_name": name}} for text, name in (("first", "Old"), ("second", "New"))
        ]
        self.mongodb.insert(*[document_of(message, message) for message in sent])
        self.export(exported(1, "exported", edited_unixtime="1600000000"))
        await self.copy()
        await self.import_export()
        self.assertEqual(self.stored("text, sender_name"), [("second", "New")])
        self.assertTrue(await self.verify())
        self.query("UPDATE messages SET text = 'first'")
        self.assertFalse(await self.verify())

    async def test_shapes_of_the_past(self):
        self.mongodb.insert(*[example["document"] for example in examples()])
        # The last one has the same id as an old import by chance: every account numbers the early messages in its own way.
        self.export(exported(101, "今天天气很好"), exported(-999999890, "unrelated"))
        await self.copy()
        await self.import_export()
        self.assertTrue(await self.verify())
        self.assert_reported(
            "13 belong into the history", "7 imported by the old script", "2 in chats that are not configured",
            "So the tables should have 10 messages: 8 as recorded, 2 as exported.",
            "4 documents of old imports have no message in an export, and stay behind: 102, 103, 103, 104",
            "1 documents of old imports are from before the group became a supergroup, and stay behind. "
            "The export may have them with other ids: -999999890",
        )

    async def test_bots_that_the_import_leaves_out(self):
        self.mongodb.insert(recorded("hello", update_id=1, message_id=1))
        self.export(exported(1, "hello"), exported(2, "other", from_id="user99"), exported(3, "this", from_id=f"user{BOT_ID}"))
        await self.copy()
        await self.import_export(bots=[99])
        self.assertTrue(await self.verify(bots=[99]))
        self.assertFalse(await self.verify())
        self.assert_reported("- 1 messages are missing: 2")

    async def test_bots_that_the_import_should_have_left_out(self):
        """MongoDB knows who is a bot, by what was sent by it or through it, or by replies to that.

        The placeholders for channels do not matter.
        """
        def bot(number):
            return {"id": number, "is_bot": True, "first_name": "Bot"}

        self.mongodb.insert(
            recorded("hello", update_id=1, message_id=1), recorded("a", update_id=2, message_id=2, sender=bot(98)),
            recorded("b", update_id=3, message_id=4, reply_to_message=message("c", sender=bot(99), message_id=3)),
            recorded("d", update_id=4, message_id=5, sender=bot(136817688)), recorded("e", update_id=5, message_id=6, sender=bot(97)),
            recorded("g", update_id=6, message_id=8, via_bot=bot(96)),
        )
        self.export(exported(1, "hello"), exported(2, "a", from_id="user98"), exported(3, "c", from_id="user99"), exported(4, "b"),
                    exported(5, "d", from_id="channel5"), exported(7, "f", from_id="user99"), exported(8, "g", via_bot="@bot"),
                    exported(9, "h", from_id="user96"))
        await self.copy()
        await self.import_export()
        self.assertFalse(await self.verify())
        self.assertEqual(self.report[-2:], [
            "NOT EVERYTHING IS RIGHT:",
            "- 4 exported messages are from other bots. Begin again with copy, and give import-history and verify the options "
            "--skip-sender 96 --skip-sender 98 --skip-sender 99",
        ])
        await self.copy()
        await self.import_export(bots=[96, 98, 99])
        self.assertTrue(await self.verify(bots=[96, 98, 99], final=True))


class SourceTests(VerifyTestCase):
    """What the sources lack must not look as if everything matched."""

    async def test_unreadable_documents_and_messages(self):
        good = recorded("good", update_id=1, message_id=1)
        self.mongodb.insert(good, good | {"json": "{"}, good | {"mid": 7})
        self.export(exported(1, "good"), exported(2, "bad", from_id=...), "bad", exported(3, "bad", type="news"),
                    exported(4, "bad", from_id=...) | {"id": "secret text"})
        await self.copy()
        await self.import_export()
        self.assertFalse(await self.verify())
        _, first, second = [document["_id"] for document in self.mongodb.documents]
        self.assert_reported(
            "4 cannot be read", "2 cannot be read",
            "Cannot be read: exported message 2, exported message without an id, exported message 3, exported message without an id, "
            f"document {first}, document {second}",
            "- 6 documents or messages cannot be read, but 0 are accepted",
        )
        self.assertFalse(await self.verify(accepted=5))
        self.assertTrue(await self.verify(accepted=6))

    async def test_optional_fields_that_are_null(self):
        """PTB takes them for missing, so these documents are copied, and are not unreadable for the check either."""
        reply = message("before", message_id=9) | {"from": None, "via_bot": None}
        self.mongodb.insert(
            recorded("hello", update_id=1, message_id=1, reply_to_message=None), recorded("hello", update_id=2, message_id=2, reply_to_message=reply),
        )
        self.export(exported(1, "hello"), exported(2, "hello"))
        self.assertIn("2 new", await self.copy())
        await self.import_export()
        self.assertTrue(await self.verify(), self.report)

    async def test_messages_that_the_export_leaves_out(self):
        """The recorded version stays, and is not reported as missing in the export. Nor are old imports of other chats."""
        self.mongodb.insert(recorded("hello", update_id=1, message_id=1), old_import(2, "old"), old_import(3, "old", chat_id=5))
        self.export(exported(1, "hello", via_bot="@gif"), exported(2, "old", via_bot="@gif"), exported(4, "x"))
        await self.copy()
        await self.import_export()
        self.assertTrue(await self.verify())
        self.assertNotRegex(self.output.getvalue(), "in no export|no message in an export")

    async def test_old_imports_with_the_short_and_the_full_id_of_the_chat(self):
        self.mongodb.insert(
            recorded("hello", update_id=1, message_id=1), old_import(2, "short"), old_import(3, "full", chat_id=GROUP_ID),
            old_import(-4, "early", chat_id=GROUP_ID), old_import(5, "exported", chat_id=GROUP_ID),
        )
        self.export(exported(1, "hello"), exported(5, "exported"))
        await self.copy()
        await self.import_export()
        self.assertTrue(await self.verify())
        self.assert_reported(
            "2 documents of old imports have no message in an export, and stay behind: 2, 3",
            "1 documents of old imports are from before the group became a supergroup, and stay behind. "
            "The export may have them with other ids: -4",
        )

    async def test_accounts_without_a_name(self):
        """PTB gives them None as a name. They must be stored, and the check has to know the names by itself."""
        accounts = [{"first_name": ""}, {"first_name": "", "last_name": "Li"}, {"first_name": "\0"}]
        self.mongodb.insert(*[
            recorded("hello", update_id=number, message_id=number, sender=MEMBER | account) for number, account in enumerate(accounts, 1)
        ])
        self.export(exported(1, "hello", **{"from": None}), exported(4, "gone", **{"from": None}))
        await self.copy()
        await self.import_export()
        self.assertEqual(self.stored("message_id, sender_name"), [(1, "Deleted Account"), (2, "Li"), (3, ""), (4, "Deleted Account")])
        self.assertTrue(await self.verify())
        for message_id, name in ((1, ""), (2, "Deleted Account"), (4, "Member")):
            with self.subTest(message_id):
                [[before]] = self.query("SELECT sender_name FROM messages WHERE message_id = %s", message_id)
                self.query("UPDATE messages SET sender_name = %s WHERE message_id = %s", name, message_id)
                self.assertFalse(await self.verify())
                self.assert_reported(f"- 1 messages have another name of the sender: {message_id}")
                self.query("UPDATE messages SET sender_name = %s WHERE message_id = %s", before, message_id)

    async def test_documents_that_can_be_read_but_not_stored(self):
        """They are counted, and all others of the same batch are stored."""
        good = [recorded("hello", update_id=number, message_id=number) for number in range(1, 8)]

        def changed(document, *place, value):
            content = json.loads(document["json"])
            part = content
            for name in place[:-1]:
                part = part[name]
            part[place[-1]] = value
            return document | {"json": json.dumps(content)}

        self.mongodb.insert(
            good[0], changed(good[1], "update_id", value=None), changed(good[2], "message", "date", value=None), good[3],
            changed(good[4] | {"mid": None}, "message", "message_id", value=None),
            changed(good[5] | {"from": None}, "message", "from", "id", value=None), good[6],
        )
        self.export(exported(1, "hello"))
        report = await self.copy()
        self.assertIn("3 new", report)
        self.assertRegex("\n".join(report), r"4 cannot be read: (message (2|3|6|None)(, )?){4}")
        await self.import_export()
        self.assertEqual([message_id for message_id, in self.stored("message_id")], [1, 4, 7])
        self.assertFalse(await self.verify())
        self.assert_reported("- 4 documents or messages cannot be read, but 0 are accepted")
        self.assertTrue(await self.verify(accepted=4))

    async def test_history_without_recorded_messages(self):
        self.mongodb.insert(old_import(1, "old"), recorded("other", update_id=1, chat={"id": 5, "type": "private"}))
        self.export(exported(1, "hello"))
        await self.copy()
        await self.import_export()
        self.assertFalse(await self.verify())
        self.assert_reported("- MongoDB has no recorded message of any configured chat")

    async def test_documents_that_do_not_arrive(self):
        await self.move()
        with patch.object(mongodb.OldHistory, "count", return_value=8):
            self.assertFalse(await self.verify())
        self.assert_reported("- MongoDB has 1 more documents than it has delivered")

    async def test_wrong_exports(self):
        await self.move()
        for messages, header, pattern in (
            ([exported(1, "x")], {"chat_id": -1002}, "chat -1002, which is not configured"),
            ([service(1)], {}, "no message that belongs into the history"),
            ([exported(1, "x")], {"type": "private_group"}, "not the export of a supergroup"),
        ):
            write_export(self.path, messages, **header)
            with self.subTest(pattern), self.assertRaisesRegex(Problem, pattern):
                await self.verify()
        self.path.unlink()
        with self.assertRaisesRegex(Problem, "cannot be opened: No such file"):
            await self.verify()

    async def test_old_export(self):
        self.mongodb.insert(*[recorded("hello", update_id=number, message_id=number) for number in range(1, 13)])
        for last, matches in ((2, True), (1, False)):  # Somebody may have deleted the last ten messages.
            self.export(exported(last, "hello"))
            await self.copy()
            await self.import_export()
            self.assertTrue(await self.verify())
            self.assertEqual(await self.verify(final=True), matches)
        self.assert_reported(too_old(11, GROUP_ID))

    async def move_with_an_old_export(self):
        """The export ends with message 2, and the bot has recorded 12 messages since then."""
        self.mongodb.insert(*[recorded("hello", update_id=number, message_id=number) for number in (1, 2, 4, 3, *range(5, 15))])
        self.export(exported(1, "hello"), exported(2, "hello"))
        await self.copy()
        await self.import_export()

    async def test_old_export_that_is_enough(self):
        await self.move_with_an_old_export()
        self.assertFalse(await self.verify(final=True))
        self.assertEqual(self.report[-1], too_old(12, GROUP_ID))
        newer = (
            f"12 recorded documents are newer than the last message in the export of the chat {GROUP_ID}. "
            "The first of them is message 3, sent 2020-01-01 00:03 UTC."
        )
        self.assertTrue(await self.verify(old_export=True))
        self.assert_reported(newer)
        self.assertIs(await self.status(), Status.UNVERIFIED)
        self.assertTrue(await self.verify(final=True, old_export=True))
        self.assert_reported(newer)
        self.assertIs(await self.status(), Status.READY)

        self.export(exported(14, "hello"))
        await self.import_export()
        self.assertTrue(await self.verify(final=True, old_export=True))
        self.assert_reported(f"0 recorded documents are newer than the last message in the export of the chat {GROUP_ID}.")

    async def test_old_export_excuses_nothing_else(self):
        """A single other failure is enough to keep the new bot from starting."""
        async def assert_refused(*failures):
            self.assertFalse(await self.verify(final=True, old_export=True))
            self.assertCountEqual([line[2:] for line in self.report if line.startswith("- ")], failures)
            self.assertIs(await self.status(), Status.UNVERIFIED)

        await self.move_with_an_old_export()
        self.query("UPDATE messages SET text = 'x' WHERE message_id = 14")
        await assert_refused("1 messages have another text: 14")
        self.query("DELETE FROM messages WHERE message_id = 14")
        await assert_refused("1 messages are missing: 14")

        await self.copy()
        await self.import_export()
        self.mongodb.insert({"bad": 1})
        unreadable = "1 documents or messages cannot be read, but 0 are accepted"
        await assert_refused(unreadable)
        self.mongodb.clock = datetime.now(UTC) + timedelta(seconds=1)
        self.mongodb.insert(recorded("later", update_id=21, message_id=15))
        await assert_refused(
            unreadable, "1 documents are newer than the beginning of the copy, so the old bot was still running", "1 messages are missing: 15",
        )


class SeveralChatsTests(VerifyTestCase):
    """The same message ids occur in every chat."""

    OTHER, NEW, UNKNOWN = CHATS = (-1002, -1003, -1004)  # the new one is not in MongoDB, and the unknown one is nowhere

    async def move(self):
        def document(text, message_id, chat, **fields):
            return recorded(text, update_id=message_id, message_id=message_id, chat={"id": chat, "type": "supergroup", "title": "x"}, **fields)

        self.mongodb.insert(
            document("one", 1, GROUP_ID), document("two", 1, self.OTHER), *[document("many", number, self.OTHER) for number in range(2, 30)],
            old_import(2, "old", chat_id=-self.OTHER - 10**12),
        )
        self.other, self.new = [self.path.with_name(name) for name in ("other.json", "new.json")]
        self.export(exported(-1, "early one"), exported(1, "one"), exported(2, "missed one"))
        write_export(self.other, [
            exported(-1, "early two"), exported(1, "two again", **edited(100)), exported(29, "many"), exported(30, "missed two"),
        ], chat_id=self.OTHER)
        write_export(self.new, [exported(-1, "early three"), exported(1, "three")], chat_id=self.NEW)
        self.chats = [GROUP_ID, *self.CHATS]
        await self.copy(chats=self.chats)
        for path in (self.path, self.other, self.new):
            await self.import_export(path, chats=self.chats)

    async def test_one_export_for_each_chat(self):
        await self.move()
        self.assertTrue(await self.verify(self.path, self.other, self.new, chats=self.chats, final=True), self.output.getvalue())
        self.assertIs(await self.status(), Status.READY)
        self.assert_reported(
            f"The export of the chat {self.OTHER} has 4 messages. The first one is -1, sent 2020-01-01 00:01 UTC, the last one 30, "
            "sent 2020-01-01 00:30 UTC.",
            f"There is no export of the chat {self.UNKNOWN}.",
            f"MongoDB has no recorded message of the chat {self.NEW}, {self.UNKNOWN}.",
            "1 documents of old imports have no message in an export, and stay behind: 2",
            "The tables have 36 messages. 36 of them are exactly as they should be.",
        )

    async def test_differences_in_every_chat_are_noticed(self):
        await self.move()
        for chat in (GROUP_ID, self.OTHER, self.NEW):
            with self.subTest(chat):
                self.query("UPDATE messages SET text = text || '!' WHERE chat_id = %s AND message_id = 1", chat)
                self.assertFalse(await self.verify(self.path, self.other, self.new, chats=self.chats))
                self.assert_reported("- 1 messages have another text: 1")
                self.query("UPDATE messages SET text = rtrim(text, '!') WHERE chat_id = %s", chat)
        self.assertTrue(await self.verify(self.path, self.other, self.new, chats=self.chats))

    async def test_forgotten_export(self):
        await self.move()
        self.assertFalse(await self.verify(self.path, self.new, chats=self.chats))
        self.assert_reported(
            f"There is no export of the chat {self.UNKNOWN}.",
            f"- MongoDB has messages of the chat {self.OTHER}, but there is no export of it",
            "- 2 messages should not be there: -1, 30", "- 1 messages have a newer version than they should: 1",
        )

    async def test_chat_that_was_not_exported_at_all(self):
        """The tables match, but nobody knows what the old bot has missed."""
        for name, document in {
            "recorded": recorded("two", update_id=2, chat={"id": self.OTHER, "type": "supergroup", "title": "x"}),
            "old import": old_import(1, "old", chat_id=-self.OTHER - 10**12),
            "old import with the full id": old_import(1, "old", chat_id=self.OTHER),
        }.items():
            with self.subTest(name):
                self.mongodb.documents.clear()
                self.mongodb.insert(recorded("one", update_id=1, message_id=1), document)
                self.export(exported(1, "one"))
                await self.copy()
                await self.import_export()
                self.assertFalse(await self.verify(chats=[GROUP_ID, self.OTHER]))
                self.assertEqual(
                    [line for line in self.report if line.startswith("- ")],
                    [f"- MongoDB has messages of the chat {self.OTHER}, but there is no export of it"],
                )

    async def test_last_import_of_each_chat(self):
        """Once the new bot has used the tables, a row may come from an import before the last one of the same chat."""
        await self.move()
        await make_ready(self.database)
        await status.begin_use(self.database)
        write_export(self.other, [exported(-1, "early two"), exported(1, "two again", **edited(100)), exported(29, "many")], chat_id=self.OTHER)
        await self.import_export(self.other, chats=self.chats)
        self.assertTrue(await self.verify(self.path, self.other, self.new, chats=self.chats), self.report)
        self.assert_reported("1 messages come from an import before the last one: 30")
        write_export(self.new, [exported(-1, "early three")], chat_id=self.NEW)  # not what has been imported
        self.assertFalse(await self.verify(self.path, self.other, self.new, chats=self.chats))
        self.assert_reported("- 1 messages should not be there: 1")

    async def test_two_exports_of_one_chat(self):
        await self.move()
        with self.assertRaisesRegex(Problem, f"There are two exports of the chat {GROUP_ID}"):
            await self.verify(self.path, self.other, self.path, chats=self.chats)

    async def test_old_export_of_one_chat(self):
        await self.move()
        write_export(self.other, [exported(-1, "early two"), exported(1, "two again", **edited(100))], chat_id=self.OTHER)
        self.assertFalse(await self.verify(self.path, self.other, self.new, chats=self.chats, final=True))
        self.assert_reported(too_old(28, self.OTHER))
        await self.copy(chats=self.chats)
        for export in (self.path, self.other, self.new):
            await self.import_export(export, chats=self.chats)
        options = {"chats": self.chats, "final": True, "old_export": True}
        self.assertTrue(await self.verify(self.path, self.other, self.new, **options), self.report)
        self.assert_reported(
            f"0 recorded documents are newer than the last message in the export of the chat {GROUP_ID}.",
            f"28 recorded documents are newer than the last message in the export of the chat {self.OTHER}. "
            "The first of them is message 2, sent 2020-01-01 00:02 UTC.",
        )
        self.assertFalse(await self.verify(self.path, self.new, **options))
        self.assert_reported(f"- MongoDB has messages of the chat {self.OTHER}, but there is no export of it")
        self.query("UPDATE messages SET text = 'x' WHERE chat_id = %s AND message_id = 29", self.OTHER)
        self.assertFalse(await self.verify(self.path, self.other, self.new, **options))
        self.assert_reported("- 1 messages have another text: 29")


class OldBotTests(VerifyTestCase):
    """The old bot goes on recording between the copy and the check."""

    async def record_later(self):
        await self.move()
        self.mongodb.clock = datetime.now(UTC) + timedelta(seconds=1)
        self.mongodb.insert(recorded("new", update_id=10, message_id=10))
        edit = recorded("edited again", update_id=11, message_id=2, kind="edited_message", edit_date=int(self.mongodb.clock.timestamp()))
        self.mongodb.documents[1] |= {"json": edit["json"], "text": "edited again"}  # An edit replaces the document.

    async def test_rehearsal(self):
        await self.record_later()
        self.assertTrue(await self.verify())
        self.assert_reported("2 were recorded since the copy, and are missing or older in the tables: 2, 10")

    async def test_document_of_the_second_in_which_the_copy_began(self):
        await self.move()
        _, copied_at = await status.read_status(self.database)
        self.mongodb.clock = copied_at.replace(microsecond=0)
        self.mongodb.insert(recorded("new", update_id=10, message_id=10))
        self.assertTrue(await self.verify())
        self.assert_reported("1 were recorded since the copy, and are missing or older in the tables: 10")

    async def test_other_differences_are_still_noticed(self):
        await self.record_later()
        self.query("UPDATE messages SET text = 'x' WHERE message_id = 1")
        self.assertFalse(await self.verify())
        self.assert_reported("- 1 messages have another text: 1")

    async def test_later_documents_excuse_only_older_versions(self):
        self.mongodb.clock = datetime.now(UTC) + timedelta(seconds=5)
        await self.move()  # All documents count as recorded since the copy, although the tables have them.
        self.assertTrue(await self.verify())
        # Of the text the export has the best version, so only the original is older in the tables now.
        self.mongodb.insert(recorded("edit", update_id=20, message_id=4, kind="edited_message", edit_date=1600000001))
        self.assertTrue(await self.verify())
        self.assert_reported("1 were recorded since the copy, and are missing or older in the tables: 4")
        for change, reason in (
            ("messages SET text = 'x' WHERE message_id = 1", "- 1 messages have another text: 1"),
            ("messages SET text = 'x' WHERE message_id = 4", "- 1 messages have another text: 4"),
            ("messages SET edited_at = now() WHERE message_id = 1", "- 1 messages have a newer version than they should: 1"),
            ("message_originals SET data = '{}' WHERE message_id = 1", "- 1 messages have another original: 1"),
        ):
            with self.subTest(change):
                table = change.partition(" ")[0]
                self.query(f"CREATE TABLE before AS SELECT * FROM {table}")
                self.query(f"UPDATE {change}")
                self.assertFalse(await self.verify())
                self.assert_reported(reason)
                columns = "text = b.text, edited_at = b.edited_at" if table == "messages" else "data = b.data"
                self.query(f"UPDATE {table} AS m SET {columns} FROM before AS b WHERE m.message_id = b.message_id")
                self.query("DROP TABLE before")

    async def test_final_check(self):
        await self.record_later()
        self.assertFalse(await self.verify(final=True))
        self.assert_reported("- 2 documents are newer than the beginning of the copy, so the old bot was still running", "- 1 messages are missing: 10",
                             "- 1 messages have an older version than they should: 2")

    async def test_final_check_even_if_the_copy_has_them(self):
        self.mongodb.clock = datetime.now(UTC) + timedelta(seconds=5)
        await self.move()
        self.assertTrue(await self.verify())
        self.assertFalse(await self.verify(final=True))


class NewBotTests(VerifyTestCase):
    """The new bot has run, then the old one again, and the move is repeated."""

    async def live(self, message_id, sent, *, revision, edited_at=None, original=None, **fields):
        document = recorded(sent, update_id=revision, message_id=message_id, kind="edited_message" if edited_at else "message",
                            **({"edit_date": edited_at} if edited_at else {}))
        version = {
            "chat_id": GROUP_ID, "message_id": message_id, "sender_id": 43, "sender_name": "Member",
            "sent_at": datetime.fromtimestamp(1577836800 + 60 * message_id, UTC), "recorded": True, "revision": revision, "kind": "text",
            "edited_at": datetime.fromtimestamp(edited_at, UTC) if edited_at else None, "text": sent,
            "original": original or document["json"],
        }
        await HistoryStore(self.database).save([Version(**version | fields)])

    async def used(self):
        await self.move()
        await make_ready(self.database)
        await status.begin_use(self.database)

    async def test_what_the_new_bot_has_recorded(self):
        await self.used()
        await self.live(20, "new message", revision=100)
        await self.live(1, "new edit", revision=101, edited_at=1700000000)
        await self.live(6, "edit of an imported one", revision=102, edited_at=1700000000)
        await self.live(21, "", revision=103, edited_at=1700000000, original=recorded(
            "/help", update_id=103, message_id=21, kind="edited_message", edit_date=1700000000)["json"])
        await self.live(22, "/help@other_bot x", revision=104)
        self.assertTrue(await self.verify())
        self.assert_reported("5 messages were recorded or edited after the new bot had started: 1, 6, 20, 21, 22")
        self.assertEqual(self.report[-1], "Everything matches. The new bot may start.")
        self.assertTrue(await self.verify(final=True))
        self.assertEqual(self.report[-1], "Everything matches. The new bot may start.")
        self.assertIs(await self.status(), Status.IN_USE)

    async def test_rows_that_do_not_agree_with_their_original(self):
        await self.used()
        for number, wrong in enumerate((
            {"text": "x"}, {"text": ""}, {"kind": "photo"}, {"sender_name": "x"}, {"sender_id": 5}, {"sent_at": datetime.now(UTC)},
            {"text": "", "edited_at": 1700000000, "original": recorded(
                "/unknown", update_id=206, message_id=36, kind="edited_message", edit_date=1700000000)["json"]},
            {"original": "{}"}, {"original": recorded("live", update_id=208, message_id=38)["json"].replace('"message_id": 38', '"message_id": 5')}, {},
        )):
            await self.live(30 + number, "live", revision=200 + number, **wrong)
        self.query("UPDATE message_originals SET revision = 5 WHERE message_id = 39")
        await self.live(40, "/help", revision=240, text="")  # Only an edit is stored without a text.
        await self.live(42, "right", revision=300)
        await self.live(41, "without original", revision=301)
        self.query("DELETE FROM message_originals WHERE message_id = 41")
        self.assertFalse(await self.verify())
        ids = ", ".join(map(str, [*range(30, 39), 40]))
        self.assert_reported(f"- 10 messages do not agree with their original: {ids}", "- 2 messages should not be there: 39, 41")

    async def test_earlier_import(self):
        """The first export had messages that have been deleted since, and other names."""
        await self.used()
        self.query("UPDATE messages SET sender_name = 'Earlier' WHERE message_id = 6")
        await self.live(70, "sent", revision=100)  # The new bot has missed the edit, but the export has it.
        self.mongodb.insert(recorded("recorded", update_id=50, message_id=50))
        await self.copy()
        self.export(exported(1, "only recorded", edited_unixtime="1650000000"), exported(60, "deleted since"), exported(-3, "early"))
        await self.import_export()
        self.export(exported(6, "only exported"), exported(4, "after the edit", edited_unixtime="1600000005"), exported(-3, "early"), exported(50, "recorded"),
                    exported(70, "edited", edited_unixtime="1700000000"))
        await self.import_export()
        self.assertTrue(await self.verify())
        self.assert_reported(
            "2 messages come from an import before the last one: 1, 60",
            "1 messages have a name of the sender that was stored before the last import: 6",
            "1 messages were recorded or edited after the new bot had started: 70",
        )

    async def test_versions_that_should_have_lost(self):
        """A row and its original may agree with each other, and still not be the best version."""
        self.mongodb.insert(recorded("second", update_id=8, message_id=4, kind="edited_message", edit_date=1600000001))
        await self.used()
        first, first_of_4 = self.mongodb.documents[3]["json"], self.mongodb.documents[5]["json"]
        edit = recorded("edit", update_id=90, message_id=4, kind="edited_message", edit_date=1600000002)["json"]
        for row_changes, original_changes, original, message_id in (
            # The first version instead of the second one.
            ("edited_at = '-infinity', revision = 3, text = 'sent'", "edited_at = '-infinity', revision = 3", first, 3),
            # The right version, but with the original of the first one.
            ("text = text", "edited_at = '-infinity', revision = 3", first, 3),
            # The same for a message whose last edit comes from the export.
            ("text = text", "edited_at = '-infinity', revision = 5", first_of_4, 4),
            # An edit that the new bot has recorded, although the export has a later one.
            ("edited_at = to_timestamp(1600000002), recorded = true, revision = 90, text = 'edit'",
             "edited_at = to_timestamp(1600000002), revision = 90", edit, 4),
        ):
            with self.subTest(row_changes, original_changes=original_changes):
                before = self.stored("message_id, m.edited_at::text, m.recorded, m.revision, m.text, o.edited_at::text, o.revision, o.data::text")
                self.query(f"UPDATE messages SET {row_changes} WHERE message_id = {message_id}")
                self.query(f"UPDATE message_originals SET {original_changes}, data = %s WHERE message_id = {message_id}", original)
                self.assertFalse(await self.verify())
                self.assertEqual([line for line in self.report if line.startswith("- ")][0].rpartition(": ")[2], str(message_id))
                [row] = [row for row in before if row[0] == message_id]
                self.query("UPDATE messages SET edited_at = %s, recorded = %s, revision = %s, text = %s WHERE message_id = %s", *row[1:5], message_id)
                self.query("UPDATE message_originals SET edited_at = %s, revision = %s, data = %s WHERE message_id = %s", *row[5:], message_id)
        self.assertTrue(await self.verify())

    async def test_rules(self):
        """Change one row at a time in tables that are right, and that contain every kind of row the rules allow."""
        await self.used()
        self.mongodb.insert(recorded("recorded", update_id=50, message_id=50), recorded("recorded", update_id=51, message_id=51))
        await self.copy()
        self.export(exported(-3, "early"), exported(50, "deleted since", edited_unixtime="1650000000"), exported(60, "deleted since"),
                    exported(8, "now a command"), exported(51, "now with rich content", edited_unixtime="1650000000"))
        await self.import_export()
        self.export(exported(-3, "early"), exported(4, "after the edit", edited_unixtime="1600000005"), exported(6, "only exported"),
                    exported(70, "edited", edited_unixtime="1700000000"), exported(8, marked("/help")), exported(9, "new"),
                    exported(51, "", rich_message={}, edited_unixtime="1650000001"))
        await self.import_export()
        await self.live(20, "new message", revision=100)
        await self.live(70, "sent", revision=101)
        self.query("DELETE FROM messages WHERE message_id = 8")
        self.assertTrue(await self.verify(), self.report)
        [[last_import]] = self.query("SELECT max(revision) FROM messages WHERE NOT recorded")

        change = "UPDATE messages SET {} WHERE message_id = {}".format
        insert = ("INSERT INTO messages (chat_id, message_id, sender_id, sender_name, sent_at, edited_at, recorded, revision, kind, text) "
                  "SELECT chat_id, {}, sender_id, sender_name, sent_at, edited_at, false, {}, kind, text FROM messages WHERE message_id = 60").format
        change_original = "UPDATE message_originals SET {} WHERE message_id = {}".format
        for statement, message_id, is_right in (
            # What is in the export is what the export says, even if it claims to be a later edit or from another import.
            (change("edited_at = now()", 6), 6, False),
            (change("edited_at = now(), text = 'x'", 4), 4, False),
            (change(f"revision = {last_import - 1}", 6), 6, False),
            (change(f"revision = {last_import - 1}", -3), -3, True),
            (change(f"revision = {last_import - 1}, text = 'x'", -3), -3, False),
            (change("text = 'x'", 70), 70, False),
            (insert(8, last_import - 1), 8, True),  # The last import has left it out.
            (insert(8, last_import), 8, False),
            (change(f"revision = {last_import}", 51), 51, False),
            # What is not in the export is from an import before the last one, and later than what MongoDB knows.
            (insert(61, last_import - 1), 61, True),
            (insert(61, last_import), 61, False),
            (insert(61, -1).replace("false", "true"), 61, False),  # recorded, but without an original
            (change(f"revision = {last_import}", 60), 60, False),
            (change(f"revision = {last_import}", 50), 50, False),
            (change("edited_at = '-infinity'", 50), 50, False),
            # Another original has a higher rank, and the same rank means the same original.
            (change_original("data = jsonb_set(data::jsonb, '{update_id}', '7')::json", 2), 2, False),
            (change_original("data = jsonb_set(data::jsonb, '{update_id}', '7')::json", 4), 4, False),
            (change_original("data = jsonb_set(data::jsonb, '{update_id}', '7')::json", 50), 50, False),
            (change_original("revision = 1", 4), 4, False),
            # A later original has to be a version of the message, also below an imported row.
            (change_original("data = '{}'", 70), 70, False),
            (change_original("data = jsonb_set(data::jsonb, '{message,message_id}', '20')::json", 70), 70, False),
            (change_original("revision = 102", 70), 70, False),
            # Only an imported row can have the name from an import before.
            (change("sender_name = 'x'", 6), 6, True),
            (change("sender_name = 'x'", 4), 4, True),
            (change("sender_name = 'x'", 2), 2, False),
            (change("sender_name = 'x'", 20), 20, False),
            # A recorded row is the version of its own original, and an imported one is later than its original.
            (change("revision = 99", 20), 20, False),
            (change("edited_at = now()", 20), 20, False),
            (change(f"recorded = false, revision = {last_import - 1}", 20), 20, False),
            (change("recorded = true, revision = 1000", 6), 6, False),
        ):
            with self.subTest(statement):
                self.query("CREATE TABLE right_messages AS SELECT * FROM messages")
                self.query("CREATE TABLE right_originals AS SELECT * FROM message_originals")
                try:
                    self.query(statement)
                    self.assertEqual(await self.verify(), is_right, self.report)
                    wrong = {line.rpartition(": ")[2] for line in self.report if line.startswith("- ")}
                    self.assertEqual(wrong, set() if is_right else {str(message_id)})
                finally:
                    columns = "chat_id, message_id, sender_id, sender_name, sent_at, edited_at, recorded, revision, kind, text"
                    self.query("TRUNCATE messages, message_originals")
                    self.query(f"INSERT INTO messages ({columns}) SELECT {columns} FROM right_messages")
                    self.query("INSERT INTO message_originals SELECT * FROM right_originals")
                    self.query("DROP TABLE right_messages, right_originals")

    async def test_bot_that_is_only_known_later(self):
        """Its messages stay from the first import, because nothing deletes them once the new bot has used the tables."""
        self.mongodb.insert(recorded("hello", update_id=1, message_id=1))
        self.export(exported(1, "hello"), exported(2, "I am a bot", from_id="user99"), exported(4, "missed by the old bot"))
        await self.copy()
        await self.import_export()
        self.assertTrue(await self.verify(final=True))
        await status.begin_use(self.database)

        # Back to the old bot, which records a reply to the other one.
        reply = message("I am a bot", sender={"id": 99, "is_bot": True, "first_name": "Bot"}, message_id=2)
        self.mongodb.insert(recorded("really?", update_id=3, message_id=3, reply_to_message=reply))
        self.export(exported(1, "hello"), exported(2, "I am a bot", from_id="user99"), exported(3, "really?"),
                    exported(4, "missed by the old bot"))
        await self.copy()
        await self.import_export()
        self.assertFalse(await self.verify(final=True))
        self.assertRegex(self.report[-1], "^- 1 exported messages are from other bots.* --skip-sender 99$")

        await self.copy()
        await self.import_export(bots=[99])
        self.assertTrue(await self.verify(bots=[99], final=True), self.report)
        self.assert_reported("1 messages come from an import before the last one: 2")
        # If the last import had brought it in spite of the option, that would still show.
        self.query("UPDATE messages SET revision = (SELECT max(revision) FROM messages WHERE NOT recorded) + 1 WHERE message_id = 2")
        self.assertFalse(await self.verify(bots=[99], final=True))
        self.assert_reported("- 1 messages should not be there: 2")

    async def test_early_messages_of_an_import_before(self):
        """The last import was without --complete, so they are still those of the first one."""
        await self.move()
        await self.import_export(complete=False)
        self.assertTrue(await self.verify(final=True), self.report)

    async def test_differences_are_still_noticed(self):
        await self.used()
        for column, value, message_id, reason in (
            ("text", "'x'", 6, "have another text"), ("text", "'x'", 2, "have another text"), ("revision", "1", 2, "have an older version than they should"),
            ("edited_at", "now()", 6, "have a newer version than they should"),
        ):
            with self.subTest(column, message_id=message_id):
                [[before]] = self.query(f"SELECT {column}::text FROM messages WHERE message_id = {message_id}")
                self.query(f"UPDATE messages SET {column} = {value} WHERE message_id = {message_id}")
                self.assertFalse(await self.verify())
                self.assert_reported(f"- 1 messages {reason}: {message_id}")
                self.query(f"UPDATE messages SET {column} = '{before}' WHERE message_id = {message_id}")
        self.query("DELETE FROM messages WHERE message_id = 3")
        for options in ({}, {"final": True, "old_export": True}):
            self.assertFalse(await self.verify(**options))
            self.assert_reported("- 1 messages are missing: 3")


class TablesTests(VerifyTestCase):
    async def test_one_moment_and_only_reading(self):
        await self.move()
        async with tables_at_one_moment(self.database) as tables:
            before = [row async for rows in tables.rows() for row in rows]
            self.query("DELETE FROM messages WHERE message_id = 1")
            self.assertEqual([row async for rows in tables.rows() for row in rows], before)
            with self.assertRaises(ReadOnlySqlTransaction):
                await tables._connection.execute("DELETE FROM messages")
        self.assertEqual(len(before), 7)

    async def test_databases_that_do_not_answer(self):
        """Neither of them may keep the check waiting for ever."""
        await self.move()
        async with tables_at_one_moment(self.database) as tables:
            self.assertEqual(await tables._one("SHOW statement_timeout"), ("10min",))
        self.assertEqual(self.mongodb.real_client.options.pool_options.socket_timeout, 600)

    async def test_expectation_is_counted_in_a_thread(self):
        await self.move()
        threads = []
        with patch.object(verification, "_say_expectation", lambda _: threads.append(threading.current_thread())):
            self.assertTrue(await self.verify())
        self.assertNotIn(threading.main_thread(), threads)
        self.assertEqual(len(threads), 1)

    async def test_revisions_of_imported_messages(self):
        """They are relative to the last import of the same chat."""
        await self.move()
        await self.import_export(complete=False)
        self.query("""
            INSERT INTO messages (chat_id, message_id, sender_id, sender_name, sent_at, edited_at, recorded, revision, kind, text)
            VALUES (-1002, 1, 1, 'x', now(), now(), false, 90, 'text', 'x'), (-1002, 2, 1, 'x', now(), now(), true, 95, 'text', 'x')
        """)
        async with tables_at_one_moment(self.database) as tables:
            revisions = {(row.chat, row.id): row.state.revision async for rows in tables.rows() for row in rows if row.id != 5}
        self.assertEqual(revisions, {
            (GROUP_ID, -3): -1, (GROUP_ID, 1): 1, (GROUP_ID, 2): 2, (GROUP_ID, 3): 4, (GROUP_ID, 4): 0, (GROUP_ID, 6): 0,
            (-1002, 1): 0, (-1002, 2): 95,
        })


class StatusTests(VerifyTestCase):
    async def test_only_a_final_check_without_differences_lets_the_bot_start(self):
        await self.move()
        self.assertTrue(await self.verify())
        self.assertIs(await self.status(), Status.UNVERIFIED)
        self.assertTrue(await self.verify(final=True))
        self.assertEqual(self.report[-1], "Everything matches. The new bot may start, within an hour from now.")
        self.assertIs(await self.status(), Status.READY)
        self.assertTrue(await self.verify())
        self.assertIs(await self.status(), Status.READY)
        self.query("UPDATE messages SET text = 'x' WHERE message_id = 1")
        self.assertFalse(await self.verify())
        self.assertIs(await self.status(), Status.UNVERIFIED)
        self.assertFalse(await self.verify(final=True))
        self.assertIs(await self.status(), Status.UNVERIFIED)

    async def test_final_check_that_stops_halfway(self):
        """An earlier permission does not outlive it."""
        await self.move()
        self.assertTrue(await self.verify(final=True))
        self.path.write_bytes(self.path.read_bytes()[:-5])
        with self.assertRaisesRegex(Problem, "damaged"):
            await self.verify()
        self.assertIs(await self.status(), Status.READY)
        with self.assertRaisesRegex(Problem, "damaged"):
            await self.verify(final=True)
        self.assertIs(await self.status(), Status.UNVERIFIED)

    async def test_not_at_the_same_time_as_another_tool(self):
        await self.move()
        async with Database(self.uri) as other, only_tool(other):
            with self.assertRaisesRegex(NotReady, "Another tool"):
                await self.verify()


class CommandTests(VerifyTestCase):
    async def test_command(self):
        def run(*options, chats=(GROUP_ID,)):
            output, log = io.StringIO(), io.StringIO()
            with configured(FakeTelegram(), log, database={"uri": ADDRESS, "IWAKU_GROUP_ID": chats}) as config, contextlib.redirect_stdout(output):
                with self.assertRaises(SystemExit) as end:
                    main(["verify", "--to", self.uri, "--export", str(self.path), *options, "-c", str(config)])
            self.assertEqual(log.getvalue(), "")
            return end.exception.code, output.getvalue()

        self.mongodb.insert(recorded("hello", update_id=1, message_id=1), {"bad": 1})
        self.export(exported(1, "hello"), exported(2, "bot", from_id="user99"), exported(3, "this", from_id=f"user{BOT_ID}"), exported(4, marked("/help")))
        await self.copy()
        await self.import_export(bots=[99])
        code, output = await asyncio.to_thread(run, "--skip-sender", "99", "--unreadable", "1", "--final")
        self.assertEqual(code, 0, output)
        self.assertRegex(output, r"Everything matches. The new bot may start, within an hour from now.\nFinished after \d+ s\.\n$")
        code, output = await asyncio.to_thread(run)
        self.assertEqual(code, 1)
        self.assertIn("- 1 messages are missing: 2\n", output)
        self.assertIn("but 0 are accepted\n", output)

        other = self.path.with_name("other.json")
        write_export(other, [exported(1, "other")], chat_id=-1002)
        await self.import_export(other, chats=[-1002])
        code, output = await asyncio.to_thread(
            run, "--export", str(other), "--skip-sender", "99", "--unreadable", "1", "--final", chats=[GROUP_ID, -1002],
        )
        self.assertEqual(code, 0, output)
        self.assertIn("The export of the chat -1002 has 1 messages.", output)

        self.mongodb.insert(*[recorded("later", update_id=number, message_id=number) for number in range(5, 16)])
        await self.copy()
        await self.import_export(bots=[99])
        options = ["--skip-sender", "99", "--unreadable", "1", "--final"]
        code, output = await asyncio.to_thread(run, *options)
        self.assertEqual(code, 1)
        self.assertIn(too_old(11, GROUP_ID), output)
        code, output = await asyncio.to_thread(run, *options, "--old-export")
        self.assertEqual(code, 0, output)
        self.assertIs(await self.status(), Status.READY)
        self.assertIn("The first of them is message 5, sent 2020-01-01 00:05 UTC.\n", output)
