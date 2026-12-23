"""Checks that the tables contain exactly what they should, by MongoDB and an export.

First it works out from both sources which version of each message has to win. Then it compares this with every row of the
tables. How the documents and the export are read is in ``evidence``, which version wins in ``expectation``, and the SQL in
``tables``. None of them uses the code that has copied and imported, so a mistake there shows as a difference.
"""

import asyncio
import json
import math
import re
from collections import Counter, defaultdict
from collections.abc import Collection
from datetime import UTC, datetime
from itertools import batched
from os import PathLike
from typing import Any

from ...storage.database import Database
from ...storage.status import Status, only_tool, permit_start, read_status, withdraw_permission
from ...tg.commands import NON_ASCII
from ...tool import Ids, Problem, Progress, say
from .evidence import OLD_IMPORT, Export, Seen, read_document, read_exported, read_update
from .expectation import Expectation, State, Wanted
from .mongodb import OldHistory
from .tables import Full, Tables, tables_at_one_moment


BATCH = 1000
SEARCHES = 12
# So many of the last recorded messages may be missing in a new export, because somebody has deleted them.
NEWER_THAN_THE_EXPORT = 10

KEPT = "belong into the history"
UNREADABLE = "cannot be read"
COLUMNS = {
    "sent": "time", "sender": "sender", "kind": "kind", "name": "name of the sender", "text": "text",
    "original_edited": "edit time of the original", "original_revision": "revision of the original", "original": "original",
}


async def verify(
    source: OldHistory, database: Database, path: str | PathLike[str], *, chats: Collection[int],
    commands: Collection[str | NON_ASCII], bots: Collection[int], final: bool, accepted: int = 0,
) -> bool:
    """Compare the tables with MongoDB and the export. If everything matches and this is final, let the new bot start.

    ``accepted`` is the number of documents and exported messages that cannot be read, if the owner has looked at them.
    """
    async with only_tool(database) as tool:
        if final:  # Should this check stop halfway, an earlier one no longer counts.
            await withdraw_permission(database)
        status, copied_at = await read_status(database)
        sources = _Sources(chats, commands, bots, copied_at)
        await sources.read_export(path)
        await sources.read_documents(source)
        failures = sources.failures(accepted, final)
        async with tables_at_one_moment(database) as tables:
            failures += await _compare(tables, sources.expectation, used=status is Status.IN_USE, final=final)
            failures += await _try_searches(tables)

        if failures:
            await withdraw_permission(database)
            say("\n- ".join(["NOT EVERYTHING IS RIGHT:", *failures]))
        elif not final:
            say("Everything matches. This check was not final, so the new bot does not start yet.")
        else:
            await permit_start(database, tool)
            say("Everything matches. The new bot may start" + ("." if status is Status.IN_USE else ", within an hour from now."))
        return not failures


