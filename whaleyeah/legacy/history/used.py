"""Which rows can be right although the sources do not say so, once the new bot has used the tables.

The new bot has recorded messages and edits since, and an import before the last one may have brought messages that have
been deleted since. So these are the rules for a row that differs from what the sources say:

1. Its original is still the one from MongoDB, or a later one that the new bot has recorded, which has to prove itself.
2. A recorded row is of a later version than the sources know, and says in everything what its own original says.
3. An imported row whose message the export has is exactly what the export says, except for the name: an import never
   changes a name that is stored.
4. Any other imported row comes from an import before the last one. The export may still have its message, but leave it out,
   for example because it is known by now that a bot has sent it. An import does not delete such rows.
5. An imported row has a later edit than its original. Otherwise the original would have won.
"""

import json
import math
from collections import defaultdict
from collections.abc import Collection
from itertools import batched

from ...tg.commands import NON_ASCII
from ...tool import Ids, say
from .evidence import Seen, read_update
from .expectation import State, Wanted
from .tables import Full, Tables


BATCH = 1000
# Every version of a message is better than this.
NOTHING = State(-math.inf, False, -math.inf, 0, 0, "", b"", b"", -math.inf, -1, b"")


class UsedTables:
    def __init__(self, commands: Collection[str | NON_ASCII]) -> None:
        self._commands = commands
        self._recorded, self._imported, self._names = Ids(), Ids(), Ids()
        self._to_prove: defaultdict[int, list[int]] = defaultdict(list)  # ids by chat

    def explain(self, chat: int, message_id: int, state: State, wanted: Wanted | None) -> bool:
        """Return whether the rules allow this row. If it has a later original, that is only certain after ``without_proof``."""
        known = wanted.state if wanted else NOTHING
        has_later_original = state.original_rank > known.original_rank
        if not has_later_original and (state.original_rank, state.original) != (known.original_rank, known.original):
            return False
        if state.recorded:
            allowed = has_later_original and state.rank > known.rank and state.original_rank == (state.edited, state.revision)
        elif state.original and state.original_edited >= state.edited:
            allowed = False
        elif wanted and wanted.exported:
            allowed = state.with_original_of(known) == known
        else:
            allowed = state.revision < 0
        if not allowed:
            return False

        if has_later_original:
            self._recorded.add(message_id)
            self._to_prove[chat].append(message_id)
        elif state.revision < 0:
            self._imported.add(message_id)
        else:
            self._names.add(message_id)
        return True

    async def without_proof(self, tables: Tables) -> list[int]:
        """Return the messages with a later original that does not say what the row says."""
        return [
            *[message_id for message_id in some if message_id not in proven]
            for chat, ids in self._to_prove.items()
            for some in batched(ids, BATCH)
            for proven in [{row.id for row in await tables.full(chat, some) if self._is_proven(row)}]
        ]

    def _is_proven(self, row: Full) -> bool:
        try:
            update = json.loads(row.original)
            # The name of the new bot is not known here, so a command with a name may be one for it, or just a text.
            seen, as_command = [read_update(update, row.original, [row.chat], commands) for commands in ((), self._commands)]
        except Exception:
            return False
        if not isinstance(seen, Seen) or (seen.id, seen.edited, seen.revision) != (row.id, row.original_edited, row.original_revision):
            return False
        if not row.recorded:
            return True
        texts = [version.text for version in (seen, as_command) if isinstance(version, Seen)]
        return row.text in texts and (
            (row.edited, row.revision, row.sent, row.sender, row.kind, row.name)
            == (seen.edited, seen.revision, seen.sent, seen.sender, seen.kind, seen.name)
        )

    def report(self) -> None:
        for ids, text in (
            (self._recorded, "were recorded or edited after the new bot had started"),
            (self._imported, "come from an import before the last one"),
            (self._names, "have a name of the sender that was stored before the last import"),
        ):
            if ids:
                say(f"{len(ids):,} messages {text}: {ids}")
