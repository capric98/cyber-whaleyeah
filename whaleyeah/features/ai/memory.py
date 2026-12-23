"""The conversations behind the answers of a command."""

from collections.abc import Sequence

from .provider import Json


class Memory:
    """Keeps the conversations behind the newest answers, until the bot stops.

    A conversation is a list of turns that ``json.dumps`` accepts. It never changes: each answer gets its own list.
    """

    def __init__(self, size: int) -> None:
        self._size = size
        self._conversations: dict[tuple[int, int], Sequence[Json]] = {}

    async def load(self, chat_id: int, message_id: int) -> Sequence[Json] | None:
        """Return the conversation up to the answer in this message, or None if the message is no known answer."""
        return self._conversations.get((chat_id, message_id))

    async def save(self, chat_id: int, message_id: int, turns: Sequence[Json]) -> None:
        self._conversations[chat_id, message_id] = turns
        while len(self._conversations) > max(self._size, 0):
            del self._conversations[next(iter(self._conversations))]
