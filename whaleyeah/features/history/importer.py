"""Adds the messages of a Telegram Desktop export to the history: python -m whaleyeah import-history"""

import asyncio
from collections import Counter
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Collection, Iterable
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass, field
from enum import Enum
from os import PathLike
from typing import Any, BinaryIO

import ijson
import psycopg

from ...storage.database import Database
from ...storage.status import only_tool, withdraw_permission
from ...tg.commands import CommandRule
from ...tool import Ids, Problem, Progress, say
from .messages import LeftOut, from_export
from .store import HistoryStore, Outcome, Save, Version


BATCH = 1000  # messages in one transaction, so that a running bot never waits long
BUFFER = 256 * 1024  # bytes

# A value that PostgreSQL does not accept, one that breaks a rule of the tables, and None where the store needs a text or number.
# Any other error is one of the server or the connection, and has to stop the tool.
REFUSED = psycopg.DataError, psycopg.IntegrityError, TypeError

OUTCOMES: dict[Outcome, str] = {
    "new": "new",
    "changed": "with another text or kind than before",
    "same": "newer than before, but with the same text",
    "kept": "for which this or a better version is stored already",
}


async def import_history(
    database: Database, path: str | PathLike[str], *, chats: Collection[int], commands: CommandRule, bots: Collection[int],
    complete: bool,
) -> bool:
    """Import an export of one of the chats. Messages of the bots are left out.

    Messages from before the group became a supergroup have negative ids, which are different in every export. They can
    only be replaced as a whole, which ``complete`` allows.
    """
    # One open file for everything, because somebody may put another export in its place meanwhile.
    async with _open(path) as file:
        return await _import(database, file, chats, commands, bots, complete)


async def _import(
    database: Database, file: _File, chats: Collection[int], commands: CommandRule, bots: Collection[int], complete: bool,
) -> bool:
    chat_id = await _read_chat_id(file)
    if chat_id not in chats:
        raise Problem(f"This is an export of the chat {chat_id}, but the configuration names {", ".join(map(str, chats))}.")

    store = HistoryStore(database)
    async with only_tool(database):
        await withdraw_permission(database)
        revision = await store.next_import()
        say(f"Import {revision} for the chat {chat_id}:")
        tally, early = Tally(), Tally()
        replacing = store.replacing_early_messages(chat_id) if complete else nullcontext((0, None))
        async with replacing as (replaced, save_early):
            async for messages in _read_batches(file):
                versions = tally.convert(
                    messages, lambda message: from_export(message, chat_id, revision, commands, bots), _name,
                )
                await tally.save(store.save, [version for version in versions if version.message_id >= 0])
                if save_early is None:
                    early.left_out[LeftOut.EARLY] += sum(version.message_id < 0 for version in versions)
                else:
                    await early.save(save_early, [version for version in versions if version.message_id < 0])
            unreadable = ", ".join([str(ids) for ids in (tally.unreadable, early.unreadable) if ids])
            if replaced and (unreadable or not early.total):
                reason = f"it has some that cannot be read: {unreadable}" if unreadable else "it has none, so it is not complete"
                raise Problem(
                    f"{replaced:,} messages from before the group became a supergroup are stored. This export cannot replace them, "
                    f"because {reason}. They stay, and the others have been imported. Run the import without --complete."
                )

        if not tally.total + early.total:
            raise Problem("The export contains no messages.")
        say(f"The export contains {tally.total + early.total:,} messages:")
        say(tally.report())
        if early.total:
            say(f"{early.total:,} from before the group became a supergroup, instead of {replaced:,} before:")
            say(early.report())
        await store.vacuum()
    return True


