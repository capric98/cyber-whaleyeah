"""Move random histories in random steps, and compare the tables with a model that is as simple as possible.

Both bots see some of the versions of each message, and exports show the version of their time. The steps are copies, imports
and what the new bot records, in any order and also at the same time. The check has to agree with the model, and it has to
notice whatever is changed afterwards.
"""

import asyncio
import json
import random
from typing import NamedTuple

from fake_export import START, exported
from fake_telegram import MEMBER
from integration.postgres import make_ready
from legacy.fake_mongodb import old_import, recorded
from legacy.move import COMMANDS, GROUP_ID, MoveTestCase
from telegram import Bot, Update
from whaleyeah.features.history.messages import from_telegram
from whaleyeah.features.history.store import HistoryStore
from whaleyeah.storage import status
from whaleyeah.tg.commands import CommandRule


ROUNDS = 40
MESSAGES = 25
NEVER = float("-inf")
# Nothing may take the spaces for unneeded. The check compares the names, and the model does not know them.
SENDER = MEMBER | {"first_name": " Member ", "last_name": " Last "}
EXPORTED_NAME = " Member   Last "


class Sent(NamedTuple):
    """A version of a message as it really was."""

    message_id: int
    edited: float
    update_id: int
    text: str


class Row(NamedTuple):
    """What the tables should have of a message. The best version has the highest rank."""

    edited: float
    recorded: bool
    revision: int
    text: str

    @property
    def rank(self):
        return self[:3]


class Model:
    def __init__(self):
        self.rows, self.originals = {}, {}
        self.imports = 0

    def record(self, sent):
        self._put(self.rows, sent.message_id, Row(sent.edited, True, sent.update_id, sent.text))
        self._put(self.originals, sent.message_id, Row(sent.edited, True, sent.update_id, sent.text))

    def import_all(self, export):
        self.imports += 1
        self.rows = {message_id: row for message_id, row in self.rows.items() if message_id > 0}
        for sent in export:
            self._put(self.rows, sent.message_id, Row(sent.edited, False, self.imports, sent.text))

    @staticmethod
    def _put(rows, message_id, row):
        if message_id not in rows or row.rank > rows[message_id].rank:
            rows[message_id] = row


