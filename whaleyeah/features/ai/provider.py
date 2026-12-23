"""What the chat flow needs from a service."""

from collections.abc import AsyncGenerator, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from ...tg.media import Attachment, Kind


# What json.dumps() accepts: a conversation is stored as such.
type Json = dict[str, Any]


@dataclass(frozen=True, slots=True, kw_only=True)
class Prompt:
    """What a user says in one turn: a text, files, or both."""

    text: str
    attachments: Sequence[Attachment] = ()


@dataclass(frozen=True, slots=True)
class TextDelta:
    """A new piece of the answer."""

    text: str


@dataclass(frozen=True, slots=True)
class TextSnapshot:
    """The whole answer so far. It replaces what came before."""

    text: str


@dataclass(frozen=True, slots=True, kw_only=True)
class Answer:
    """The end of a successful generation."""

    text: str
    picture: bytes | None = None
    items: Sequence[Json]  # the same in the format of the service, for its next request


class Provider(Protocol):
    """Translates between the flow and one service."""

    format: str  # A conversation continues only in the format in which its items were written.
    attachments: frozenset[Kind]  # what the service takes

    def user_items(self, prompt: Prompt) -> Sequence[Json]:
        """Return a turn of a user as items of a request."""
        ...

    def generate(self, items: Sequence[Json]) -> AsyncGenerator[TextDelta | TextSnapshot | Answer]:
        """Continue a conversation. An ``Answer`` comes last. A failure raises an exception, whose text the user gets.

        Yield something for every event of the service, if only an empty text, because other tasks run in between.
        """
        ...