@dataclass(slots=True)
class Tally:
    """Converts and saves messages, and counts what becomes of them."""

    outcomes: Counter[Outcome] = field(default_factory=Counter)
    left_out: Counter[Enum] = field(default_factory=Counter)
    unreadable: Ids = field(default_factory=Ids)

    @property
    def total(self) -> int:
        return self.outcomes.total() + self.left_out.total() + len(self.unreadable)

    def convert[T](
        self, sources: Iterable[T], read: Callable[[T], Version | Enum], name: Callable[[T], str],
    ) -> list[Version]:
        """Return the versions to save, and count the reasons for which the others are left out.

        A source of an unexpected form is noted by its name, and does not stop the tool.
        """
        versions = []
        for source in sources:
            try:
                version = read(source)
            except Exception:
                self.unreadable.add(name(source))
                continue
            if isinstance(version, Version):
                versions.append(version)
            else:
                self.left_out[version] += 1
        return versions

    async def save(self, save: Save, versions: list[Version]) -> None:
        """Save versions, except those that cannot be stored although they looked right: one must not stop all others."""
        if not versions:
            return
        try:
            self.outcomes.update(await save(versions))
        except REFUSED:
            if len(versions) == 1:
                self.unreadable.add(f"message {versions[0].message_id}")
                return
            half = len(versions) // 2
            await self.save(save, versions[:half])
            await self.save(save, versions[half:])

    def report(self) -> str:
        lines = [
            *[(self.outcomes[outcome], text) for outcome, text in OUTCOMES.items()],
            *[(number, f"left out: {reason.value}") for reason, number in self.left_out.most_common()],
            (len(self.unreadable), f"cannot be read: {self.unreadable}"),
        ]
        return "\n".join([f"{number:>12,} {text}" for number, text in lines if number])


async def _read_chat_id(file: _File) -> int:
    """Read the beginning of an export up to the messages, and refuse what does not belong to a supergroup."""
    header: dict[str, Any] = {}
    async for key, event, value in ijson.parse_async(file, buf_size=BUFFER):
        if key in ("name", "type", "id"):
            header[key] = value
        elif event == "map_key" and value not in ("name", "type", "id"):
            break
    match header:
        case {"type": "private_supergroup" | "public_supergroup", "id": int(number)} if value == "messages":
            return -(10**12 + number)
        case {"type": "private_group"}:
            raise Problem(
                "This is an export of a basic group. There Telegram numbers the messages differently for every account, so "
                "they cannot be matched with what the bot sees. Only supergroups can be imported."
            )
        case {"type": str(kind)}:
            raise Problem(f"This is an export of the type {kind}. Only the export of a supergroup can be imported.")
    raise Problem(
        "This is not the export of one chat. Open the group in Telegram Desktop, choose \"Export chat history\", and the "
        "format JSON."
    )


async def _read_batches(file: _File) -> AsyncIterator[list[Any]]:
    progress, number, batch = Progress("messages"), 0, []
    await file.rewind()
    async for message in ijson.items_async(file, "messages.item", buf_size=BUFFER):
        number += 1
        batch.append(message)
        if len(batch) == BATCH:
            yield batch
            batch = []
            progress.at(number)
    if batch:
        yield batch


def _name(message: Any) -> str:
    match message:
        case {"id": int(number)}:
            return f"message {number}"
    return "a message without an id"


@asynccontextmanager
async def _open(path: str | PathLike[str]) -> AsyncGenerator[_File]:
    """Open an export for ijson. Its errors quote the file, so they are not shown."""
    try:
        file = await asyncio.to_thread(open, path, "rb")
    except OSError as error:
        raise Problem(f"The export cannot be opened: {error.strerror}") from None
    try:
        yield _File(file)
    except ijson.JSONError:
        raise Problem("The export is damaged or not complete, or it is no JSON file. Export the chat again.") from None
    finally:
        await asyncio.to_thread(file.close)


class _File:
    """Reads in threads."""

    def __init__(self, file: BinaryIO) -> None:
        self._file = file

    async def read(self, size: int) -> bytes:
        return await asyncio.to_thread(self._file.read, size)

    async def rewind(self) -> None:
        await asyncio.to_thread(self._file.seek, 0)
