"""Answers the same queries with the search of the old bot and with the new one, so that the owner can compare them.

Only this needs jieba, which the new search does not. So both can be removed together with the old search.
"""

import asyncio
import json
import os
import time
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from statistics import median

import jieba

from ...features.history.store import MOST_COUNTED, HistoryStore
from ...features.history.words import split, trim_tokens
from ...storage.database import Database
from ...storage.status import only_tool
from ...tool import Problem, Progress, say
from .evidence import sent_message
from .mongodb import OldHistory
from .tables import tables_at_one_moment


COMPARED = 100  # so many of the newest messages that each search finds
SHOWN = 20  # so many messages that only one search finds
OLD_PAGE = 11  # messages that the old search reads for its first page

type Key = tuple[int, int]  # ids of the chat and the message


@dataclass(frozen=True, slots=True)
class Found:
    sent_at: datetime
    text: str


@dataclass(slots=True)
class Answer:
    seconds: float  # until the first page is there
    total: int = 0
    found: dict[Key, Found] = field(default_factory=dict)  # the newest, at most COMPARED
    notes: list[str] = field(default_factory=list)
    nearest: bool = False  # these messages do not match, but come closest
    failed: bool = False

    def reaches(self, message: Found) -> bool:
        """Whether this message would be among the found ones if this search accepted it."""
        return len(self.found) < COMPARED or message.sent_at >= min(found.sent_at for found in self.found.values())


async def compare(source: OldHistory, database: Database, path: str, *, chats: Collection[int]) -> bool:
    """Write a report next to the file with the queries, one per line. Return whether every query was answered."""
    queries = await asyncio.to_thread(_read_queries, Path(path))
    report = Path(path).with_name(f"compare-{datetime.now():%Y%m%d-%H%M%S}.txt")
    # It contains messages, so nobody else may read it. Better to find out now that it cannot be written.
    try:
        await asyncio.to_thread(lambda: os.close(os.open(report, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)))
    except OSError as error:
        raise Problem(f"The report {report} cannot be written: {error.strerror}") from None

    jieba.setLogLevel("WARNING")
    await asyncio.to_thread(jieba.initialize)  # Otherwise the first query would have to wait for it.
    store, progress, answers = HistoryStore(database), Progress("queries", len(queries)), []
    async with only_tool(database):
        for query in queries:
            answers.append((await _ask_old(source, chats, query), await _ask_new(store, chats, query)))
            progress.at(len(answers))
        async with tables_at_one_moment(database) as tables:
            stored = {
                (chat, message_id) for chat in chats
                for message_id in await tables.existing(chat, [key[1] for old, _ in answers for key in old.found if key[0] == chat])
            }

    differing = sum(old.found.keys() != new.found.keys() for old, new in answers)
    summary = [
        f"{len(queries)} queries. The two searches find different messages for {differing} of them.",
        f"{sum(new.nearest for _, new in answers)} needed the second search, because no message matches.",
        *[f"The {name} search took {_milliseconds(median(times))} in the middle, and {_milliseconds(max(times))} at most."
          for name, times in (("old", [old.seconds for old, _ in answers]), ("new", [new.seconds for _, new in answers]))],
    ]
    failed = sum(new.failed for _, new in answers)
    if failed:
        summary.append(f"The new search did not finish in time for {failed} of them.")
    legend = "The report compares the newest messages that each search finds. All times are in UTC."
    sections = [legend, *[_section(query, old, new, stored) for query, (old, new) in zip(queries, answers, strict=True)]]
    await asyncio.to_thread(report.write_text, "\n\n".join(["\n".join(summary), *sections]) + "\n", "utf-8")
    say("\n".join(summary))
    say(f"The report is in {report}. It contains messages, so do not keep it longer than you need it.")
    return not failed


