"""Checks that the tables contain exactly what they should, by MongoDB and the exports.

First it works out from both sources which version of each message has to win. Then it compares this with every row of the
tables. How the documents and the exports are read is in ``evidence``, which version wins in ``expectation``, and the SQL in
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
from .evidence import OLD_IMPORT, Export, Seen, bots_in, read_document, read_exported
from .expectation import Expectation, State, Wanted
from .mongodb import OldHistory
from .tables import Tables, tables_at_one_moment
from .used import UsedTables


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
    source: OldHistory, database: Database, exports: Collection[str | PathLike[str]], *, chats: Collection[int],
    commands: Collection[str | NON_ASCII], bots: Collection[int], final: bool, accepted: int = 0,
    old_export: bool = False,
) -> bool:
    """Compare the tables with MongoDB and the exports. If everything matches and this is final, let the new bot start.

    An export contains one chat. Every configured chat that MongoDB knows needs one, because the old bot has missed messages.
    ``accepted`` is the number of documents and exported messages that cannot be read, if the owner has looked at them.
    With ``old_export`` the exports may be old, because the owner knows that the old bot has recorded everything since then.
    """
    async with only_tool(database) as tool:
        if final:  # Should this check stop halfway, an earlier one no longer counts.
            await withdraw_permission(database)
        status, copied_at = await read_status(database)
        sources = _Sources(chats, commands, bots, copied_at)
        for path in exports:
            await sources.read_export(path)
        await sources.read_documents(source)
        failures = sources.failures(accepted, final, old_export)
        async with tables_at_one_moment(database) as tables:
            used = UsedTables(commands) if status is Status.IN_USE else None
            failures += await _compare(tables, sources.expectation, used, final=final)
            failures += await _try_searches(tables)

        if failures:
            await withdraw_permission(database)
            say("\n- ".join(["NOT EVERYTHING IS RIGHT:", *failures]))
        else:
            if final:
                await permit_start(database, tool)
            if status is Status.IN_USE:  # Then it may always start.
                consequence = "The new bot may start."
            elif final:
                consequence = "The new bot may start, within an hour from now."
            else:
                consequence = "This check was not final, so it does not let the new bot start."
            say(f"Everything matches. {consequence}")
        return not failures


class _Sources:
    """Reads the exports and MongoDB, and accounts for every message and document."""

    def __init__(
        self, chats: Collection[int], commands: Collection[str | NON_ASCII], bots: Collection[int], copied_at: datetime | None,
    ) -> None:
        self._chats, self._commands, self._bots = chats, commands, bots
        self._copied_at = math.floor(copied_at.timestamp()) if copied_at else math.inf  # The ids of documents have full seconds.
        self.expectation = Expectation()
        self._unreadable = Ids()
        self._exported: dict[int, tuple[Seen, Seen]] = {}  # the first and the last message that belong into the history, by chat
        self._known_chats: set[int] = set()  # those that have any document
        self._undelivered = 0
        self._recorded: Counter[int] = Counter()  # documents that belong into the history, by chat
        self._recent = 0
        self._newer_than_the_export: dict[int, tuple[int, Seen]] = {}  # how many documents, and the first message, by chat
        self._old_imports = Ids()  # those that no export has
        self._early_old_imports = Ids()
        self._senders: Counter[int] = Counter()  # of the exported messages that belong into the history
        self._known_bots: set[int] = set()  # by MongoDB

    async def read_export(self, path: str | PathLike[str]) -> None:
        try:
            file = await asyncio.to_thread(open, path, "rb")
        except OSError as error:
            raise Problem(f"The export cannot be opened: {error.strerror}") from None
        try:
            export = await asyncio.to_thread(Export, file)
            if export.chat not in self._chats:
                raise Problem(f"This is an export of the chat {export.chat}, which is not configured.")
            if export.chat in self._exported:
                raise Problem(f"There are two exports of the chat {export.chat}.")
            batches, counts, progress = batched(export.messages(), BATCH), Counter(), Progress("exported messages")

            def read_batch() -> bool:
                messages = next(batches, ())
                counts.update([self._add_exported(export.chat, message) for message in messages])
                return bool(messages)

            while await asyncio.to_thread(read_batch):
                progress.at(counts.total())
        finally:
            await asyncio.to_thread(file.close)
        if export.chat not in self._exported:
            raise Problem("The export has no message that belongs into the history.")
        first, last = self._exported[export.chat]
        say(f"The export of the chat {export.chat} has {counts.total():,} messages. The first one is {_when(first)}, the last one {_when(last)}.")
        _say_counts(counts)

    def _add_exported(self, chat: int, message: Any) -> str:
        try:
            seen = read_exported(message, chat, self._commands, self._bots)
            if isinstance(seen, Seen):
                self.expectation.add_exported(seen)
            else:
                self.expectation.add_left_out(chat, message["id"])
        except Exception:
            number = message.get("id") if isinstance(message, dict) else None
            self._unreadable.add(f"exported message {number if type(number) is int else "without an id"}")
            return UNREADABLE
        if not isinstance(seen, Seen):
            return seen
        self._senders[seen.sender] += 1
        first, last = self._exported.get(chat, (seen, seen))
        self._exported[chat] = (seen if seen.id < first.id else first, seen if seen.id > last.id else last)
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
            say(f"{len(self._old_imports):,} documents of old imports have no message in an export, and stay behind: {self._old_imports}")
        if self._early_old_imports:
            say(
                f"{len(self._early_old_imports):,} documents of old imports are from before the group became a supergroup, and stay "
                f"behind. The export may have them with other ids: {self._early_old_imports}"
            )

    def _add_document(self, document: dict[str, Any]) -> str:
        try:
            seen = read_document(document, self._chats, self._commands)
            chat = document["chat"]
            if seen is OLD_IMPORT:
                if chat not in self._chats:  # An export has the id without the -100 in front, unless somebody has added it.
                    chat = -(10**12) - chat
                self._add_old_import(chat, document["mid"])
            else:
                self._known_bots.update(bots_in(json.loads(document["json"])))
            self._known_chats.add(chat)
            if isinstance(seen, Seen):
                recent = self._is_recent(document, seen)
                self.expectation.add_recorded(seen, recent=recent)
        except Exception:
            self._unreadable.add(f"document {document["_id"]}")
            return UNREADABLE
        if not isinstance(seen, Seen):
            return seen
        self._recorded[seen.chat] += 1
        self._recent += recent
        if seen.chat in self._exported and seen.id > self._exported[seen.chat][1].id:
            number, first = self._newer_than_the_export.get(seen.chat, (0, seen))
            self._newer_than_the_export[seen.chat] = number + 1, seen if seen.id < first.id else first
        return KEPT

    def _add_old_import(self, chat: int, message_id: int) -> None:
        if chat not in self._chats:
            return
        if message_id < 0:  # Every account has other ids for these.
            self._early_old_imports.add(message_id)
        elif not self.expectation.is_in_the_export(chat, message_id):
            self._old_imports.add(message_id)

    def _is_recent(self, document: dict[str, Any], seen: Seen) -> bool:
        """Whether the old bot has recorded or edited this since the copy began."""
        inserted_at = getattr(document["_id"], "generation_time", None)
        return max(inserted_at.timestamp() if inserted_at else 0, seen.edited) >= self._copied_at

    def failures(self, accepted: int, final: bool, old_export: bool) -> list[str]:
        """What could make the tables match although something is missing."""
        without_export = [chat for chat in self._chats if chat not in self._exported]
        for lacking, chats in (
            ("There is no export", [chat for chat in without_export if chat not in self._known_chats]),
            ("MongoDB has no recorded message", [chat for chat in self._chats if chat not in self._recorded]),
        ):
            if chats:
                say(f"{lacking} of the chat {", ".join(map(str, chats))}.")
        failures = [] if self._recorded else ["MongoDB has no recorded message of any configured chat"]
        if forgotten := [chat for chat in without_export if chat in self._known_chats]:
            failures.append(f"MongoDB has messages of the chat {", ".join(map(str, forgotten))}, but there is no export of it")
        if self._unreadable:
            say(f"Cannot be read: {self._unreadable}")
        if len(self._unreadable) > accepted:
            failures.append(f"{len(self._unreadable):,} documents or messages cannot be read, but {accepted:,} are accepted")
        if self._undelivered:
            failures.append(f"MongoDB has {self._undelivered:,} more documents than it has delivered")
        if bots := sorted(self._known_bots & self._senders.keys()):
            failures.append(
                f"{sum(self._senders[bot] for bot in bots):,} exported messages are from other bots. Begin again with copy, and give "
                f"import-history and verify the options {" ".join(f"--skip-sender {bot}" for bot in bots)}"
            )
        if final and self._recent:
            failures.append(f"{self._recent:,} documents are newer than the beginning of the copy, so the old bot was still running")
        for chat in self._exported:
            number, first = self._newer_than_the_export.get(chat, (0, None))
            newer = f"{number:,} recorded documents are newer than the last message in the export of the chat {chat}"
            if old_export:
                say(f"{newer}. The first of them is message {_when(first)}." if first else f"{newer}.")
            elif final and number > NEWER_THAN_THE_EXPORT:
                failures.append(
                    f"{newer}, so it is old. Export the chat again, or add --old-export if the old bot has recorded every message "
                    "since then"
                )
        return failures


async def _compare(tables: Tables, expectation: Expectation, used: UsedTables | None, *, final: bool) -> list[str]:
    """Compare every row with what is wanted, and return what is wrong."""
    await asyncio.to_thread(_say_expectation, expectation)
    wrong: defaultdict[str, Ids] = defaultdict(Ids)
    since_the_copy, number, matching, progress = Ids(), 0, 0, Progress("rows")
    async for rows in tables.rows():
        for chat, message_id, state in rows:
            wanted = expectation.pop(chat, message_id)
            if wanted and message_id < 0:  # Without --complete an import leaves these as one before has stored them.
                state = state._replace(revision=0)
            if wanted and state == wanted.state:
                matching += 1
            elif wanted and wanted.recent and not final and _is_older(state, wanted.state):
                since_the_copy.add(message_id)
            elif not (used and used.explain(chat, message_id, state, wanted)):
                for difference in _differences(state, wanted):
                    wrong[difference].add(message_id)
        number += len(rows)
        progress.at(number)
    for message_id, wanted in expectation:
        if wanted.recent and not final:
            since_the_copy.add(message_id)
        else:
            wrong["are missing" if message_id > 0 else "from before the group became a supergroup are missing"].add(message_id)
    for message_id in await used.without_proof(tables) if used else ():
        wrong["do not agree with their original"].add(message_id)

    say(f"The tables have {number:,} messages. {matching:,} of them are exactly as they should be.")
    if since_the_copy:
        say(f"{len(since_the_copy):,} were recorded since the copy, and are missing or older in the tables: {since_the_copy}")
    if used:
        used.report()
    return [f"{len(ids):,} messages {difference}: {ids}" for difference, ids in wrong.items()]


def _say_expectation(expectation: Expectation) -> None:
    recorded = exported = 0
    not_exported = Ids()
    for message_id, wanted in expectation:
        recorded += wanted.state.recorded
        exported += not wanted.state.recorded
        if not (wanted.exported or wanted.left_out):
            not_exported.add(message_id)
    say(f"So the tables should have {recorded + exported:,} messages: {recorded:,} as recorded, {exported:,} as exported.")
    if not_exported:
        say(
            f"{len(not_exported):,} recorded messages are in no export. They are newer, or were deleted, or the export is not "
            f"complete: {not_exported}"
        )


def _is_older(state: State, wanted: State) -> bool:
    """Whether the text or the original is from an older version. What is not older has to be right."""
    return state.rank < wanted.rank or (
        state.original_rank < wanted.original_rank and state.with_original_of(wanted) == wanted
    )


def _differences(state: State, wanted: Wanted | None) -> list[str]:
    if wanted is None:
        return ["should not be there"]
    if state.rank != wanted.state.rank:
        return [f"have {"an older" if state.rank < wanted.state.rank else "a newer"} version than they should"]
    return [f"have another {name}" for key, name in COLUMNS.items() if getattr(state, key) != getattr(wanted.state, key)]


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