class RandomHistoryTests(MoveTestCase):
    def make_history(self):
        """Return all versions of all messages, in the order in which they came to be."""
        versions, update_id = [], 0
        for message_id in range(1, MESSAGES + 1):
            edited = NEVER
            for number in range(self.random.choice([1, 1, 1, 2, 3, 4])):
                update_id += self.random.randrange(1, 3)
                if number:  # Two edits may happen in the same second, even in the one in which the message was sent.
                    edited = max(edited, START + 60 * message_id) + self.random.choice([0, 0, 1, 1000])
                versions.append(Sent(message_id, edited, update_id, f"text {message_id} version {number}"))
        return versions

    def export_until(self, versions):
        """An export shows only the last version, and nothing of a message that has been deleted."""
        last = {sent.message_id: sent for sent in versions}
        early = [Sent(-number, NEVER, 0, f"early {self.random.random()}") for number in range(1, self.random.randrange(2, 5))]
        return early + [sent for sent in last.values() if self.random.random() < 0.9]

    def some(self, versions, share):
        return [sent for sent in versions if self.random.random() < share]

    async def do_import(self, export):
        messages = [exported(sent.message_id, sent.text, **{"from": EXPORTED_NAME}, **(
            {"edited_unixtime": str(int(sent.edited))} if sent.edited > NEVER else {})) for sent in export]
        self.random.shuffle(messages)
        self.export(*messages)
        await self.import_export()

    async def record(self, versions):
        """What the new bot does with them, in several transactions."""
        for sent in versions:
            original = self.received(sent)["json"]
            version = from_telegram(Update.de_json(json.loads(original), Bot("1:x")), [GROUP_ID], CommandRule(COMMANDS, "x_bot"), original)
            await HistoryStore(self.database).save([version])

    @staticmethod
    def received(sent):
        edit = {"kind": "edited_message", "edit_date": int(sent.edited)} if sent.edited > NEVER else {}
        return recorded(sent.text, update_id=sent.update_id, message_id=sent.message_id, sender=SENDER, **edit)

    def assert_like(self, model):
        rows = self.query("SELECT message_id, extract(epoch FROM edited_at)::float8, recorded, revision, text FROM messages")
        self.assertEqual({message_id: Row(*row) for message_id, *row in rows}, model.rows)
        originals = self.query("SELECT message_id, extract(epoch FROM edited_at)::float8, true, revision, data->>'update_id' FROM message_originals")
        self.assertEqual(
            {message_id: Row(*row) for message_id, *row in originals},
            {message_id: row._replace(text=str(row.revision)) for message_id, row in model.originals.items()},
        )

    async def test_random_histories(self):
        for seed in range(ROUNDS):
            self.random = random.Random(seed)
            used = self.random.random() < 0.7
            with self.subTest(seed=seed, used=used):
                self.query("TRUNCATE messages, message_originals, feature_state")
                self.query("ALTER SEQUENCE import_number RESTART")
                self.mongodb.documents.clear()
                await self.run_history(used)

    async def run_history(self, used):
        versions, model = self.make_history(), Model()
        stored = self.some(versions, 0.7) or versions
        self.mongodb.insert(*map(self.received, stored), *[old_import(sent.message_id, "old") for sent in self.some(versions, 0.1)])
        self.random.shuffle(self.mongodb.documents)  # Only their ids tell the order.
        if used:
            await make_ready(self.database)
            await status.begin_use(self.database)
        seen = self.some(versions, 0.4) if used else []
        self.random.shuffle(seen)
        halfway = self.random.randrange(1, len(versions))

        async def copy():
            await self.copy()
            if not used:
                model.rows, model.originals = {}, {}
            for sent in stored:
                model.record(sent)

        for step in self.random.choices(["copy", "import", "record", "both"] if used else ["copy", "import"], k=self.random.randrange(4)):
            match step:
                case "copy":
                    await copy()
                case "import":
                    export = self.export_until(versions[:halfway])
                    await self.do_import(export)
                    model.import_all(export)
                case "record":
                    some, seen = seen[:5], seen[5:]
                    await self.record(some)
                    for sent in some:
                        model.record(sent)
                case "both":
                    # If one of them fails, the others end too. Their transactions would keep the next history waiting.
                    async with asyncio.TaskGroup() as tasks:
                        for work in (copy(), self.record(seen[::2]), self.record(seen[1::2])):
                            tasks.create_task(work)
                    for sent in seen:
                        model.record(sent)
                    seen = []
            self.assert_like(model)

        await copy()
        export = self.export_until(versions)
        await self.do_import(export)
        model.import_all(export)
        await self.record(seen)
        for sent in seen:
            model.record(sent)
        self.assert_like(model)
        self.assertTrue(await self.verify(final=True), self.report)
        await self.assert_changes_are_noticed()

    async def assert_changes_are_noticed(self):
        """Whatever happens to a row that the sources know, the check has to see it."""
        recorded_ids = {document["mid"] for document in self.mongodb.documents if '"type": "message"' not in document["json"]}
        message_id = self.random.choice([-1, *sorted(recorded_ids)])
        change = self.random.choice([
            "DELETE FROM messages WHERE message_id = {}",
            "UPDATE messages SET text = text || '.' WHERE message_id = {}",
            "UPDATE messages SET text = '' WHERE message_id = {}",
            "UPDATE messages SET sender_id = 5 WHERE message_id = {}",
            "UPDATE messages SET edited_at = '-infinity', revision = -1, recorded = false WHERE message_id = {}",
            "INSERT INTO messages (chat_id, message_id, sender_id, sender_name, sent_at, edited_at, recorded, revision, kind, text) "
            "SELECT chat_id, 1000, sender_id, sender_name, sent_at, edited_at, true, revision, kind, text FROM messages WHERE message_id = {}",
        ]).format(message_id)
        with self.subTest(change):
            self.query(change)
            self.assertFalse(await self.verify(final=True), self.report)