def _read_queries(path: Path) -> list[str]:
    try:
        lines = path.read_text("utf-8-sig").splitlines()
    except OSError as error:
        raise Problem(f"The queries cannot be read: {error.strerror}") from None
    except UnicodeDecodeError:
        raise Problem("The file with the queries is not in UTF-8.") from None
    queries = [line.strip() for line in lines if line.strip()]
    if not queries:
        raise Problem("The file with the queries is empty. Write one query per line.")
    return queries


async def _ask_old(source: OldHistory, chats: Collection[int], query: str) -> Answer:
    start, notes = time.perf_counter(), []
    *before, last = query.split(" ")
    try:
        page = int(last)
    except ValueError:
        pass
    else:
        query = " ".join(before)
        notes.append(f"it takes the {page} for the number of a page")
    words = trim_tokens(await split(query.strip()))
    notes.append(f"words: {", ".join(words) or "none, so it answers nothing"}")
    if not words:
        return Answer(time.perf_counter() - start, notes=notes)
    total, _ = await source.search(chats, words, OLD_PAGE)
    seconds = time.perf_counter() - start
    _, documents = await source.search(chats, words, COMPARED)
    found = {}
    for document in documents:
        # Old imports have an incomplete id of the chat.
        chat = document["chat"] if document["chat"] in chats else -(10**12) - document["chat"]
        try:
            message = sent_message(json.loads(document["json"]))
            text = message.get("text") or message.get("caption") or ""
        except Exception:
            text = "(cannot be read)"
        found[chat, document["mid"]] = Found(document["date"].replace(tzinfo=UTC), text)
    return Answer(seconds, total, found, notes)


async def _ask_new(store: HistoryStore, chats: Collection[int], query: str) -> Answer:
    start = time.perf_counter()
    try:
        page = first = await store.search(chats, query)
        seconds = time.perf_counter() - start
        messages = [*page.messages]
        while page.next and len(messages) < COMPARED:
            page = await store.search(chats, query, page.next)
            messages += page.messages
    except TimeoutError:
        return Answer(time.perf_counter() - start, notes=["it did not finish in time"], failed=True)
    found = {(message.chat_id, message.message_id): Found(message.sent_at.astimezone(UTC), message.text)
             for message in messages}
    notes = ["none match, these come closest"] if first.nearest else []
    return Answer(seconds, first.total or 0, found, notes, nearest=first.nearest)


def _section(query: str, old: Answer, new: Answer, stored: Collection[Key]) -> str:
    only_old = {key: message for key, message in old.found.items() if key not in new.found and new.reaches(message)}
    only_new = {key: message for key, message in new.found.items() if key not in old.found and old.reaches(message)}
    lines = [
        f"=== {query}",
        _headline("old", old),
        _headline("new", new),
        f"both: {len(old.found.keys() & new.found.keys())} of the newest {COMPARED}",
    ]
    for name, messages in (("old", only_old), ("new", only_new)):
        if messages:
            lines.append(f"only the {name} search:")
            lines += _list(messages, stored if name == "old" else messages)
    return "\n".join(lines)


def _headline(name: str, answer: Answer) -> str:
    total = f"{answer.total:,}" + (" or more" if name == "new" and answer.total >= MOST_COUNTED else "")
    return "; ".join([f"{name}: {total} messages in {_milliseconds(answer.seconds)}", *answer.notes])


def _list(messages: dict[Key, Found], stored: Collection[Key]) -> Iterable[str]:
    ordered = sorted(messages.items(), key=lambda item: item[1].sent_at, reverse=True)
    for key, message in ordered[:SHOWN]:
        reason = "" if key in stored else " (not in PostgreSQL)"
        yield f"  {message.sent_at:%Y-%m-%d %H:%M} {key[1]}{reason}: {" ".join(message.text.split())[:100]}"
    if len(ordered) > SHOWN:
        yield f"  and {len(ordered) - SHOWN} more"


def _milliseconds(seconds: float) -> str:
    return f"{1000 * seconds:,.0f} ms"