class _Sources:
    """Reads the export and MongoDB, and accounts for every message and document."""

    def __init__(
        self, chats: Collection[int], commands: Collection[str | NON_ASCII], bots: Collection[int], copied_at: datetime | None,
    ) -> None:
        self._chats, self._commands, self._bots = chats, commands, bots
        self._copied_at = math.floor(copied_at.timestamp()) if copied_at else math.inf  # The ids of documents have full seconds.
        self.expectation = Expectation()
        self._unreadable = Ids()
        self._exported_ids: tuple[Seen, Seen] | None = None  # the first and the last message that belong into the history
        self._documents = 0
        self._undelivered = 0
        self._recorded: Counter[int] = Counter()  # documents that belong into the history, by chat
        self._recent = 0
        self._newer_than_the_export = 0
        self._old_imports = Ids()  # those that the export does not have

    async def read_export(self, path: str | PathLike[str]) -> None:
        try:
            file = await asyncio.to_thread(open, path, "rb")
        except OSError as error:
            raise Problem(f"The export cannot be opened: {error.strerror}") from None
        try:
            export = await asyncio.to_thread(Export, file)
            if export.chat not in self._chats:
                raise Problem(f"This is an export of the chat {export.chat}, which is not configured.")
            batches, counts, progress = batched(export.messages(), BATCH), Counter(), Progress("exported messages")

            def read_batch() -> bool:
                messages = next(batches, ())
                counts.update([self._add_exported(export.chat, message) for message in messages])
                return bool(messages)

            while await asyncio.to_thread(read_batch):
                progress.at(counts.total())
        finally:
            await asyncio.to_thread(file.close)
        if self._exported_ids is None:
            raise Problem("The export has no message that belongs into the history.")
        first, last = self._exported_ids
        say(f"The export has {counts.total():,} messages. The first one is {_when(first)}, the last one {_when(last)}.")
        _say_counts(counts)

    def _add_exported(self, chat: int, message: Any) -> str:
        try:
            seen = read_exported(message, chat, self._commands, self._bots)
            if isinstance(seen, Seen):
                self.expectation.add_exported(seen)
            else:
                self.expectation.add_left_out(chat, message["id"])
        except Exception:
            self._unreadable.add(f"exported message {message.get("id") if isinstance(message, dict) else "without an id"}")
            return UNREADABLE
        if not isinstance(seen, Seen):
            return seen
        first, last = self._exported_ids or (seen, seen)
        self._exported_ids = (seen if seen.id < first.id else first, seen if seen.id > last.id else last)
        return KEPT

    async def read_documents(self, source: OldHistory) -> None:
        """Read MongoDB by ascending id, as the expectation needs it."""
        total, counts = await source.count(), Counter()
        progress = Progress("documents", total)
        async for documents in source.batches(newest_first=False):
            await asyncio.to_thread(lambda: counts.update([self._add_document(document) for document in documents]))
            progress.at(counts.total())
        self._undelivered = max(total - counts.total(), 0)
        say(f"MongoDB has {counts.total():,} documents:")
        _say_counts(counts)
        if self._old_imports:
            say(f"{len(self._old_imports):,} documents of old imports have no message in the export, and stay behind: {self._old_imports}")

    def _add_document(self, document: dict[str, Any]) -> str:
        try:
            seen = read_document(document, self._chats, self._commands)
            if seen is OLD_IMPORT:
                chat = -(10**12) - document["chat"]
                if chat in self._chats and not self.expectation.is_exported(chat, document["mid"]):
                    self._old_imports.add(document["mid"])
            elif isinstance(seen, Seen):
                recent = self._is_recent(document, seen)
                self.expectation.add_recorded(seen, recent=recent)
        except Exception:
            self._unreadable.add(f"document {document["_id"]}")
            return UNREADABLE
        if not isinstance(seen, Seen):
            return seen
        self._recorded[seen.chat] += 1
        self._recent += recent
        self._newer_than_the_export += seen.id > self._exported_ids[1].id
        return KEPT

    def _is_recent(self, document: dict[str, Any], seen: Seen) -> bool:
        """Whether the old bot has recorded or edited this since the copy began."""
        inserted_at = getattr(document["_id"], "generation_time", None)
        return max(inserted_at.timestamp() if inserted_at else 0, seen.edited) >= self._copied_at

    def failures(self, accepted: int, final: bool) -> list[str]:
        """What could make the tables match although something is missing."""
        failures = [
            f"MongoDB has no recorded message of the chat {chat}" for chat in self._chats if not self._recorded[chat]
        ]
        if self._unreadable:
            say(f"Cannot be read: {self._unreadable}")
        if len(self._unreadable) > accepted:
            failures.append(f"{len(self._unreadable):,} documents or messages cannot be read, but {accepted:,} are accepted")
        if self._undelivered:
            failures.append(f"MongoDB has {self._undelivered:,} more documents than it has delivered")
        if final and self._recent:
            failures.append(f"{self._recent:,} documents are newer than the beginning of the copy, so the old bot was still running")
        if final and self._newer_than_the_export > NEWER_THAN_THE_EXPORT:
            failures.append(f"{self._newer_than_the_export:,} recorded messages are newer than the last exported one, so the export is old")
        return failures


async def _compare(tables: Tables, expectation: Expectation, *, used: bool, final: bool) -> list[str]:
    """Compare every row with what is wanted, and return what is wrong. ``used`` means by the new bot."""
    _say_expectation(expectation)
    wrong: defaultdict[str, Ids] = defaultdict(Ids)
    since_the_copy, later = Ids(), _Later()
    number, matching, progress = 0, 0, Progress("rows")
    async for rows in tables.rows():
        for chat, message_id, state in rows:
            wanted = expectation.pop(chat, message_id)
            if wanted and state == wanted.state:
                matching += 1
            elif wanted and wanted.recent and not final:
                since_the_copy.add(message_id)
            elif not (used and later.explains(chat, message_id, state, wanted)):
                for difference in _differences(state, wanted):
                    wrong[difference].add(message_id)
        number += len(rows)
        progress.at(number)
    for message_id, wanted in expectation:
        if wanted.recent and not final:
            since_the_copy.add(message_id)
        else:
            wrong["are missing" if message_id > 0 else "from before the group became a supergroup are missing"].add(message_id)
    for message_id in await later.without_proof(tables):
        wrong["do not agree with their original"].add(message_id)

    say(f"The tables have {number:,} messages. {matching:,} of them are exactly as they should be.")
    if since_the_copy:
        say(f"{len(since_the_copy):,} were recorded since the copy, and are missing or older in the tables: {since_the_copy}")
    later.report()
    return [f"{len(ids):,} messages {difference}: {ids}" for difference, ids in wrong.items()]


