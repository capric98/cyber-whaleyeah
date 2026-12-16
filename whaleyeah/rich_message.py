from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import warnings

from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from datetime import timedelta
from typing import Any

from telegram import Bot, Message, ReplyParameters
from telegram.error import BadRequest, ChatMigrated, Forbidden, InvalidToken, RetryAfter
from telegram.warnings import PTBDeprecationWarning


logger = logging.getLogger(__name__)

InputRichMessage = dict[str, Any]
RICH_MESSAGE_MAX_LENGTH = 32768

# Live drafts and chat actions count against the per-chat limits of
# messages.setTyping: at most 20 calls in 5 seconds and 40 calls in 30 seconds.
# Telegram leaves the batching interval to the bot and asks it to throttle locally.
# https://core.telegram.org/api/bots/ai#live-response-streaming
# Each answer leaves at least 2.5 s between any two of its draft and typing calls.
# All calls to one chat, from any number of answers, are also kept 0.8 s apart
# (at most 38 in any 30 s and 7 in any 5 s), and flood control pauses the whole
# chat. Up to three concurrent answers therefore still update every 2.5 s; more
# take turns in arrival order. Final replies, which are normal messages, are kept
# a second apart, as the Bot FAQ advises for a single chat, and 3.2 s apart in
# groups, which allow 20 messages a minute (at most 19 in any 60 s).
# https://core.telegram.org/bots/faq#my-bot-is-hitting-limits-how-do-i-avoid-this
# These limits cover the calls made through this module, i.e. the AI answers;
# other senders, such as /help and scheduled notifications, are not counted.
RICH_DRAFT_INTERVAL = 2.5
CHAT_ACTION_INTERVAL = 4.5
_CHAT_CALL_GAP = 0.8
_CHAT_MESSAGE_GAP = 1.0
_GROUP_MESSAGE_GAP = 3.2
# A reply that would wait longer than this for flood control is given up.
FLOOD_MAX_DELAY = 60.0

# Drafts only work in private chats; these errors will not go away on retry.
_DRAFT_UNSUPPORTED_ERRORS = ("Textdraft_peer_invalid", "Random_id_invalid")


_FENCED_CODE_RE = re.compile(r"(^|\n)(`{3,}|~{3,})")
_INLINE_CODE_RE = re.compile(r"(?<!`)`(?!`)")


