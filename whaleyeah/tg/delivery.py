import asyncio
import contextlib
import logging
import warnings

from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import timedelta
from typing import Protocol

from telegram import Message
from telegram.error import ChatMigrated, Forbidden, RetryAfter
from telegram.warnings import PTBDeprecationWarning


logger = logging.getLogger(__name__)

# Final replies, which are normal messages, are kept a second apart, as the Bot
# FAQ advises for a single chat, and 3.2 s apart in groups, which allow 20
# messages a minute (at most 19 in any 60 s).
# https://core.telegram.org/bots/faq#my-bot-is-hitting-limits-how-do-i-avoid-this
# These limits cover the calls made through this module, i.e. the AI answers;
# other senders, such as /help and scheduled notifications, are not counted.
_CHAT_MESSAGE_GAP = 1.0
_GROUP_MESSAGE_GAP = 3.2
# A reply that would wait longer than this for flood control is given up.
FLOOD_MAX_DELAY = 60.0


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


class _ChatGate:
    """Flood-control state shared by every answer in one chat.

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


chat_gates: dict[int | str, _ChatGate] = {}


def chat_gate(chat_id: int | str) -> _ChatGate:
    if (gate := chat_gates.get(chat_id)) is None:
        # Sweeping on every new chat keeps the map to the chats still constrained.
        _forget_idle_chat_gates(asyncio.get_running_loop().time())
        gate = chat_gates[chat_id] = _ChatGate()
    return gate


def _forget_idle_chat_gates(now: float) -> None:
    # An idle gate constrains nothing, so dropping it is safe.
    for chat_id, gate in list(chat_gates.items()):
        if gate.idle(now):
            del chat_gates[chat_id]


def _message_gap(chat_id: int | str) -> float:
    # Users have positive ids; groups and channels negative ids or @usernames.
    return _CHAT_MESSAGE_GAP if isinstance(chat_id, int) and chat_id > 0 else _GROUP_MESSAGE_GAP


def pause_chat(chat_id: int | str, error: RetryAfter) -> None:
    """Pause every call to a chat for Telegram's retry time."""
    delay = retry_after_seconds(error)
    chat_gate(chat_id).pause_until(asyncio.get_running_loop().time() + delay)
    logger.warning(f"flood control exceeded, pausing calls to chat {chat_id} for {delay:g} seconds")


def check_flood_control(chat_id: int | str, max_delay: float = FLOOD_MAX_DELAY) -> None:
    """Raise ``RetryAfter`` if the chat is paused for longer than a reply would wait.

    Check before costly work, such as generating an answer, whose reply would
    only be given up.
    """
    if (gate := chat_gates.get(chat_id)) is not None:
        gate.check_pause(asyncio.get_running_loop().time() + max_delay)


def reply_blocked_by_flood_control(chat_id: int | str) -> bool:
    """Whether a reply to the chat would be given up, logging why if so."""
    try:
        check_flood_control(chat_id)
    except RetryAfter as e:
        logger.error(f"skipped answering chat {chat_id} under flood control: {e}")
        return True
    return False


async def retry_on_flood[T](
    send: Callable[[], Awaitable[T]],
    *,
    chat_id: int | str,
    fallback: Callable[[], Awaitable[T]] | None = None,
    attempts: int = 3,
    max_delay: float = FLOOD_MAX_DELAY,
) -> T:
    """Send a normal message to a chat in its turn, retrying after flood control.

    The send waits for the calls queued before it, for any flood pause
    (including extensions made meanwhile), and for the gap after the previous
    message, which is longer in groups. Each retry waits at least the time
    Telegram asked for. The send keeps its turn across up to ``attempts`` flood
    errors and, if ``send`` fails otherwise, for ``fallback``, so messages stay
    in order. If the chat is unreachable, ``fallback`` could not arrive either
    and is not tried. No attempt starts more than ``max_delay`` after the call;
    past that, it gives up with ``RetryAfter``.
    """
    loop = asyncio.get_running_loop()
    queued_at = loop.time()
    deadline = queued_at + max_delay
    gate = chat_gate(chat_id)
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
                pause_chat(chat_id, e)
                floods += 1
                if floods >= attempts or gate.paused_until > deadline:
                    raise
                logger.warning(f"retrying the message after flood control (attempt {floods + 1} of {attempts})")
            except Exception as e:
                if fallback is None:
                    raise
                logger.warning(f"failed to send the message, sending the fallback: {e}")
                send, fallback = fallback, None


async def reply_text_in_turn(message: Message, text: str) -> Message | None:
    """Reply with plain text in the chat's turn; give up, logging, if it cannot arrive."""
    try:
        return await retry_on_flood(lambda: message.reply_text(text), chat_id=message.chat_id)
    except GIVE_UP_ERRORS as e:
        logger.error(f"gave up replying: {e}")
        return None