def _say_expectation(expectation: Expectation) -> None:
    recorded = exported = 0
    not_exported = Ids()
    for message_id, wanted in expectation:
        recorded += wanted.state.recorded
        exported += not wanted.state.recorded
        if not wanted.exported:
            not_exported.add(message_id)
    say(f"So the tables should have {recorded + exported:,} messages: {recorded:,} as recorded, {exported:,} as exported.")
    if not_exported:
        say(f"{len(not_exported):,} recorded messages are not in the export. They were deleted, or it is not complete: {not_exported}")


def _differences(state: State, wanted: Wanted | None) -> list[str]:
    if wanted is None:
        return ["should not be there"]
    if state.rank != wanted.state.rank:
        return [f"have {"an older" if state.rank < wanted.state.rank else "a newer"} version than they should"]
    return [f"have another {name}" for key, name in COLUMNS.items() if getattr(state, key) != getattr(wanted.state, key)]


class _Later:
    """Rows that can be right although the sources do not say so, once the new bot has used the tables.

    It may have recorded a message or an edit. Its original then proves that. Or the row comes from an earlier import.
    """

    def __init__(self) -> None:
        self._recorded, self._imported, self._names = Ids(), Ids(), Ids()
        self._to_prove: defaultdict[int, list[int]] = defaultdict(list)  # ids by chat

    def explains(self, chat: int, message_id: int, state: State, wanted: Wanted | None) -> bool:
        if wanted and (state.rank < wanted.state.rank or state.original_rank < wanted.state.original_rank):
            return False
        if wanted and state.rank == wanted.state.rank and state.with_original_of(wanted.state) != wanted.state:
            return False

        if state.original != (wanted.state.original if wanted else b""):
            self._recorded.add(message_id)
            self._to_prove[chat].append(message_id)
        elif wanted and state.rank == wanted.state.rank:
            self._names.add(message_id)
        elif state.recorded or (wanted and wanted.exported):  # without an original, or from a later export than this one
            return False
        else:
            self._imported.add(message_id)
        return True

    async def without_proof(self, tables: Tables) -> list[int]:
        """Return the messages that the new bot cannot have recorded in this way."""
        return [
            *[message_id for message_id in some if message_id not in proven]
            for chat, ids in self._to_prove.items()
            for some in batched(ids, BATCH)
            for proven in [{row.id for row in await tables.full(chat, some) if _agrees_with_its_original(row)}]
        ]

    def report(self) -> None:
        for ids, text in (
            (self._recorded, "were recorded or edited after the new bot had started"),
            (self._imported, "come from an earlier import, and this export does not have them"),
            (self._names, "have a name of the sender from an earlier import"),
        ):
            if ids:
                say(f"{len(ids):,} messages {text}: {ids}")


def _agrees_with_its_original(row: Full) -> bool:
    try:
        # Without commands, because the new bot knows its own name and so decides better which commands are for it.
        seen = read_update(json.loads(row.original), row.original, [row.chat], commands=())
    except Exception:
        return False
    if not isinstance(seen, Seen) or (seen.id, seen.edited, seen.revision) != (row.id, row.original_edited, row.original_revision):
        return False
    if not row.recorded:  # An import has a later edit, and the original belongs to the version before.
        return True
    became_command = not row.text and seen.edited > -math.inf and seen.text.lstrip().startswith("/")
    return (row.text == seen.text or became_command) and (
        (row.edited, row.revision, row.sent, row.sender, row.kind, row.name)
        == (seen.edited, seen.revision, seen.sent, seen.sender, seen.kind, seen.name)
    )


async def _try_searches(tables: Tables) -> list[str]:
    """Look for words of some messages with and without the index, and return what is wrong. The index must not hide any."""
    if not await tables.has_index():
        return ["the index messages_search is missing or damaged"]
    results = [
        result for text in await tables.sample_texts(SEARCHES)
        if (result := await tables.search((re.findall(r"[a-z0-9]{2,}|[\u4e00-\u9fff]{2,4}", text) or text.split())[:2]))
    ]
    found = sum(without_index[0] for _, without_index in results)
    say(f"{len(results)} searches for words from the messages found {found:,} messages without the index.")
    if not found:
        return ["no search could be tried"]
    return [
        f"a search found {with_index[0]:,} messages with the index, but {without_index[0]:,} without it"
        for with_index, without_index in results if with_index != without_index
    ]


def _say_counts(counts: Counter[str]) -> None:
    say("\n".join([f"{number:>12,} {reason}" for reason, number in counts.most_common()]))


def _when(seen: Seen) -> str:
    return f"{seen.id}, sent {datetime.fromtimestamp(seen.sent, UTC):%Y-%m-%d %H:%M} UTC"
