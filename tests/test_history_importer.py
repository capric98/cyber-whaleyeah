"""Check which exports are refused, and how. What an import does to the tables is checked with PostgreSQL."""

import contextlib
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from fake_export import GROUP_ID, exported, write_export
from fake_server import configured
from fake_telegram import FakeTelegram
from whaleyeah.__main__ import main
from whaleyeah.features.history.importer import import_history
from whaleyeah.tg.commands import CommandRule
from whaleyeah.tool import Problem


class RefusalTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory()), "result.json")

    async def assert_refused(self, pattern):
        with self.assertRaisesRegex(Problem, pattern) as caught:  # before anything uses the database
            await import_history(None, self.path, chats=[GROUP_ID, -1002], commands=CommandRule([], None), bots=[], complete=False)
        self.assertNotIn("secret", str(caught.exception))

    async def test_other_chats(self):
        for header, pattern in (
            ({"id": 77, "name": "secret"}, "of the chat -1000000000077, but the configuration names -1001145141919, -1002"),
            ({"type": "private_group"}, "basic group"),
            ({"type": "personal_chat"}, "type personal_chat"),
            ({"type": "private_channel"}, "type private_channel"),
            ({"id": "secret"}, "type private_supergroup"),
            ({"id": None}, "type private_supergroup"),
        ):
            with self.subTest(header):
                write_export(self.path, [exported(1, "secret")], **header)
                await self.assert_refused(pattern)

    async def test_files_that_are_no_export_of_one_chat(self):
        account = {"about": "secret", "personal_information": {}, "chats": {"list": [{"type": "private_supergroup", "id": 1145141919}]}}
        for content in (account, {}, [], 5, "secret", {"messages": []}, {"type": "private_supergroup", "id": 1145141919}):
            with self.subTest(content=content):
                self.path.write_text(json.dumps(content))
                await self.assert_refused("not the export of one chat|Only the export of a supergroup")

    async def test_unreadable_files(self):
        await self.assert_refused("cannot be opened: No such file")
        for content in (b"<html>secret</html>", b"", b'{"name": "secret', b'{"name": "\xffsecret"}'):
            with self.subTest(content):
                self.path.write_bytes(content)
                await self.assert_refused("damaged or not complete")


class CommandTests(unittest.TestCase):
    def test_wrong_addresses_of_the_database(self):
        for options, text in (
            ([], "Name the PostgreSQL database with --to"),
            (["--to", "mongodb://bot:hunter2@db"], "Name the PostgreSQL database with --to"),
            (["--to", "bot:hunter2@db"], "The history cannot be opened: the address of the database has to look like postgresql://"),
            (["--to", "postgresql://bot:hunter2@/x?host=/hunter2"], 'on socket "/*******/'),  # an error that shows the password
        ):
            output, log = io.StringIO(), io.StringIO()
            with (
                self.subTest(options), configured(FakeTelegram(), log, database={"uri": "mongodb://db"}) as config,
                contextlib.redirect_stdout(output), self.assertRaises(SystemExit) as end,
            ):
                main(["import-history", "-c", str(config), *options, "result.json"])
            self.assertEqual((end.exception.code, log.getvalue()), (1, ""))
            self.assertIn(text, output.getvalue())
            self.assertNotIn("hunter2", output.getvalue())

    def test_token_without_the_id_of_the_bot(self):
        output = io.StringIO()
        with (
            configured(FakeTelegram(), io.StringIO(), token="hunter2") as config, contextlib.redirect_stdout(output),
            self.assertRaises(SystemExit) as end,
        ):
            main(["import-history", "-c", str(config), "--to", "postgresql://127.0.0.1:1/x", "result.json"])
        self.assertEqual(end.exception.code, 1)
        self.assertIn("does not begin with the id of the bot", output.getvalue())
