import asyncio
import logging
from time import monotonic

from telegram import Bot, Update
from telegram.error import TelegramError, TimedOut


logger = logging.getLogger(__name__)
ADMIN_CACHE_TTL = 300


class AdminWhitelist:
    """Allow administrators of any configured chat, using only fresh Telegram results."""

    def __init__(self, chat_ids: list[int]) -> None:
        self._chat_ids = tuple(dict.fromkeys(chat_ids))
        self._cache: dict[int, tuple[float, frozenset[int]]] = {}
        self._pending: dict[int, asyncio.Task[frozenset[int]]] = {}

    async def allows(self, update: Update) -> bool:
        sender = update.effective_user
        if sender is None:
            return False

        # A slow or unreachable chat must not delay an already verified administrator.
        now = monotonic()
        if any(now < expires and sender.id in ids for expires, ids in self._cache.values()):
            return True

        for chat_id in self._chat_ids:
            if sender.id in await self._admin_ids(update.get_bot(), chat_id):
                return True
        return False

    async def _admin_ids(self, bot: Bot, chat_id: int) -> frozenset[int]:
        cached = self._cache.get(chat_id)
        if cached is not None and monotonic() < cached[0]:
            return cached[1]

        # Concurrent commands share the lookup even if one caller is cancelled.
        task = self._pending.get(chat_id)
        if task is None:
            task = asyncio.create_task(self._refresh(bot, chat_id))
            if not task.done():
                self._pending[chat_id] = task
                task.add_done_callback(lambda _: self._pending.pop(chat_id, None))
        return await asyncio.shield(task)

    async def _refresh(self, bot: Bot, chat_id: int) -> frozenset[int]:
        for attempt in range(2):
            try:
                admins = await bot.get_chat_administrators(chat_id=chat_id)
            except TelegramError as exc:
                cause = type(exc.__cause__ or exc).__name__
                if attempt == 0 and isinstance(exc, TimedOut):
                    logger.info("admin lookup timed out for chat %s (%s), retrying once", chat_id, cause)
                    continue
                logger.warning("failed to get admin list for chat %s (%s): %s", chat_id, cause, exc)
                break

            ids = frozenset(member.user.id for member in admins)
            self._cache[chat_id] = (monotonic() + ADMIN_CACHE_TTL, ids)
            return ids

        # Skip this chat for this command only. Never cache a failed lookup.
        return frozenset()
