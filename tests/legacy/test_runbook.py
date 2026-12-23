"""Go through the whole move with the commands that the owner runs: a rehearsal, the move, going back, and moving again."""

import asyncio
import contextlib
import copy
import io
import json
import re
import unittest
from datetime import UTC, datetime, timedelta

from fake_export import exported
from fake_server import configured
from fake_telegram import FakeTelegram
from legacy.fake_mongodb import ADDRESS, recorded
from legacy.move import COMMANDS, GROUP_ID, MoveTestCase, with_sorted_ids
from telegram import Bot, Update
from whaleyeah.__main__ import main as whaleyeah
from whaleyeah.features.history.messages import from_telegram
from whaleyeah.features.history.store import HistoryStore
from whaleyeah.legacy.history.__main__ import main as history
from whaleyeah.storage.status import NotReady, Status, begin_use, check_address
from whaleyeah.tg.commands import CommandRule


WEBHOOK = {"webhook": "https://bot.example.com/path", "listen": "127.0.0.1:8443", "secret": "webhook-password"}


class HelpTests(unittest.TestCase):
    def test_help_shows_the_steps_of_the_final_move(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), self.assertRaises(SystemExit):
            history(["--help"])
        steps = [
            "Stop the old bot", "pause", "Export each group", "An old export is enough", "history copy --to ADDRESS", "import-history --to ADDRESS --complete FILE",
            "verify --to ADDRESS --final --export FILE", "add --old-export", "Set database.uri", "within an hour",
            "postgresql://whaleyeah@whaleyeah-postgres/whaleyeah", "mongodb://whaleyeah-mongodb:27017",
        ]
        self.assertRegex(output.getvalue(), "(?s)" + ".*".join(map(re.escape, steps)))


