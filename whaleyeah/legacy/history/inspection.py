"""Counts what MongoDB contains, before anything is copied."""

import asyncio
import json
import re
from collections import Counter, defaultdict
from collections.abc import Collection
from typing import Any

from ...tg.commands import NON_ASCII
from ...tool import Progress, id_list, say
from .evidence import OLD_IMPORT, Seen, read_document, sent_message
from .mongodb import OldHistory


# Telegram names them as senders of messages that were sent as the group or as a channel.
PLACEHOLDERS = frozenset([1087968824, 136817688])
MARKER = re.compile(r"^\[\w\w\] ")  # such as [图片]


async def inspect(source: OldHistory, *, chats: Collection[int], commands: Collection[str | NON_ASCII], own_id: int) -> bool:
    """Count the documents by chat, origin and defect. Return whether all of them can be read."""
    findings, progress, number = _Findings(chats, commands), Progress("documents", await source.count()), 0
    async for documents in source.batches(newest_first=False):
        await asyncio.to_thread(findings.add, documents)
        number += len(documents)
        progress.at(number)
    say(f"MongoDB contains {number:,} documents:")
    say("\n".join(findings.report(own_id)))
    return not findings.unreadable


class _Findings:
    def __init__(self, chats: Collection[int], commands: Collection[str | NON_ASCII]) -> None:
        self._chats, self._commands = chats, commands
        self.unreadable: list[object] = []
        self._recorded: Counter[int] = Counter()  # by chat
        self._imported: Counter[int] = Counter()
        self._outcomes: Counter[str] = Counter()  # of the recorded messages in the configured chats
        self._defects: Counter[str] = Counter()
        self._import_defects: Counter[str] = Counter()
        self._messages: defaultdict[int, set[int]] = defaultdict(set)  # ids by chat
        self._bots: Counter[int] = Counter()

    def add(self, documents: list[dict[str, Any]]) -> None:
        for document in documents:
            try:
                seen = read_document(document, self._chats, self._commands)
                message = sent_message(update := json.loads(document["json"]))
                repeated = document["mid"] in self._messages[document["chat"]]
                text = message.get("text") or message.get("caption") or ""
                stored = document["text"]
                plain = stored if stored == text else MARKER.sub("", stored)
            except Exception:
                self.unreadable.append(document["_id"])
                continue
            self._messages[document["chat"]].add(document["mid"])
            if seen is OLD_IMPORT:
                self._imported[document["chat"]] += 1
                self._import_defects.update(name for name, found in {
                    "without a text": not text,
                    "from before the group became a supergroup": document["mid"] < 0,
                    "stored more than once": repeated,
                }.items() if found)
                continue

            self._recorded[document["chat"]] += 1
            self._bots.update(user["id"] for user in _users(message) if user.get("is_bot"))
            if document["chat"] not in self._chats:
                continue
            self._outcomes["to be copied" if isinstance(seen, Seen) else seen] += 1
            self._defects.update(name for name, found in {
                "contain the message instead of the update": "update_id" not in update,
                "have a text that was put together wrongly": plain != text,
                "have a marker before the text": plain != stored,
                "are another version of a message": repeated,
            }.items() if found)

    def report(self, own_id: int) -> list[str]:
        def table(title: str, counts: Counter[Any], wording: str = "{}") -> list[str]:
            return [title, *[f"{number:>12,} {wording.format(what)}" for what, number in counts.most_common()]] if counts else []

        bots = sorted(self._bots.keys() - PLACEHOLDERS - {own_id})
        return [
            *table("Recorded, by chat:", self._recorded),
            *table("Of these, in the configured chats:", self._outcomes),
            *table("Defects that the copy repairs:", self._defects),
            *table("Imported by the old script, by exported chat id. A new export replaces them:", self._imported),
            *table("Of these:", self._import_defects),
            *([f"These documents cannot be read: {id_list(self.unreadable)}"] if self.unreadable else []),
            *([
                f"{len(bots)} other bots have written. An export does not tell that they are bots, so give import-history and "
                f"verify the options {" ".join(f"--skip-sender {bot}" for bot in bots)}"
            ] if bots else []),
        ]


def _users(message: dict[str, Any]) -> list[dict[str, Any]]:
    """Who has written the message and the one that it replies to."""
    return [part["from"] for part in (message, message.get("reply_to_message", {})) if "from" in part]
