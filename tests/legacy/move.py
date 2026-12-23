"""The steps of the move, from a fake MongoDB to PostgreSQL."""

import contextlib
import io
import re
from pathlib import Path
from tempfile import TemporaryDirectory

from fake_export import GROUP_ID, write_export
from fake_telegram import BOT_ID
from integration.postgres import DatabaseTestCase
from legacy.fake_mongodb import ADDRESS, FakeMongoDB
from whaleyeah.features.history.importer import import_history
from whaleyeah.legacy.history.copying import copy
from whaleyeah.legacy.history.mongodb import old_history
from whaleyeah.legacy.history.verification import verify
from whaleyeah.storage import status
from whaleyeah.storage.database import Database
from whaleyeah.tg.commands import NON_ASCII, CommandRule


COMMANDS = ["help", "gemini", NON_ASCII]


def with_sorted_ids(line):
    """The rows come in any order, and so do the ids in a report."""
    text, colon, ids = line.rpartition(": ")
    return text + colon + ", ".join(sorted(ids.split(", "), key=int)) if re.fullmatch(r"-?\d+(, -?\d+)+", ids) else line


class MoveTestCase(DatabaseTestCase):
    """An old history in a fake MongoDB and empty tables."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.mongodb = FakeMongoDB()
        self.enterContext(self.mongodb.installed())
        self.path = Path(self.enterContext(TemporaryDirectory()), "result.json")
        self.database = await self.enterAsyncContext(Database(self.uri))
        self.query("TRUNCATE messages, message_originals, feature_state")

    async def copy(self, *, chats=(GROUP_ID, -1002)):
        """Copy the documents, and return the report without its first line."""
        with self.captured_output():
            async with old_history(ADDRESS, "whaleyeah") as source:
                self.assertIs(True, await copy(
                    source, self.database, chats=chats, commands=CommandRule(COMMANDS, None),
                ))
        return self.report[1:]

    def export(self, *messages, **options):
        write_export(self.path, messages, **options)

    async def import_export(self, path=None, *, chats=(GROUP_ID,), complete=True, bots=()):
        with self.captured_output():
            self.assertIs(True, await import_history(
                self.database, path or self.path, chats=chats, commands=CommandRule(COMMANDS, None), bots=[BOT_ID, *bots],
                complete=complete,
            ))

    async def verify(self, *exports, chats=(GROUP_ID,), final=False, bots=(), accepted=0, old_export=False):
        """Return whether everything matches. The report is in ``self.report``."""
        with self.captured_output():
            async with old_history(ADDRESS, "whaleyeah") as source:
                return await verify(
                    source, self.database, exports or [self.path], chats=chats, commands=COMMANDS, bots=[BOT_ID, *bots],
                    final=final, accepted=accepted, old_export=old_export,
                )

    @contextlib.contextmanager
    def captured_output(self):
        self.output = io.StringIO()
        with contextlib.redirect_stdout(self.output):
            yield
        self.report = [" ".join(line.split()) for line in self.output.getvalue().splitlines()]

    async def status(self):
        return (await status.read_status(self.database))[0]

    def stored(self, columns="message_id, text"):
        return self.query(f"""
            SELECT {columns} FROM messages AS m LEFT JOIN message_originals AS o USING (chat_id, message_id) ORDER BY chat_id, message_id
        """)
