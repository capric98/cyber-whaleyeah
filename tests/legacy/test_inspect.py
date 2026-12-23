"""Check what `inspect` counts in the old history."""

import contextlib
import io
import unittest

from fake_server import configured
from fake_telegram import BOT, BOT_ID, FakeTelegram, message
from legacy.fake_mongodb import ADDRESS, FakeMongoDB, examples, old_import, recorded
from whaleyeah.legacy.history.__main__ import main


class InspectTests(unittest.TestCase):
    def setUp(self):
        self.mongodb = FakeMongoDB()
        self.enterContext(self.mongodb.installed())

    def inspect(self, *arguments, code=0, **options):
        """Return the output line by line, without the last line."""
        output, log = io.StringIO(), io.StringIO()
        options = {"database": {"uri": ADDRESS}, "plugins": {"gemini": {"api_key": "x"}}} | options
        with configured(FakeTelegram(), log, **options) as config, contextlib.redirect_stdout(output):
            with self.assertRaises(SystemExit) as end:
                main(["inspect", *arguments, "-c", str(config)])
        self.assertEqual((end.exception.code, log.getvalue()), (code, ""))
        self.output = output.getvalue()
        return [" ".join(line.split()) for line in self.output.splitlines()[:-1]]

    def test_shapes_of_the_past(self):
        self.mongodb.insert(*[example["document"] for example in examples()])
        self.assertEqual(self.inspect(), [
            "MongoDB contains 32 documents:",
            "Recorded, by chat:", "23 -1001145141919", "1 43", "1 -4242",
            "Of these, in the configured chats:", "13 to be copied", "5 a command, or without text", "2 forwarded",
            "2 not sent by a person", "1 sent through an inline bot",
            "Defects that the copy repairs:", "15 contain the message instead of the update", "7 are another version of a message",
            "4 have a text that was put together wrongly", "4 have a marker before the text",
            "Imported by the old script, by exported chat id. A new export replaces them:", "7 1145141919",
            "Of these:", "2 stored more than once", "1 without a text", "1 from before the group became a supergroup",
            "1 other bots have written. An export does not tell that they are bots, so give import-history and verify the options "
            "--skip-sender 99",
        ])
        self.assertNotRegex(self.output, "天气|李雷|Li")

    def test_bots(self):
        def reply_to(sender):
            return {"reply_to_message": message("hello", sender=sender)}

        self.mongodb.insert(*[recorded("hi", update_id=1, **fields) for fields in (
            {"sender": {**BOT, "id": 98}}, {"sender": {**BOT, "id": 1087968824}}, {"sender": BOT}, {}, reply_to({**BOT, "id": 97}),
            reply_to({**BOT, "id": 136817688}), reply_to(BOT), reply_to(None), reply_to({"id": 5, "is_bot": False, "first_name": "A"}),
            {"via_bot": {**BOT, "id": 96}}, {"reply_to_message": message("hello", via_bot={**BOT, "id": 95})}, {"reply_to_message": None},
        )])
        self.assertIn("--skip-sender 95 --skip-sender 96 --skip-sender 97 --skip-sender 98", self.inspect()[-1])
        self.assertRegex(self.output, r"\n4 other bots .*98\nFinished")
        self.assertNotIn(str(BOT_ID), self.output)

    def test_history_without_any_defect(self):
        self.mongodb.insert(recorded("hello", update_id=1), recorded("[图片] is what I wrote", update_id=1))
        self.assertEqual(self.inspect(), [
            "MongoDB contains 2 documents:", "Recorded, by chat:", "2 -1001145141919", "Of these, in the configured chats:",
            "2 to be copied",
        ])

    def test_several_chats(self):
        self.mongodb.insert(*[
            recorded("hello", update_id=1, message_id=1, chat={"id": chat, "type": "supergroup", "title": "x"})
            for chat in (-1002, -1002, -1003, -1004)
        ])
        report = self.inspect(database={"uri": ADDRESS, "IWAKU_GROUP_ID": [-1002, -1003]})
        self.assertEqual(report[1:], [
            "Recorded, by chat:", "2 -1002", "1 -1003", "1 -1004", "Of these, in the configured chats:", "3 to be copied",
            "Defects that the copy repairs:", "1 are another version of a message",
        ])

    def test_unreadable_documents(self):
        good = recorded("hello", update_id=1)
        self.mongodb.insert(good, good | {"json": "{"}, good | {"chat": 5}, {"strange": 1}, old_import(1, "text"))
        ids = [document["_id"] for document in self.mongodb.documents]
        report = self.inspect(code=1)
        self.assertEqual(report[-1], f"These documents cannot be read: {ids[1]}, {ids[2]}, {ids[3]}")
        self.assertIn("MongoDB contains 5 documents:", report)

    def test_other_address(self):
        self.mongodb.insert(recorded("hello", update_id=1))
        self.inspect("--from", ADDRESS, database={"uri": "postgresql://db/x"})
