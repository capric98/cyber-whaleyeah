"""Sending messages within Telegram's flood limits.

Features use ``Delivery``, at the end. The rest serves it and the draft streams in ``drafts.py``.
"""

import asyncio
import contextlib
import logging
import warnings

from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from datetime import timedelta
from typing import Any, Protocol

from telegram import Bot, Message
from telegram.error import ChatMigrated, Forbidden, RetryAfter, TelegramError
from telegram.warnings import PTBDeprecationWarning


logger = logging.getLogger(__name__)

# Final replies, which are normal messages, are kept a second apart, as the Bot
# FAQ advises for a single chat, and 3.2 s apart in groups, which allow 20
# messages a minute (at most 19 in any 60 s).
# https://core.telegram.org/bots/faq#my-bot-is-hitting-limits-how-do-i-avoid-this
# These limits cover the messages sent through Delivery. Others are not counted.
_CHAT_MESSAGE_GAP = 1.0
_GROUP_MESSAGE_GAP = 3.2
# A message that would wait longer than this for flood control is given up.
FLOOD_MAX_DELAY = 60.0
# How often a message is tried while Telegram answers with flood control.
_FLOOD_ATTEMPTS = 3


def retry_after_seconds(error: RetryAfter) -> float:
    with warnings.catch_warnings():
        # PTB 22.2+ warns when retry_after is read as an int; accept both forms.
        warnings.simplefilter("ignore", PTBDeprecationWarning)
        value = error.retry_after
    return value.total_seconds() if isinstance(value, timedelta) else float(value)


def _flood_error(seconds: float) -> RetryAfter:
    with warnings.catch_warnings():
        # PTB 22.x warns from inside RetryAfter.__init__ itself.
        warnings.simplefilter("ignore", PTBDeprecationWarning)
        return RetryAfter(timedelta(seconds=seconds))


class ReplyUndeliverable(Exception):
    """Telegram has shown that the answer being generated cannot be delivered."""


# The bot was blocked or removed, or the group moved: nothing reaches the chat.
# (PTB raises InvalidToken for a 404 too, so on the rich message methods it may
# only mean that the Bot API server lacks them; plain messages still work.)
UNREACHABLE_ERRORS = (Forbidden, ChatMigrated)
# A reply failing with these is given up; sending anything else would not help.
GIVE_UP_ERRORS = (RetryAfter, ReplyUndeliverable, *UNREACHABLE_ERRORS)


class _Abortable(Protocol):
    """What a gate knows of an open draft stream."""

    def abort(self, reason: str) -> None: ...


class ChatGate:
    """Flood-control state shared by everything that is sent to one chat.

    ``turn`` is a first-come, first-served lock: draft, typing and final-reply
    calls to the chat take turns in arrival order, so concurrent answers slow
    down evenly instead of racing for the next free slot.
    """

    __slots__ = ("next_call", "next_message", "paused_until", "queued", "streams", "unreachable_at", "_turn", "_waiting")

    def __init__(self) -> None:
        self.next_call = 0.0
        self.next_message = 0.0
        self.paused_until = 0.0
        self.queued = 0
        # Open draft streams, whose answers a long pause makes undeliverable.
        self.streams: set[_Abortable] = set()
        # When Telegram last reported the chat unreachable; replies queued
        # before then are dropped, later ones (e.g. after an unblock) are sent.
        self.unreachable_at = float("-inf")
        self._turn = asyncio.Lock()
        # Queued calls that give up at a deadline, by deadline.
        self._waiting: dict[asyncio.Timeout, float] = {}

    @contextlib.asynccontextmanager
    async def turn(self, deadline: float | None = None) -> AsyncIterator[None]:
        """Wait for this chat's turn; past ``deadline``, give up with ``RetryAfter``.

        A queued call also gives up as soon as a pause starts that lasts past
        its deadline, since the call ahead of it may sleep through the pause.
        """
        # Count waiters too: a released lock reports unlocked before its next
        # waiter resumes, and the gate must not be forgotten in between.
        self.queued += 1
        try:
            self.check_pause(deadline)
            try:
                async with asyncio.timeout_at(deadline) as timeout:
                    if deadline is not None:
                        self._waiting[timeout] = deadline
                    try:
                        await self._turn.acquire()
                    finally:
                        self._waiting.pop(timeout, None)
            except TimeoutError:
                raise self.flood_error() from None
            try:
                yield
            finally:
                self._turn.release()
        finally:
            self.queued -= 1

    def flood_error(self) -> RetryAfter:
        return _flood_error(max(self.paused_until - asyncio.get_running_loop().time(), 0.0))

    def check_pause(self, deadline: float | None) -> None:
        if deadline is not None and self.paused_until > deadline:
            raise self.flood_error()

    def pause_until(self, until: float) -> None:
        self.paused_until = max(self.paused_until, until)
        now = asyncio.get_running_loop().time()
        for timeout, deadline in self._waiting.items():
            # An expired waiter is already giving up, before its cleanup runs.
            if self.paused_until > deadline and not timeout.expired():
                timeout.reschedule(now)
        if (paused := self.paused_until - now) > FLOOD_MAX_DELAY:
            self.abort_streams(f"flood control for {paused:g} more seconds")

    def abort_streams(self, reason: str) -> None:
        for stream in list(self.streams):
            stream.abort(reason)

    def mark_unreachable(self, error: Exception) -> None:
        self.unreachable_at = asyncio.get_running_loop().time()
        self.abort_streams(f"{error}")

    def idle(self, now: float) -> bool:
        return self.queued == 0 and not self.streams and max(self.next_call, self.next_message, self.paused_until) <= now


