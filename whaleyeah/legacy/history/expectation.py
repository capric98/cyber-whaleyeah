"""Works out what the tables should contain, from the versions of messages that the two sources show.

These are the rules, once more and without SQL: the later edit wins, and any edit wins over none. If this does not decide, a
recorded version wins over an exported one, and then the higher update id wins. Of two documents without an update id the
one that was stored later wins. The name and the original are those of the recorded version that wins among the recorded
ones, because an export has only the present name and no original.
"""

import math
import struct
from collections import defaultdict
from collections.abc import Iterator
from hashlib import md5
from typing import NamedTuple

from .evidence import Seen


class State(NamedTuple):
    """A message in the tables, as it is or as it should be. Of long values there is only a digest."""

    edited: float  # seconds since 1970, or -inf
    recorded: bool
    revision: int  # update id of a recorded version; 0 for the last import, and negative for one before
    sent: float
    sender: int
    kind: str
    name: bytes
    text: bytes
    original_edited: float  # -inf also if there is no original
    original_revision: int  # -1 if there is no original
    original: bytes  # empty if there is no original

    @property
    def rank(self) -> tuple[float, bool, int]:
        return self.edited, self.recorded, self.revision

    @property
    def original_rank(self) -> tuple[float, int]:
        return self.original_edited, self.original_revision

    def with_original_of(self, other: State) -> State:
        return self._replace(
            name=other.name, original_edited=other.original_edited, original_revision=other.original_revision, original=other.original,
        )


class Wanted(NamedTuple):
    state: State
    exported: bool  # the export has a version of this message that belongs into the history
    left_out: bool  # the export has this message, but what it has does not belong into the history
    recent: bool  # recorded since the copy


class Expectation:
    """The wanted messages by chat and id. More than a million have to fit into the memory, so each one is packed.

    Add all exported messages first, and then the documents in the order in which they were stored.
    """

    LAYOUT = struct.Struct("<d?qdq9s16s16sdq16s???")  # The longest kind, animation, has 9 characters.
    LEFT_OUT = b""  # The export has the message, but it does not belong into the history.

    def __init__(self) -> None:
        self._chats: defaultdict[int, dict[int, bytes]] = defaultdict(dict)

    def add_left_out(self, chat: int, message_id: int) -> None:
        self._chats[chat].setdefault(message_id, self.LEFT_OUT)

    def add_exported(self, seen: Seen) -> None:
        before = self._get(seen.chat, seen.id)
        if before is None or seen.edited > before.state.edited:
            self._set(seen, Wanted(_state(seen, -math.inf, -1, b""), True, False, False))

    def add_recorded(self, seen: Seen, *, recent: bool) -> None:
        state = _state(seen, seen.edited, seen.revision, digest(seen.original))
        before = self._get(seen.chat, seen.id)
        exported, left_out = False, self._chats[seen.chat].get(seen.id) == self.LEFT_OUT
        if before is not None:
            exported, left_out = before.exported, before.left_out
            recent = recent or before.recent
            if state.original_rank < before.state.original_rank:  # another document wins
                state = before.state
            elif state.rank < before.state.rank:  # the export wins
                state = before.state.with_original_of(state)
        self._set(seen, Wanted(state, exported, left_out, recent))

    def is_in_the_export(self, chat: int, message_id: int) -> bool:
        if (packed := self._chats[chat].get(message_id)) is None:
            return False
        return packed == self.LEFT_OUT or (wanted := self._unpack(packed)).exported or wanted.left_out

    def pop(self, chat: int, message_id: int) -> Wanted | None:
        """Return what is wanted, and forget it. In the end only what the tables lack is left."""
        packed = self._chats[chat].pop(message_id, None)
        return self._unpack(packed) if packed else None

    def __iter__(self) -> Iterator[tuple[int, Wanted]]:
        for messages in self._chats.values():
            for message_id, packed in messages.items():
                if packed:
                    yield message_id, self._unpack(packed)

    def _get(self, chat: int, message_id: int) -> Wanted | None:
        packed = self._chats[chat].get(message_id)
        return self._unpack(packed) if packed else None

    def _set(self, seen: Seen, wanted: Wanted) -> None:
        state = wanted.state._replace(kind=wanted.state.kind.encode())
        self._chats[seen.chat][seen.id] = self.LAYOUT.pack(*state, *wanted[1:])

    def _unpack(self, packed: bytes) -> Wanted:
        *values, exported, left_out, recent = self.LAYOUT.unpack(packed)
        state = State(*values)
        return Wanted(state._replace(
            kind=state.kind.rstrip(b"\0").decode(), original=state.original if state.original_revision >= 0 else b"",
        ), exported, left_out, recent)


def _state(seen: Seen, original_edited: float, original_revision: int, original: bytes) -> State:
    return State(
        seen.edited, seen.recorded, seen.revision, seen.sent, seen.sender, seen.kind, digest(seen.name), digest(seen.text),
        original_edited, original_revision, original,
    )


def digest(text: str) -> bytes:
    return md5(text.encode(), usedforsecurity=False).digest()