class RunbookTests(MoveTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.now = datetime(2026, 1, 1, tzinfo=UTC)  # for both bots; the test says when an hour has passed
        self.address = ADDRESS  # database.uri in the configuration
        self.telegram = FakeTelegram()
        self.telegram.results["getWebhookInfo"] = {"url": "", "has_custom_certificate": False, "pending_update_count": 0}
        self.update_ids = iter(range(1, 1000))

    async def tool(self, module, *arguments, code=0):
        """Run a command. It starts an event loop itself, so it runs in a thread."""
        def run():
            output = io.StringIO()
            with (
                configured(self.telegram, self.log, database={"uri": self.address}, **WEBHOOK) as config,
                contextlib.redirect_stdout(output), self.assertRaises(SystemExit) as end,
            ):
                {"whaleyeah": whaleyeah, "whaleyeah.legacy.history": history}[module]([*arguments, "-c", str(config)])
            return end.exception.code, output.getvalue()

        self.log = io.StringIO()
        before = copy.deepcopy(self.mongodb.collections)
        ended, text = await asyncio.to_thread(run)
        self.text = "\n".join(map(with_sorted_ids, text.splitlines())) + "\n"
        self.assertEqual((ended, self.log.getvalue()), (code, ""), self.text)
        self.assertEqual(self.mongodb.collections, before)

    async def move(self, *final, code=0):
        await self.tool("whaleyeah.legacy.history", "copy", "--to", self.uri)
        self.now += timedelta(hours=1)
        self.query("""UPDATE feature_state SET value = jsonb_build_object('since', %s::timestamptz) WHERE key = 'last copy'""", self.now)
        self.now += timedelta(hours=1)
        await self.tool("whaleyeah", "import-history", "--to", self.uri, "--complete", str(self.path))
        await self.tool("whaleyeah.legacy.history", "verify", "--to", self.uri, "--export", str(self.path), *final, code=code)

    def sent(self, text, message_id, edited):
        """What a bot receives, and stores in MongoDB if it is the old one."""
        fields = {"kind": "edited_message", "edit_date": int(self.now.timestamp())} if edited else {}
        return recorded(text, update_id=next(self.update_ids), message_id=message_id, **fields)

    def old_bot(self, text, message_id, *, edited=False):
        """The old bot records a message, or puts an edit into the document that it has."""
        document = self.sent(text, message_id, edited)
        self.mongodb.clock = self.now
        for stored in self.mongodb.documents if edited else ():
            if stored["mid"] == message_id:
                stored |= {"json": document["json"], "text": text}
                return
        self.mongodb.insert(document)

    async def new_bot(self, text, message_id, *, edited=False):
        original = self.sent(text, message_id, edited)["json"]
        update = Update.de_json(json.loads(original), Bot("1:x"))
        version = from_telegram(update, [GROUP_ID], CommandRule(COMMANDS, "whale_bot"), original)
        await HistoryStore(self.database).save([version])

    async def start_new_bot(self):
        check_address(self.address)
        await begin_use(self.database)

    async def test_whole_move(self):
        self.old_bot("hello", 1)
        self.old_bot("今天天气很好", 2)
        early = exported(-3, "early hello")
        self.export(early, exported(1, "hello"), exported(2, "今天天气很好"), exported(3, "missed by the old bot"))

        # The rehearsal, while the old bot goes on.
        await self.tool("whaleyeah.legacy.history", "inspect")
        await self.move()
        self.assertIs(await self.status(), Status.UNVERIFIED)
        with self.assertRaisesRegex(NotReady, "still names MongoDB"):
            await self.start_new_bot()
        self.old_bot("another", 4)
        self.old_bot("hello again", 1, edited=True)
        first_edit = str(int(self.now.timestamp()))
        await self.tool("whaleyeah.legacy.history", "verify", "--to", self.uri, "--export", str(self.path))
        self.assertIn("2 were recorded since the copy, and are missing or older in the tables: 1, 4\n", self.text)
        # Not a good moment to call this the final check.
        await self.tool("whaleyeah.legacy.history", "verify", "--to", self.uri, "--export", str(self.path), "--final", code=1)
        self.assertIn("the old bot was still running", self.text)

        # The move. The old bot has stopped, and the new export has everything up to now.
        await self.tool("whaleyeah.legacy.history", "pause")
        self.export(
            early, exported(1, "hello again", edited_unixtime=first_edit), exported(2, "今天天气很冷", edited_unixtime=first_edit),
            exported(3, "missed by the old bot"), exported(4, "another"),
        )
        await self.move("--final")
        self.assertIn("Everything matches. The new bot may start, within an hour from now.\n", self.text)
        self.assertIs(await self.status(), Status.READY)
        with self.assertRaisesRegex(NotReady, "still names MongoDB"):
            await self.start_new_bot()
        moved = [(-3, "early hello"), (1, "hello again"), (2, "今天天气很冷"), (3, "missed by the old bot"), (4, "another")]
        self.assertEqual(self.stored(), moved)

        # The new bot runs.
        self.address = self.uri
        await self.start_new_bot()
        self.assertIs(await self.status(), Status.IN_USE)
        await self.new_bot("new hello", 5)
        await self.new_bot("今天天气不冷", 2, edited=True)
        await self.new_bot("/help", 3, edited=True)
        second_edit = str(int(self.now.timestamp()))
        # The check can be repeated, with --from instead of --to.
        await self.tool("whaleyeah.legacy.history", "verify", "--from", ADDRESS, "--export", str(self.path), "--final")
        self.assertIn("3 messages were recorded or edited after the new bot had started: 2, 3, 5\n", self.text)

        # Back to the old bot, which does not know what the new one has recorded.
        self.address = ADDRESS
        await self.tool("whaleyeah.legacy.history", "pause")
        self.old_bot("only the old bot", 6)
        self.old_bot("another one", 4, edited=True)
        third_edit = str(int(self.now.timestamp()))
        await self.tool("whaleyeah.legacy.history", "verify", "--to", self.uri, "--export", str(self.path))
        self.assertIn("2 were recorded since the copy, and are missing or older in the tables: 4, 6\n", self.text)

        # The second move adds to what the new bot has recorded. Message 5 has been deleted in Telegram meanwhile.
        await self.tool("whaleyeah.legacy.history", "pause")
        self.export(
            early, exported(1, "hello again", edited_unixtime=first_edit), exported(2, "今天天气不冷", edited_unixtime=second_edit),
            exported(3, "/help", edited_unixtime=second_edit), exported(4, "another one", edited_unixtime=third_edit),
            exported(6, "only the old bot"), exported(7, "missed by both"),
        )
        await self.move("--final")
        self.assertIn("Everything matches. The new bot may start.\n", self.text)
        self.assertIs(await self.status(), Status.IN_USE)
        self.assertEqual(self.stored(), [
            (-3, "early hello"), (1, "hello again"), (2, "今天天气不冷"), (3, ""), (4, "another one"), (5, "new hello"),
            (6, "only the old bot"), (7, "missed by both"),
        ])
        self.address = self.uri
        await self.start_new_bot()

        page = await HistoryStore(self.database).search([GROUP_ID], "hello")
        self.assertEqual([message.message_id for message in page.messages], [5, -3, 1])
