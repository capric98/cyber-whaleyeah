"""Check how the documents of all past versions are read, and that MongoDB is only read."""

import ast
import contextlib
import io
import json
from pathlib import Path
import unittest

from pymongo.errors import OperationFailure, ServerSelectionTimeoutError

from fake_server import configured
from fake_telegram import FakeTelegram
from legacy.fake_mongodb import ADDRESS, FakeMongoDB, examples, recorded
import whaleyeah
from whaleyeah.features.history.messages import LeftOut
from whaleyeah.features.history.store import Version
from whaleyeah.legacy.history.__main__ import main
from whaleyeah.legacy.history import mongodb
from whaleyeah.legacy.history.copying import Old, read_document
from whaleyeah.legacy.history.mongodb import OldHistory, old_history
from whaleyeah.tg.commands import NON_ASCII, CommandRule
from whaleyeah.tool import Problem


GROUP_ID = -1001145141919
COMMANDS = CommandRule(["help", "gemini", NON_ASCII], None)


def read(document):
    return read_document(document, [GROUP_ID], COMMANDS)


class DocumentTests(unittest.TestCase):
    def test_every_shape_of_the_past(self):
        for example in examples():
            document, expected = example["document"], example["expected"]
            with self.subTest(example["what"], commit=example["commit"]):
                original = document["json"]
                version = read(document)
                if isinstance(expected, str):
                    self.assertIs(version, LeftOut.__members__.get(expected) or Old.IMPORT)
                    continue
                content = json.loads(original)
                sent = content.get("message") or content.get("edited_message") or content
                kind, text, edited = expected
                self.assertEqual(version, Version(
                    chat_id=GROUP_ID, message_id=document["mid"], sender_id=43, sender_name="李雷 Li",
                    sent_at=version.sent_at, edited_at=version.edited_at, recorded=True, revision=content.get("update_id", 0),
                    kind=kind, text=text, original=original,
                ))
                self.assertEqual(version.sent_at.timestamp(), sent["date"])
                self.assertEqual(version.edited_at and version.edited_at.timestamp(), edited)

    def test_documents_that_contradict_themselves(self):
        for field in ("chat", "mid", "from"):
            document = recorded("hello", update_id=1)
            read(document)
            document[field] += 1
            with self.subTest(field), self.assertRaises(ValueError):
                read(document)


class OldHistoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.mongodb = FakeMongoDB()
        self.enterContext(self.mongodb.installed())

    def test_only_one_module_uses_pymongo_and_it_gives_away_nothing_that_can_write(self):
        def imports(path):
            for node in ast.walk(ast.parse(path.read_text())):
                match node:
                    case ast.Import(names=names):
                        yield from [name.name for name in names]
                    case ast.ImportFrom(module=str(module)):
                        yield module

        tools = Path(whaleyeah.__file__).parent.glob("legacy/**/*.py")
        users = [path.name for path in tools if any(name.startswith(("pymongo", "motor", "bson")) for name in imports(path))]
        self.assertEqual(users, ["mongodb.py"])
        history = OldHistory(mongodb.AsyncMongoClient(ADDRESS), "whaleyeah")
        self.assertEqual({name for name in dir(history) if not name.startswith("_")}, {"batches", "count"})
        self.assertEqual(list(vars(history)), ["_OldHistory__collection"])

    async def test_documents_come_in_order_without_the_words(self):
        self.mongodb.insert(*[recorded(str(number), update_id=number) for number in range(1, 1501)])
        for newest_first in (True, False):
            async with old_history(ADDRESS, "whaleyeah") as history:
                self.assertEqual(await history.count(), 1500)
                batches = [batch async for batch in history.batches(newest_first=newest_first)]
            self.assertEqual([len(batch) for batch in batches], [1000, 500])
            texts = [document["text"] for batch in batches for document in batch]
            self.assertEqual(texts, [str(number) for number in range(1, 1501)][::-1 if newest_first else 1])
            self.assertEqual(set(batches[0][0]), {"_id", "from", "chat", "mid", "text", "date", "json"})

    async def assert_refused(self, pattern, address=ADDRESS, name="whaleyeah"):
        with self.assertRaisesRegex(Problem, pattern) as caught:
            async with old_history(address, name) as history:
                async for _ in history.batches(newest_first=True):
                    pass
        return str(caught.exception)

    async def test_problems(self):
        self.mongodb.insert(recorded("hello", update_id=1))
        await self.assert_refused("no messages in the database other. Is database.db_name", name="other")
        await self.assert_refused("Name the MongoDB database with --from", address="postgresql://db/whaleyeah")
        for address in ("mongodb://bot:p@ss@db", "mongodb://db:port"):
            await self.assert_refused("PyMongo does not accept", address=address)
        self.mongodb.error = ServerSelectionTimeoutError("nobody answers")
        await self.assert_refused("connection to MongoDB failed: nobody answers")
        self.mongodb.error = OperationFailure("chat text", 13)
        self.assertEqual(await self.assert_refused("MongoDB"), "MongoDB reports OperationFailure 13")


class CommandTests(unittest.TestCase):
    def run_command(self, *arguments, **database):
        output, log = io.StringIO(), io.StringIO()
        with configured(FakeTelegram(), log, database=database) as config, contextlib.redirect_stdout(output):
            with self.assertRaises(SystemExit) as end:
                main([*arguments, "-c", str(config)])
        self.assertEqual((end.exception.code, log.getvalue()), (1, ""))
        self.assertNotIn("hunter2", output.getvalue())
        return output.getvalue()

    def test_addresses(self):
        with FakeMongoDB().installed():
            self.assertIn("Name the MongoDB database with --from", self.run_command("copy", uri="postgresql://db/x"))
            self.assertIn("Is database.db_name", self.run_command("copy", uri=ADDRESS))
            self.assertIn("in the database old.", self.run_command("copy", "--from", ADDRESS, uri="postgresql://db/x", db_name="old"))
        server = FakeMongoDB()
        server.insert(recorded("hello", update_id=1))
        with server.installed():
            self.assertIn("Name the PostgreSQL database with --to", self.run_command("copy", uri=ADDRESS))
            output = self.run_command("copy", "--to", "postgresql://bot:hunter2@/x?host=/hunter2", uri=ADDRESS)
            self.assertIn('on socket "/*******/', output)
            server.error = ServerSelectionTimeoutError("bot:hunter2@whaleyeah-mongodb")
            self.assertIn("bot:*******@whaleyeah-mongodb", self.run_command("copy", "--from", ADDRESS, uri="postgresql://db/x"))
