import asyncio
import logging

from collections.abc import Awaitable, Callable, Coroutine
from typing import Any

from telegram import Bot
from telegram.error import BadRequest, InvalidToken, RetryAfter

from whaleyeah.tg.delivery import (
    FLOOD_MAX_DELAY,
    UNREACHABLE_ERRORS,
    ReplyUndeliverable,
    chat_gate,
    chat_gates,
    pause_chat,
)
from whaleyeah.tg.rich_text import RICH_MESSAGE_MAX_LENGTH, send_rich_message_draft


logger = logging.getLogger(__name__)

# Live drafts and chat actions count against the per-chat limits of
# messages.setTyping: at most 20 calls in 5 seconds and 40 calls in 30 seconds.
# Telegram leaves the batching interval to the bot and asks it to throttle locally.
# https://core.telegram.org/api/bots/ai#live-response-streaming
# Each answer leaves at least 2.5 s between any two of its draft and typing calls.
# All such calls to one chat, from any number of answers, are also kept 0.8 s apart
# (at most 38 in any 30 s and 7 in any 5 s), and flood control pauses the whole
# chat. These gaps allow up to three concurrent answers to update every 2.5 s;
# more, or a final message in between, make them wait for their turn.
# These limits cover the calls made through this module, i.e. the AI answers;
# other senders are not counted.
RICH_DRAFT_INTERVAL = 2.5
CHAT_ACTION_INTERVAL = 4.5
_CHAT_CALL_GAP = 0.8

# Drafts only work in private chats; these errors will not go away on retry.
_DRAFT_UNSUPPORTED_ERRORS = ("Textdraft_peer_invalid", "Random_id_invalid")


async def _cancel_and_wait(task: asyncio.Future[Any]) -> None:
    task.cancel()
    await asyncio.wait([task])
    if not task.cancelled() and (error := task.exception()) is not None:
        logger.warning(f"cancelled work failed: {error}")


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
        # the answer gets, and the chunks are joined only when the background task
        # looks for a draft to send, not for each of them.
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
        gate = chat_gate(self._chat_id)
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
            if (gate := chat_gates.get(self._chat_id)) is not None:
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
        gate = chat_gate(self._chat_id)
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
        except UNREACHABLE_ERRORS as e:
            self.abort(f"{e}")
            chat_gate(self._chat_id).mark_unreachable(e)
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
        except UNREACHABLE_ERRORS as e:
            self.abort(f"{e}")
            chat_gate(self._chat_id).mark_unreachable(e)
        except (BadRequest, InvalidToken) as e:
            # e.g. chat or topic not found, or the bot token revoked (sendChatAction
            # always exists): the reply would fail too.
            self.abort(f"{e}")
        except Exception as e:
            # e.g. a network error: drafts and the reply may still get through.
            logger.warning(f"failed to send chat action: {e}")