def _rich_text_to_plain(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(_rich_text_to_plain(item) for item in value)
    if isinstance(value, dict):
        parts = []
        for key in ("text", "alternative_text", "expression", "label"):
            if key in value:
                parts.append(_rich_text_to_plain(value[key]))
        return "".join(parts)
    return ""


def _rich_block_to_plain(block: Any) -> str:
    if isinstance(block, str):
        return block
    if isinstance(block, list):
        return "\n".join(filter(None, (_rich_block_to_plain(item) for item in block)))
    if not isinstance(block, dict):
        return ""

    parts = []
    if "text" in block:
        parts.append(_rich_text_to_plain(block["text"]))
    if "expression" in block:
        parts.append(str(block["expression"]))
    if "blocks" in block:
        parts.append(_rich_block_to_plain(block["blocks"]))
    if "items" in block:
        parts.extend(_rich_block_to_plain(item.get("blocks", [])) for item in block["items"] if isinstance(item, dict))
    if "cells" in block:
        for row in block["cells"]:
            parts.append("\t".join(_rich_text_to_plain(cell.get("text", "")) for cell in row if isinstance(cell, dict)))
    if "caption" in block:
        parts.append(_rich_text_to_plain(block["caption"]))

    return "\n".join(part for part in parts if part)


def extract_message_text(message: Message) -> str:
    text = (message.text or message.caption or "").strip()
    if text:
        return text

    rich_message = getattr(message, "rich_message", None)
    if rich_message is None:
        rich_message = getattr(message, "api_kwargs", {}).get("rich_message")
    if hasattr(rich_message, "to_dict"):
        rich_message = rich_message.to_dict()
    if isinstance(rich_message, dict):
        return _rich_block_to_plain(rich_message.get("blocks", [])).strip()

    return ""


def _is_odd(value: int) -> bool:
    return value % 2 == 1


def complete_markdown_draft(markdown: str) -> str:
    """Best-effort closure for partial LLM Markdown streamed as a draft."""
    if not markdown:
        return markdown

    completed = markdown

    fences = _FENCED_CODE_RE.findall(completed)
    if _is_odd(len(fences)):
        completed += f"\n{fences[-1][1]}"

    if _is_odd(len(_INLINE_CODE_RE.findall(completed))):
        completed += "`"

    for marker in ("**", "__", "~~"):
        if _is_odd(completed.count(marker)):
            completed += marker

    if completed.count("[") > completed.count("]"):
        completed += "]"

    last_link_start = completed.rfind("](")
    if last_link_start != -1 and completed.find(")", last_link_start) == -1:
        completed += ")"

    return completed


def markdown_to_rich_message(
    markdown: str,
    *,
    draft: bool = False,
    is_rtl: bool | None = None,
    skip_entity_detection: bool | None = None,
) -> InputRichMessage:
    rich_message: InputRichMessage = {
        "markdown": complete_markdown_draft(markdown) if draft else markdown,
    }
    if is_rtl is not None:
        rich_message["is_rtl"] = is_rtl
    if skip_entity_detection is not None:
        rich_message["skip_entity_detection"] = skip_entity_detection
    return rich_message


async def send_rich_message_draft(
    bot: Bot,
    *,
    chat_id: int,
    draft_id: int,
    markdown: str,
    message_thread_id: int | None = None,
    is_rtl: bool | None = None,
    skip_entity_detection: bool | None = None,
    **api_kwargs: Any,
) -> bool:
    data = {
        "chat_id": chat_id,
        "draft_id": draft_id,
        "message_thread_id": message_thread_id,
        "rich_message": markdown_to_rich_message(
            markdown,
            draft=True,
            is_rtl=is_rtl,
            skip_entity_detection=skip_entity_detection,
        ),
        **api_kwargs,
    }
    return bool(await bot._post("sendRichMessageDraft", data=data))  # type: ignore[attr-defined]


async def send_rich_message(
    bot: Bot,
    *,
    chat_id: int | str,
    markdown: str,
    message_thread_id: int | None = None,
    reply_parameters: ReplyParameters | dict[str, Any] | None = None,
    is_rtl: bool | None = None,
    skip_entity_detection: bool | None = None,
    **api_kwargs: Any,
) -> Message:
    data = {
        "chat_id": chat_id,
        "message_thread_id": message_thread_id,
        "reply_parameters": reply_parameters,
        "rich_message": markdown_to_rich_message(
            markdown,
            is_rtl=is_rtl,
            skip_entity_detection=skip_entity_detection,
        ),
        **api_kwargs,
    }
    result = await bot._post("sendRichMessage", data=data)  # type: ignore[attr-defined]
    return Message.de_json(result, bot)


async def reply_rich_message(
    message: Message,
    *,
    markdown: str,
    is_rtl: bool | None = None,
    skip_entity_detection: bool | None = None,
    **api_kwargs: Any,
) -> Message:
    direct_messages_topic = getattr(message, "direct_messages_topic", None)
    if direct_messages_topic is not None:
        api_kwargs.setdefault("direct_messages_topic_id", direct_messages_topic.topic_id)

    business_connection_id = getattr(message, "business_connection_id", None)
    if business_connection_id is not None:
        api_kwargs.setdefault("business_connection_id", business_connection_id)

    return await send_rich_message(
        message.get_bot(),
        chat_id=message.chat_id,
        markdown=markdown,
        message_thread_id=getattr(message, "message_thread_id", None),
        reply_parameters=ReplyParameters(message_id=message.id),
        is_rtl=is_rtl,
        skip_entity_detection=skip_entity_detection,
        **api_kwargs,
    )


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
_UNREACHABLE_ERRORS = (Forbidden, ChatMigrated)
# A reply failing with these is given up; sending anything else would not help.
GIVE_UP_ERRORS = (RetryAfter, ReplyUndeliverable, *_UNREACHABLE_ERRORS)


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
        self.streams: set[RichDraftStream] = set()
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


_chat_gates: dict[int | str, _ChatGate] = {}


def _chat_gate(chat_id: int | str) -> _ChatGate:
    if (gate := _chat_gates.get(chat_id)) is None:
        # Sweeping on every new chat keeps the map to the chats still constrained.
        _forget_idle_chat_gates(asyncio.get_running_loop().time())
        gate = _chat_gates[chat_id] = _ChatGate()
    return gate


def _forget_idle_chat_gates(now: float) -> None:
    # An idle gate constrains nothing, so dropping it is safe.
    for chat_id, gate in list(_chat_gates.items()):
        if gate.idle(now):
            del _chat_gates[chat_id]


async def _cancel_and_wait(task: asyncio.Future[Any]) -> None:
    task.cancel()
    await asyncio.wait([task])
    if not task.cancelled() and (error := task.exception()) is not None:
        logger.warning(f"cancelled work failed: {error}")


def _message_gap(chat_id: int | str) -> float:
    # Users have positive ids; groups and channels negative ids or @usernames.
    return _CHAT_MESSAGE_GAP if isinstance(chat_id, int) and chat_id > 0 else _GROUP_MESSAGE_GAP


def pause_chat(chat_id: int | str, error: RetryAfter) -> None:
    """Pause every call to a chat for Telegram's retry time."""
    delay = retry_after_seconds(error)
    _chat_gate(chat_id).pause_until(asyncio.get_running_loop().time() + delay)
    logger.warning(f"flood control exceeded, pausing calls to chat {chat_id} for {delay:g} seconds")


def check_flood_control(chat_id: int | str, max_delay: float = FLOOD_MAX_DELAY) -> None:
    """Raise ``RetryAfter`` if the chat is paused for longer than a reply would wait.

    Check before costly work, such as generating an answer, whose reply would
    only be given up.
    """
    if (gate := _chat_gates.get(chat_id)) is not None:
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
    (including extensions made meanwhile), and for a second after the previous
    message. Each retry waits at least the time Telegram asked for. The send
    keeps its turn across up to ``attempts`` flood errors and, if ``send`` fails
    otherwise, for ``fallback``, so messages stay in order. No attempt starts
    more than ``max_delay`` after the call; past that, it gives up with
    ``RetryAfter``.
    """
    loop = asyncio.get_running_loop()
    queued_at = loop.time()
    deadline = queued_at + max_delay
    gate = _chat_gate(chat_id)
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
            except _UNREACHABLE_ERRORS as e:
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


class RichDraftStream:
    """Stream text to a private chat as rich message drafts within Telegram's flood limits.

    ``update()`` only stores the newest text. A background task sends it at most
    once per ``interval``, so text generated in between is coalesced into one API
    call, and sends a typing action whenever no draft has been sent for
    ``typing_interval``. Draft and typing calls keep at least ``interval`` apart,
    calls from all streams to one chat take turns in arrival order with a shorter
    gap, and flood control pauses every stream in the chat until Telegram's retry
    time has passed.
    """

    def __init__(
        self,
        bot: Bot,
        *,
        chat_id: int,
        draft_id: int,
        message_thread_id: int | None = None,
        send_typing: Callable[[], Awaitable[Any]] | None = None,
        interval: float | None = None,
        typing_interval: float | None = None,
    ) -> None:
        self._bot = bot
        self._chat_id = chat_id
        self._draft_id = draft_id
        self._message_thread_id = message_thread_id
        self._send_typing = send_typing
        self._interval = RICH_DRAFT_INTERVAL if interval is None else interval
        self._typing_interval = CHAT_ACTION_INTERVAL if typing_interval is None else typing_interval

        # Text generated so far, in chunks: appending stays cheap however long
        # the answer gets, and the chunks are joined only when a draft is due.
        self._chunks: list[str] = []
        self._version = 0
        self._materialized = (0, "")
        self._preview_full = False
        self._idle = False
        self._shown = ""
        self._rejected = ""
        self._draft_failed = False
        # Telegram supports drafts in private chats only, whose ids are positive.
        self._drafts_supported = chat_id > 0
        self._last_call = float("-inf")
        self._next_typing = 0.0
        self._typed_last = False
        self._in_call = False
        self._closing = False
        self._wakeup = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._aborted = asyncio.Event()
        self._abort_reason = ""

    async def __aenter__(self) -> RichDraftStream:
        gate = _chat_gate(self._chat_id)
        gate.streams.add(self)
        now = asyncio.get_running_loop().time()
        try:
            if (paused := gate.paused_until - now) > FLOOD_MAX_DELAY:
                self.abort(f"flood control for {paused:g} more seconds")
            elif self._send_typing is not None:
                # Send the first typing action before any work starts, so that a
                # blocked bot or a missing chat stops the answer before it is paid
                # for, waiting no longer than its reply would.
                try:
                    await self._take_turn(deadline=now + FLOOD_MAX_DELAY)
                except RetryAfter as e:
                    self.abort(f"no turn in the chat within {FLOOD_MAX_DELAY:g} seconds ({e})")
        except BaseException:
            gate.streams.discard(self)
            raise
        self._task = asyncio.create_task(self._run(), name=f"rich-draft-{self._chat_id}-{self._draft_id}")
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    def update(self, markdown: str) -> None:
        """Replace the buffered draft with the full text generated so far."""
        self._chunks = [markdown]
        self._preview_full = False
        self._changed()

    def append(self, text: str) -> None:
        """Add newly generated text to the buffered draft."""
        if self._preview_full:
            # The draft shows only a prefix, and that prefix is complete.
            return
        self._chunks.append(text)
        self._changed()

    def _changed(self) -> None:
        self._version += 1
        # Only a stream idle for want of new text needs waking; one already
        # waiting for its turn sends the latest text when the turn comes.
        if self._idle and self._drafts_supported:
            self._wakeup.set()

    @property
    def _pending(self) -> str:
        version, markdown = self._materialized
        if version != self._version:
            joined = "".join(self._chunks)
            self._chunks = [joined]
            markdown = joined.strip()[:RICH_MESSAGE_MAX_LENGTH]
            self._materialized = (self._version, markdown)
            if len(markdown) >= RICH_MESSAGE_MAX_LENGTH:
                # Appending cannot change this prefix any more.
                self._preview_full = True
                self._chunks = [markdown]
        return markdown

    async def aclose(self) -> None:
        """Stop sending without flushing, since the final message follows.

        Clients remove live drafts when a normal message arrives in the chat, or
        when the draft expires, so no empty draft is sent to clear it. A call
        already in flight is allowed to finish so that it cannot land after the
        final message.
        """
        task, self._task = self._task, None
        try:
            if task is None:
                return
            self._closing = True
            self._wakeup.set()
            if not self._in_call:
                # Waiting for a turn or a deadline sends nothing; stop it right away.
                task.cancel()
            try:
                await asyncio.wait([task])
            except BaseException:
                task.cancel()
                raise
        finally:
            # Only now: the call in flight may still find the chat unreachable.
            if (gate := _chat_gates.get(self._chat_id)) is not None:
                gate.streams.discard(self)

    def pause(self, error: RetryAfter) -> None:
        """Pause every call to this chat for Telegram's retry time."""
        pause_chat(self._chat_id, error)

    def abort(self, reason: str) -> None:
        """Stop the stream, and the work in ``guard()``: its answer cannot be delivered."""
        if not self._aborted.is_set():
            logger.error(f"answer to chat {self._chat_id} cannot be delivered: {reason}")
            self._abort_reason = reason
            self._aborted.set()
        self._closing = True
        self._wakeup.set()

    async def guard[T](self, work: Coroutine[Any, Any, T]) -> T:
        """Run ``work``, such as generating the answer, until it cannot be delivered.

        Raises ``ReplyUndeliverable``, after cancelling ``work``, once Telegram
        shows that the answer cannot reach the chat: the bot was blocked or
        removed, or the chat is paused longer than a reply would wait.
        """
        if self._aborted.is_set():
            work.close()
            raise ReplyUndeliverable(self._abort_reason)
        task = asyncio.ensure_future(work)
        aborted = asyncio.ensure_future(self._aborted.wait())
        try:
            await asyncio.wait([task, aborted], return_when=asyncio.FIRST_COMPLETED)
        except BaseException:
            # Let the work clean up, e.g. close its HTTP stream, before unwinding.
            await _cancel_and_wait(task)
            raise
        finally:
            aborted.cancel()
        if self._aborted.is_set():
            await _cancel_and_wait(task)
            raise ReplyUndeliverable(self._abort_reason)
        return task.result()

    @property
    def undeliverable(self) -> bool:
        """Whether Telegram has shown that the answer cannot be delivered.

        Check it after closing the stream, before delivering the answer: a call
        still in flight when the work finished may have found out only then.
        """
        return self._aborted.is_set()

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        try:
            while not self._closing:
                now = loop.time()
                action = self._due_action(now)
                own_turn_at = self._last_call + self._interval
                if action is None or own_turn_at > now:
                    if action is not None:
                        await self._sleep_until(own_turn_at)
                    else:
                        self._idle = True
                        try:
                            await self._sleep_until(self._next_typing if self._send_typing is not None else None)
                        finally:
                            self._idle = False
                    continue

                await self._take_turn()
        except Exception:
            # Drafts are a preview; never let them break the answer itself.
            logger.exception("rich draft stream stopped")

    async def _take_turn(self, deadline: float | None = None) -> None:
        """Queue for the chat, wait for its gap and any flood pause, then make the due call.

        Past ``deadline``, including queueing, gives up with ``RetryAfter``.
        """
        loop = asyncio.get_running_loop()
        gate = _chat_gate(self._chat_id)
        async with gate.turn(deadline):
            while not self._closing and (slot := max(gate.next_call, gate.paused_until)) > loop.time():
                if deadline is not None and slot > deadline:
                    raise gate.flood_error()
                await self._sleep_until(slot)
            if self._closing:
                return
            if deadline is not None and loop.time() > deadline:
                # e.g. the event loop resumed late
                raise gate.flood_error()
            now = loop.time()
            if (action := self._due_action(now)) is None:
                return
            self._last_call = now
            gate.next_call = now + _CHAT_CALL_GAP
            self._in_call = True
            try:
                await action(now)
            finally:
                self._in_call = False

    async def _sleep_until(self, deadline: float | None) -> None:
        """Sleep until ``deadline``, or until ``update()`` or ``aclose()`` wakes the stream."""
        self._wakeup.clear()
        if self._closing:
            return
        timeout = None if deadline is None else max(0.0, deadline - asyncio.get_running_loop().time())
        try:
            await asyncio.wait_for(self._wakeup.wait(), timeout)
        except TimeoutError:
            pass

    def _due_action(self, now: float) -> Callable[[float], Awaitable[None]] | None:
        typing_due = self._send_typing is not None and now >= self._next_typing
        draft_due = self._drafts_supported and self._pending not in ("", self._shown, self._rejected)
        # Failing drafts show nothing, so keep the typing action alive between
        # them, alternating so that a new draft can still recover under load.
        if typing_due and (not draft_due or (self._draft_failed and not self._typed_last)):
            return self._push_typing
        if draft_due:
            return self._push_draft
        return None

    async def _send_draft(self, markdown: str) -> None:
        await send_rich_message_draft(
            self._bot,
            chat_id=self._chat_id,
            draft_id=self._draft_id,
            markdown=markdown,
            message_thread_id=self._message_thread_id,
        )

    async def _push_draft(self, now: float) -> None:
        self._typed_last = False
        markdown = self._pending
        try:
            await self._send_draft(markdown)
        except RetryAfter as e:
            self.pause(e)
        except _UNREACHABLE_ERRORS as e:
            self.abort(f"{e}")
            _chat_gate(self._chat_id).mark_unreachable(e)
        except InvalidToken as e:
            # The Bot API server does not offer drafts.
            self._draft_failed = True
            self._drafts_supported = False
            logger.warning(f"rich drafts unavailable: {e}")
        except Exception as e:
            self._draft_failed = True
            if any(error in str(e) for error in _DRAFT_UNSUPPORTED_ERRORS):
                self._drafts_supported = False
            else:
                # e.g. Markdown Telegram cannot parse yet: wait for more text.
                self._rejected = markdown
                logger.warning(f"failed to send rich draft: {e}")
        else:
            self._draft_failed = False
            self._shown = markdown
            # A changing draft already shows that the bot is working.
            self._next_typing = now + self._typing_interval

    async def _push_typing(self, now: float) -> None:
        assert self._send_typing is not None
        self._typed_last = True
        self._next_typing = now + self._typing_interval
        try:
            await self._send_typing()
        except RetryAfter as e:
            self.pause(e)
        except _UNREACHABLE_ERRORS as e:
            self.abort(f"{e}")
            _chat_gate(self._chat_id).mark_unreachable(e)
        except (BadRequest, InvalidToken) as e:
            # e.g. chat or topic not found, or the bot token revoked (sendChatAction
            # always exists): the reply would fail too.
            self.abort(f"{e}")
        except Exception as e:
            # e.g. a network error: drafts and the reply may still get through.
            logger.warning(f"failed to send chat action: {e}")
