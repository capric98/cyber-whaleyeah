import asyncio
import logging
from collections.abc import Collection
from time import monotonic

from telegram import Bot, User
from telegram.error import TelegramError, TimedOut


logger = logging.getLogger(__name__)
ADMIN_CACHE_TTL = 300


class Administrators:
    """Knows who administers a chat, using only fresh answers from Telegram.

    Use it with ``async with``, so that no lookup is left behind.
    """

    def __init__(self, bot: Bot) -> None:
        self._bot = bot
        self._known: dict[int | str, tuple[float, frozenset[int]]] = {}
        self._lookups: dict[int | str, asyncio.Task[frozenset[int]]] = {}

    async def __aenter__(self) -> Administrators:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        if lookups := list(self._lookups.values()):
            for lookup in lookups:
                lookup.cancel()
            await asyncio.wait(lookups)

    async def include(self, user: User | None, chat_ids: Collection[int | str]) -> bool:
        """Whether the user is an administrator of at least one of the chats."""
        if user is None:
            return False

        # A slow or unreachable chat must not delay an already verified administrator.
        if any(user.id in (self._fresh(chat_id) or ()) for chat_id in chat_ids):
            return True

        for chat_id in chat_ids:
            if user.id in await self._of(chat_id):
                return True
        return False

    def _fresh(self, chat_id: int | str) -> frozenset[int] | None:
        expires, ids = self._known.get(chat_id, (0.0, None))
        return ids if monotonic() < expires else None

    async def _of(self, chat_id: int | str) -> frozenset[int]:
        if (ids := self._fresh(chat_id)) is not None:
            return ids

        # Concurrent commands share the lookup even if one caller is cancelled.
        if (lookup := self._lookups.get(chat_id)) is None:
            lookup = self._lookups[chat_id] = asyncio.create_task(self._look_up(chat_id))
            lookup.add_done_callback(lambda _: self._lookups.pop(chat_id))
        return await asyncio.shield(lookup)

    async def _look_up(self, chat_id: int | str) -> frozenset[int]:
        for attempt in range(2):
            try:
                admins = await self._bot.get_chat_administrators(chat_id=chat_id)
            except TelegramError as exc:
                cause = type(exc.__cause__ or exc).__name__
                if attempt == 0 and isinstance(exc, TimedOut):
                    logger.info("admin lookup timed out for chat %s (%s), retrying once", chat_id, cause)
                    continue
                logger.warning("failed to get admin list for chat %s (%s): %s", chat_id, cause, exc)
                break

            ids = frozenset(member.user.id for member in admins)
            self._known[chat_id] = (monotonic() + ADMIN_CACHE_TTL, ids)
            return ids

        # Skip this chat for this command only. Never cache a failed lookup.
        return frozenset()
