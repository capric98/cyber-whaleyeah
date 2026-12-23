"""Import small Telegram exports without a database."""

import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from telegram import Update

from database import recover
from whaleyeah.database import mob


def message(message_id, text, **fields):
    return {
        "id": message_id, "type": "message", "date_unixtime": str(1577836800 + message_id),
        "from": "张三", "from_id": "user1", "text": text, **fields,
    }


class History:
    """Like a Motor collection, needs a running event loop as soon as an operation is called."""

    def __init__(self):
        # Stored by live indexing, which uses the full id of the exported chat.
        self.documents = [{"mid": 1, "chat": -1001145141919}]
        self.operations = []
        self.error = None

    def _run(self, operation):
        future = asyncio.get_running_loop().create_future()
        if self.error is None:
            future.set_result(None)
        else:
            future.set_exception(self.error)
        self.operations.append(operation)
        return future

    def drop(self):
        self.documents.clear()
        return self._run("drop")

    def create_index(self, *args, **kwargs):
        return self._run("create_index")

    def insert_many(self, documents):
        self.documents.extend(documents)
        return self._run("insert_many")

    async def find(self, query, projection):
        for document in self.documents:
            if document["chat"] in query["chat"]["$in"]:
                yield {key: document[key] for key in projection}


class RecoverTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.config = Path(folder.name, "config.json")
        self.config.write_text(json.dumps({"database": {}}), encoding="utf-8")
        self.dump = Path(folder.name, "result.json")
        self.history = History()
        for patcher in [
            patch.dict(mob.__dict__, {"_history": self.history}),
            patch.object(recover, "init_database"),
            patch("logging.basicConfig"),
        ]:
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_import(self, *messages, answer="N", export=None):
        export = export or {"name": "测试群", "type": "private_supergroup", "id": 1145141919, "messages": messages}
        self.dump.write_text(json.dumps(export, ensure_ascii=False), encoding="utf-8")
        argv = ["recover.py", "-c", str(self.config), "-f", str(self.dump)]
        with patch("sys.argv", argv), patch("builtins.input", return_value=answer) as self.prompt:
            with self.assertLogs(recover.logger) as logs:
                recover.main()
        return "\n".join(logs.output)

    def imported_ids(self):
        return [document["mid"] for document in self.history.documents]

    def test_messages_are_added_in_the_format_used_by_search(self):
        self.run_import(message(2, "今天天气很好"), message(3, "是的", reply_to_message_id=2))
        self.assertEqual(self.imported_ids(), [1, 2, 3])
        document = self.history.documents[1]
        self.assertEqual((document["from"], document["chat"], document["text"]), (1, 1145141919, "今天天气很好"))
        self.assertEqual(document["tokens"], ["今天", "天天", "天气", "今天天气", "很", "好"])
        shown = Update.de_json(json.loads(document["json"]), None).effective_message
        self.assertEqual((shown.id, shown.text, shown.from_user.full_name), (2, "今天天气很好", "张三"))
        self.assertEqual(shown.date, document["date"])
        self.assertEqual(shown.date.isoformat(), "2020-01-01T00:00:02+00:00")

    def test_formatted_text_is_imported_as_plain_text(self):
        self.run_import(message(2, ["看看 ", {"type": "link", "text": "https://example.com"}, " 的中文搜索"]))
        document = self.history.documents[1]
        self.assertEqual(document["text"], "看看 https://example.com 的中文搜索")
        self.assertIn("中文", document["tokens"])
        self.assertIn("example", document["tokens"])
        shown = Update.de_json(json.loads(document["json"]), None).effective_message
        self.assertEqual(shown.text, document["text"])

    def test_search_can_show_messages_from_deleted_accounts(self):
        self.run_import(message(2, "你好", **{"from": None}))
        shown = Update.de_json(json.loads(self.history.documents[1]["json"]), None).effective_message
        self.assertEqual((shown.text, shown.from_user.full_name), ("你好", "Deleted Account"))

    def test_every_batch_is_imported(self):
        with patch.object(recover, "BATCH_SIZE", 2):
            self.run_import(*(message(i, "你好") for i in range(2, 7)))
        self.assertEqual(self.imported_ids(), [1, 2, 3, 4, 5, 6])
        self.assertEqual(self.history.operations.count("insert_many"), 3)

    def test_messages_already_stored_are_not_added_again(self):
        # The chat id as stored by an earlier import, and by live indexing in a group and a supergroup.
        for chat in (1145141919, -1145141919, -1001145141919):
            with self.subTest(chat=chat):
                # Another chat may use the same message ids.
                self.history.documents = [{"mid": 1, "chat": chat}, {"mid": 2, "chat": 42}]
                logs = self.run_import(message(1, "你好"), message(2, "你好"))
                self.assertEqual(self.imported_ids(), [1, 2, 2])
                self.assertIn("1 messages imported; skipped 1 already stored", logs)

    def test_dropped_history_gets_its_index_back(self):
        self.run_import(message(2, "你好"), answer="y")
        self.assertEqual(self.history.operations, ["drop", "create_index", "insert_many"])
        self.assertEqual(self.imported_ids(), [2])

    def test_wrong_file_is_rejected_before_offering_to_drop(self):
        with patch("sys.stderr"), self.assertRaises(SystemExit), self.assertNoLogs(recover.logger):
            self.run_import(export={"chats": {"list": []}}, answer="Y")
        self.prompt.assert_not_called()
        self.assertEqual(self.history.operations, [])

    def test_messages_ignored_by_live_indexing_are_skipped(self):
        logs = self.run_import(
            {"id": 2, "type": "service", "date_unixtime": "1577836802", "action": "create_group", "text": ""},
            message(3, "转发", forwarded_from=None),
            message(4, "内联", via_bot="@inline_bot"),
            message(5, "频道", from_id="channel99"),
            message(6, "", photo="photo.jpg"),
            message(7, "你好"),
        )
        self.assertEqual(self.imported_ids(), [1, 7])
        self.assertIn("1 messages imported; skipped 0 already stored, 5 that live indexing skips, 0 unreadable", logs)

    def test_unreadable_message_is_reported_without_stopping_the_import(self):
        broken = message(2, "没有时间")
        del broken["date_unixtime"]
        logs = self.run_import(broken, message(3, "你好"))
        self.assertEqual(self.imported_ids(), [1, 3])
        self.assertIn("skipped message 2: KeyError('date_unixtime')", logs)
        self.assertIn("1 unreadable", logs)

    def test_database_error_stops_the_import(self):
        self.history.error = ConnectionError("database is down")
        with self.assertRaisesRegex(ConnectionError, "database is down"), self.assertLogs("whaleyeah.database"):
            self.run_import(message(2, "你好"), message(3, "你好"))
        self.assertNotIn("drop", self.history.operations)


if __name__ == "__main__":
    unittest.main()