def _message_gap(chat_id: int | str) -> float:
    # Users have positive ids; groups and channels negative ids or @usernames.
    return _CHAT_MESSAGE_GAP if isinstance(chat_id, int) and chat_id > 0 else _GROUP_MESSAGE_GAP


class Delivery:
    """Sends messages within Telegram's flood limits.

    Messages to one chat go out one after the other, with a gap between them. If Telegram asks the bot to wait,
    everything for that chat waits. Other chats are not affected.
    """

    def __init__(self, bot: Bot) -> None:
        self.bot = bot
        self._gates: dict[int | str, ChatGate] = {}

    async def reply_text(self, message: Message, text: str, **options: Any) -> Message | None:
        """Reply with a text; ``options`` are those of ``Message.reply_text``. If the chat cannot get it, return None.

        The log says why.
        """
        try:
            return await self.send(message.chat_id, lambda: message.reply_text(text, **options))
        except GIVE_UP_ERRORS as e:
            logger.error(f"gave up replying: {e}")
            return None

    async def notify[C: int | str](self, chat_ids: Iterable[C], text: str, **options: Any) -> list[C]:
        """Send a text to several chats at the same time; ``options`` are those of ``Bot.send_message``.

        Return the chats that got it. The log says why others did not.
        """
        async def reaches(chat_id: C) -> bool:
            try:
                await self.send(chat_id, lambda: self.bot.send_message(chat_id, text, **options))
            except Exception as e:
                logger.warning(f"could not notify chat {chat_id}: {e}")
                return False
            return True

        chat_ids = list(chat_ids)
        reached = await asyncio.gather(*map(reaches, chat_ids))
        return [chat_id for chat_id, was_reached in zip(chat_ids, reached, strict=True) if was_reached]

    async def delete(self, message: Message) -> None:
        """Delete a message, such as a command that is done. In a group, the bot may lack the right to; then log that."""
        try:
            await message.delete()
        except TelegramError as e:
            logger.warning(f"could not delete a message in chat {message.chat_id}: {e}")

    async def send[T](
        self,
        chat_id: int | str,
        send: Callable[[], Awaitable[T]],
        *,
        fallback: Callable[[], Awaitable[T]] | None = None,
    ) -> T:
        """Send any other message: await ``send()``, which calls the Bot API, when it is the chat's turn.

        The message waits for those queued before it, for any flood pause
        (including extensions made meanwhile), and for the gap after the previous
        message, which is longer in groups. After a flood error it is sent again,
        no sooner than Telegram asked for, and keeps its turn meanwhile. If
        ``send`` fails otherwise, ``fallback`` takes the same turn, so messages
        stay in order. If the chat is unreachable, ``fallback`` could not arrive
        either and is not tried. Nothing is sent more than ``FLOOD_MAX_DELAY``
        after the call; past that, it gives up with ``RetryAfter``.
        """
        loop = asyncio.get_running_loop()
        queued_at = loop.time()
        deadline = queued_at + FLOOD_MAX_DELAY
        gate = self.gate(chat_id)
        floods = 0
        async with gate.turn(deadline):
            while True:
                if gate.unreachable_at >= queued_at:
                    raise ReplyUndeliverable(f"chat {chat_id} became unreachable")
                while (resume_at := max(gate.paused_until, gate.next_message)) > loop.time():
                    if resume_at > deadline:
                        raise gate.flood_error()
                    await asyncio.sleep(resume_at - loop.time())
                if loop.time() > deadline:
                    # e.g. a fallback after a slow failed send
                    raise gate.flood_error()
                gate.next_message = loop.time() + _message_gap(chat_id)
                try:
                    return await send()
                except UNREACHABLE_ERRORS as e:
                    gate.mark_unreachable(e)
                    raise
                except RetryAfter as e:
                    self.pause(chat_id, e)
                    floods += 1
                    if floods >= _FLOOD_ATTEMPTS or gate.paused_until > deadline:
                        raise
                    logger.warning(
                        f"retrying the message after flood control (attempt {floods + 1} of {_FLOOD_ATTEMPTS})"
                    )
                except Exception as e:
                    if fallback is None:
                        raise
                    logger.warning(f"failed to send the message, sending the fallback: {e}")
                    send, fallback = fallback, None

    def can_answer(self, chat_id: int | str) -> bool:
        """Ask before costly work, such as generating an answer, whether a message would arrive. If not, log that."""
        try:
            self.check_pause(chat_id)
        except RetryAfter as e:
            logger.error(f"skipped answering chat {chat_id} under flood control: {e}")
            return False
        return True

    def check_pause(self, chat_id: int | str) -> None:
        """Raise ``RetryAfter`` if the chat is paused for longer than a message would wait."""
        if (gate := self._gates.get(chat_id)) is not None:
            gate.check_pause(asyncio.get_running_loop().time() + FLOOD_MAX_DELAY)

    def pause(self, chat_id: int | str, error: RetryAfter) -> None:
        """Pause every call to a chat for Telegram's retry time. ``send`` does this itself."""
        delay = retry_after_seconds(error)
        self.gate(chat_id).pause_until(asyncio.get_running_loop().time() + delay)
        logger.warning(f"flood control exceeded, pausing calls to chat {chat_id} for {delay:g} seconds")

    def gate(self, chat_id: int | str) -> ChatGate:
        """Return the state of a chat, for the draft streams, which take turns with the messages."""
        if (gate := self._gates.get(chat_id)) is None:
            # Sweeping on every new chat keeps the map to the chats still constrained.
            self._forget_idle_gates(asyncio.get_running_loop().time())
            gate = self._gates[chat_id] = ChatGate()
        return gate

    def _forget_idle_gates(self, now: float) -> None:
        # An idle gate constrains nothing, so dropping it is safe.
        for chat_id, gate in list(self._gates.items()):
            if gate.idle(now):
                del self._gates[chat_id]
