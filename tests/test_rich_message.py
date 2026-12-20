"""Rich message drafts stay within Telegram's per-chat flood limits."""

import asyncio
from datetime import timedelta
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch
import warnings

from telegram.error import BadRequest, ChatMigrated, Forbidden, InvalidToken, NetworkError, RetryAfter, TimedOut
from telegram.warnings import PTBDeprecationWarning

from whaleyeah import rich_message
from whaleyeah.plugins.openai_compatible.openaibot_compatible import OpenAICompatibleBot
from whaleyeah.rich_message import (
    ReplyUndeliverable,
    RichDraftStream,
    check_flood_control,
    pause_chat,
    retry_after_seconds,
    retry_on_flood,
)


def flood(seconds):
    with warnings.catch_warnings():
        # PTB 22.x warns from inside RetryAfter.__init__ itself.
        warnings.simplefilter("ignore", PTBDeprecationWarning)
        return RetryAfter(seconds if isinstance(seconds, int) else timedelta(seconds=seconds))


class DraftIntervalTests(unittest.TestCase):
    def test_chat_gap_stays_below_telegram_limits_and_fits_three_answers(self):
        gap = rich_message._CHAT_CALL_GAP
        # Calls are at least `gap` apart; count both ends of a closed window.
        self.assertLess(int(30 / gap) + 1, 40)
        self.assertLess(int(5 / gap) + 1, 20)
        self.assertLessEqual(3 * gap, rich_message.RICH_DRAFT_INTERVAL)

    def test_group_message_gap_stays_below_twenty_a_minute(self):
        self.assertLess(int(60 / rich_message._GROUP_MESSAGE_GAP) + 1, 20 + 1)
        self.assertEqual(rich_message._message_gap(42), rich_message._CHAT_MESSAGE_GAP)
        for group in (-42, -1001234567890, "@channel"):
            self.assertEqual(rich_message._message_gap(group), rich_message._GROUP_MESSAGE_GAP)


class DraftStreamTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls = []
        self.send = AsyncMock(return_value=True)
        self.typing = AsyncMock()

        async def record_draft(*args, **kwargs):
            self.calls.append(("draft", kwargs["markdown"], asyncio.get_running_loop().time()))
            return await self.send(*args, **kwargs)

        async def record_typing():
            self.calls.append(("typing", None, asyncio.get_running_loop().time()))
            return await self.typing()

        self.record_typing = record_typing
        self.bot = SimpleNamespace()
        for patcher in [
            patch("whaleyeah.rich_message.send_rich_message_draft", record_draft),
            patch("whaleyeah.rich_message._CHAT_CALL_GAP", 0.0),
            patch("whaleyeah.rich_message._CHAT_MESSAGE_GAP", 0.0),
            patch.dict(rich_message._chat_gates, clear=True),
        ]:
            patcher.start()
            self.addCleanup(patcher.stop)

    def sent(self):
        return [text for kind, text, _ in self.calls if kind == "draft"]

    def assert_calls_apart(self, interval):
        times = [at for _, _, at in self.calls]
        for earlier, later in zip(times, times[1:]):
            self.assertGreaterEqual(later - earlier, interval * 0.95)

    async def test_text_is_coalesced_until_the_interval_and_then_flushed(self):
        async with RichDraftStream(self.bot, chat_id=1, draft_id=2, interval=0.2) as stream:
            stream.update("a")
            await asyncio.sleep(0.05)
            stream.update("ab")
            stream.update("abc ")
            await asyncio.sleep(0.05)
            self.assertEqual(self.sent(), ["a"])
            await asyncio.sleep(0.25)
            self.assertEqual(self.sent(), ["a", "abc"])
            await asyncio.sleep(0.25)
            self.assertEqual(self.sent(), ["a", "abc"])
        self.assertEqual(self.send.await_args.kwargs["chat_id"], 1)
        self.assertEqual(self.send.await_args.kwargs["draft_id"], 2)

    async def test_appended_chunks_are_joined_only_when_a_draft_is_sent(self):
        due_checks = 0
        due_action = RichDraftStream._due_action

        def count_due(stream, now):
            nonlocal due_checks
            due_checks += 1
            return due_action(stream, now)

        with patch.object(RichDraftStream, "_due_action", count_due):
            async with RichDraftStream(self.bot, chat_id=1, draft_id=2, interval=0.05) as stream:
                stream.append("Hello")
                await asyncio.sleep(0.01)
                for _ in range(1000):
                    stream.append(" x")
                    await asyncio.sleep(0)
                await asyncio.sleep(0.1)
        sent = self.sent()
        self.assertEqual(sent[0], "Hello")
        self.assertEqual(sent[-1], "Hello" + " x" * 1000)
        # However fast the loop runs, chunks are batched: a wake-up for new text
        # only when idle, not one per chunk.
        self.assertLess(due_checks, 4 * len(sent) + 4)
        self.assertLess(len(sent), 100)

    async def test_full_preview_ignores_further_chunks(self):
        with patch("whaleyeah.rich_message.RICH_MESSAGE_MAX_LENGTH", 10):
            async with RichDraftStream(self.bot, chat_id=1, draft_id=2, interval=0.01) as stream:
                stream.append("x" * 12)
                await asyncio.sleep(0.03)
                for _ in range(100):
                    stream.append(" more")
                    await asyncio.sleep(0)
                await asyncio.sleep(0.03)
                self.assertEqual(stream._chunks, ["x" * 10])
                stream.update("new answer")
                await asyncio.sleep(0.03)
        self.assertEqual(self.sent(), ["x" * 10, "new answer"])

    async def test_typing_and_drafts_share_the_interval(self):
        async with RichDraftStream(
            self.bot, chat_id=1, draft_id=2, interval=0.1,
            send_typing=self.record_typing, typing_interval=0.05,
        ) as stream:
            await asyncio.sleep(0.02)
            stream.update("a")
            await asyncio.sleep(0.25)
            stream.update("ab")
            await asyncio.sleep(0.2)
        self.assertEqual([kind for kind, _, _ in self.calls[:2]], ["typing", "draft"])
        self.assertIn("ab", self.sent())
        self.assert_calls_apart(0.1)

    async def test_typing_is_skipped_while_drafts_are_changing(self):
        async with RichDraftStream(
            self.bot, chat_id=1, draft_id=2, interval=0.02,
            send_typing=self.record_typing, typing_interval=0.1,
        ) as stream:
            for index in range(8):
                stream.update("x" * (index + 1))
                await asyncio.sleep(0.025)
        # Only the first one, sent on entering, before any text.
        self.typing.assert_awaited_once()
        self.assertGreaterEqual(self.send.await_count, 4)

    async def test_flood_control_pauses_drafts_and_typing_and_keeps_the_latest_text(self):
        self.send.side_effect = [flood(0.3), True]
        async with RichDraftStream(
            self.bot, chat_id=1, draft_id=2, interval=0.05,
            send_typing=self.record_typing, typing_interval=0.05,
        ) as stream:
            self.typing.assert_awaited_once()  # Sent on entering.
            stream.update("one")
            await asyncio.sleep(0.1)
            stream.update("two")
            await asyncio.sleep(0.1)
            self.assertEqual(self.sent(), ["one"])
            self.typing.assert_awaited_once()
            await asyncio.sleep(0.3)
            self.assertEqual(self.sent(), ["one", "two"])
        flooded = next(index for index, (kind, _, _) in enumerate(self.calls) if kind == "draft")
        flooded_at = self.calls[flooded][2]
        self.assertTrue(all(at - flooded_at >= 0.3 for _, _, at in self.calls[flooded + 1:]))

    async def test_unsupported_chat_stops_drafts_but_keeps_typing(self):
        self.send.side_effect = RuntimeError("Textdraft_peer_invalid")
        async with RichDraftStream(
            self.bot, chat_id=1, draft_id=2, interval=0.01,
            send_typing=self.record_typing, typing_interval=0.05,
        ) as stream:
            stream.update("a")
            await asyncio.sleep(0.03)
            stream.update("b")
            await asyncio.sleep(0.2)
        self.assertEqual(self.send.await_count, 1)
        self.assertGreaterEqual(self.typing.await_count, 3)

    async def test_close_neither_flushes_nor_clears_the_draft(self):
        # The final message removes the draft on the client; an empty draft could
        # instead erase another answer's preview in the same chat.
        async with RichDraftStream(self.bot, chat_id=1, draft_id=2, interval=0.1) as stream:
            stream.update("a")
            await asyncio.sleep(0.02)
            stream.update("ab")
        await asyncio.sleep(0.15)
        self.assertEqual(self.sent(), ["a"])

    async def test_streams_in_one_chat_share_the_call_gap_and_flood_pause(self):
        with patch("whaleyeah.rich_message._CHAT_CALL_GAP", 0.1):
            streams = [RichDraftStream(self.bot, chat_id=1, draft_id=index, interval=0.01) for index in (1, 2, 3)]
            elsewhere = RichDraftStream(self.bot, chat_id=9, draft_id=1, interval=0.01)
            for index, stream in enumerate([*streams, elsewhere]):
                await stream.__aenter__()
                stream.update(f"text {index}")
            await asyncio.sleep(0.05)
            chats = [call.kwargs["chat_id"] for call in self.send.await_args_list]
            self.assertEqual(sorted(chats), [1, 9])
            await asyncio.sleep(0.25)
            chat_times = [at for (_, _, at), call in zip(self.calls, self.send.await_args_list)
                          if call.kwargs["chat_id"] == 1]
            self.assertEqual(len(chat_times), 3)
            for earlier, later in zip(chat_times, chat_times[1:]):
                self.assertGreaterEqual(later - earlier, 0.095)

            streams[0].pause(flood(0.3))
            for index, stream in enumerate(streams):
                stream.update(f"more {index}")
            await asyncio.sleep(0.2)
            self.assertEqual(self.send.await_count, 4)
            await asyncio.sleep(0.5)
            self.assertEqual(self.send.await_count, 7)
            for stream in [*streams, elsewhere]:
                await stream.aclose()

    async def test_rejected_draft_waits_for_new_text_and_keeps_typing(self):
        self.send.side_effect = [RuntimeError("Can't parse entities"), True]
        async with RichDraftStream(
            self.bot, chat_id=1, draft_id=2, interval=0.02,
            send_typing=self.record_typing, typing_interval=0.05,
        ) as stream:
            stream.update("**bad")
            await asyncio.sleep(0.2)
            self.assertEqual(self.sent(), ["**bad"])
            self.assertGreaterEqual(self.typing.await_count, 2)
            stream.update("**bad** fixed")
            await asyncio.sleep(0.05)
        self.assertEqual(self.sent(), ["**bad", "**bad** fixed"])

    async def test_typing_stays_alive_while_changing_drafts_keep_failing(self):
        self.send.side_effect = RuntimeError("Can't parse entities")
        async with RichDraftStream(
            self.bot, chat_id=1, draft_id=2, interval=0.02,
            send_typing=self.record_typing, typing_interval=0.1,
        ) as stream:
            for index in range(14):
                stream.update("*" * (index + 1))
                await asyncio.sleep(0.03)
        self.assertGreaterEqual(self.send.await_count, 6)
        self.assertGreaterEqual(self.typing.await_count, 3)
        self.assert_calls_apart(0.02)

    async def test_failed_draft_recovers_even_when_typing_is_always_due(self):
        # Under load a stream's turns can come further apart than the typing
        # interval; typing then must not take every turn after a failure.
        self.send.side_effect = [RuntimeError("Can't parse entities"), True, True, True, True]
        async with RichDraftStream(
            self.bot, chat_id=1, draft_id=2, interval=0.03,
            send_typing=self.record_typing, typing_interval=0.01,
        ) as stream:
            for index in range(12):
                stream.update("*" * (index + 1))
                await asyncio.sleep(0.02)
        self.assertGreaterEqual(self.send.await_count, 3)
        self.assertGreaterEqual(self.typing.await_count, 1)
        kinds = [kind for kind, _, _ in self.calls]
        self.assertEqual(kinds[:4], ["typing", "draft", "typing", "draft"])

    async def test_idle_chat_gates_are_forgotten(self):
        with patch("whaleyeah.rich_message._CHAT_CALL_GAP", 0.05):
            async with RichDraftStream(self.bot, chat_id=1, draft_id=2) as stream:
                stream.update("a")
                await asyncio.sleep(0.01)
            await retry_on_flood(AsyncMock(), chat_id=2)
            self.assertIn(1, rich_message._chat_gates)
            await asyncio.sleep(0.06)
            # Any new chat sweeps idle ones, streamed or not.
            await retry_on_flood(AsyncMock(), chat_id=3)
            self.assertEqual(list(rich_message._chat_gates), [3])

    async def test_final_reply_flood_pauses_drafts_in_the_chat(self):
        async with RichDraftStream(self.bot, chat_id=1, draft_id=2, interval=0.01) as other:
            send = AsyncMock(side_effect=[flood(0.3), "sent"])
            reply = asyncio.create_task(retry_on_flood(send, chat_id=1))
            await asyncio.sleep(0.05)
            other.update("other")
            await asyncio.sleep(0.1)
            self.assertEqual(self.sent(), [])
            self.assertEqual(await reply, "sent")
            await asyncio.sleep(0.05)
            self.assertEqual(self.sent(), ["other"])

    async def test_more_streams_than_fit_take_turns_in_one_chat(self):
        with patch("whaleyeah.rich_message._CHAT_CALL_GAP", 0.03):
            streams = [RichDraftStream(self.bot, chat_id=1, draft_id=index, interval=0.05) for index in range(5)]
            for stream in streams:
                await stream.__aenter__()
            for step in range(60):
                for index, stream in enumerate(streams):
                    stream.update(f"{index}: {'x' * step}")
                await asyncio.sleep(0.01)
            for stream in streams:
                await stream.aclose()
        counts = [0] * len(streams)
        for call in self.send.await_args_list:
            counts[call.kwargs["draft_id"]] += 1
        # Every answer gets its turn in a five-call cycle; none is starved.
        self.assertGreaterEqual(min(counts), 3)
        self.assertLessEqual(max(counts) - min(counts), 1)
        self.assert_calls_apart(0.03)

    async def test_close_does_not_wait_for_the_chat_turn_or_a_pause(self):
        streams = [RichDraftStream(self.bot, chat_id=1, draft_id=index, interval=0.01) for index in (1, 2)]
        for stream in streams:
            await stream.__aenter__()
        streams[0].pause(flood(10))
        for stream in streams:
            stream.update("text")
        await asyncio.sleep(0.05)
        for stream in streams:
            await asyncio.wait_for(stream.aclose(), 0.5)
        self.assertEqual(self.sent(), [])
        self.assertEqual(rich_message._chat_gates[1].queued, 0)

    async def test_gates_with_queued_calls_are_not_forgotten(self):
        gate = rich_message._chat_gate(1)
        far_future = asyncio.get_running_loop().time() + 100

        async def queue():
            async with gate.turn():
                pass

        async with gate.turn():
            waiter = asyncio.create_task(queue())
            await asyncio.sleep(0)
            rich_message._forget_idle_chat_gates(far_future)
            self.assertIs(rich_message._chat_gates[1], gate)
        # The lock is free again, but the queued call has not resumed yet.
        self.assertFalse(gate._turn.locked())
        self.assertFalse(waiter.done())
        rich_message._forget_idle_chat_gates(far_future)
        self.assertIs(rich_message._chat_gates[1], gate)
        await waiter
        rich_message._forget_idle_chat_gates(far_future)
        self.assertNotIn(1, rich_message._chat_gates)

    async def test_queued_reply_gives_up_as_soon_as_a_long_pause_starts(self):
        loop = asyncio.get_running_loop()
        stream = RichDraftStream(self.bot, chat_id=1, draft_id=1, interval=0.01)
        await stream.__aenter__()
        stream.pause(flood(0.3))
        stream.update("text")
        await asyncio.sleep(0.02)  # The stream now holds the chat's turn through the pause.
        send = AsyncMock(return_value="sent")
        reply = asyncio.create_task(retry_on_flood(send, chat_id=1))
        await asyncio.sleep(0.02)
        self.assertFalse(reply.done())
        stream.pause(flood(120))
        started = loop.time()
        with self.assertRaises(RetryAfter):
            await reply
        self.assertLess(loop.time() - started, 0.1)
        send.assert_not_awaited()
        await asyncio.wait_for(stream.aclose(), 0.5)
        self.assertEqual(self.sent(), [])

    async def test_guard_returns_the_work_result_or_its_error(self):
        async with RichDraftStream(self.bot, chat_id=1, draft_id=2) as stream:
            self.assertEqual(await stream.guard(asyncio.sleep(0.01, "done")), "done")
            with self.assertRaisesRegex(RuntimeError, "model failed"):
                await stream.guard(AsyncMock(side_effect=RuntimeError("model failed"))())

    async def test_guard_cancels_work_once_a_long_pause_starts_in_the_chat(self):
        cancelled = asyncio.Event()

        async def generate():
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                cancelled.set()
                raise

        async with RichDraftStream(self.bot, chat_id=1, draft_id=2) as stream:
            work = asyncio.create_task(stream.guard(generate()))
            await asyncio.sleep(0.02)
            pause_chat(1, flood(30))
            await asyncio.sleep(0.02)
            self.assertFalse(work.done())  # A pause the reply can wait out.
            pause_chat(1, flood(120))
            with self.assertRaises(ReplyUndeliverable):
                await asyncio.wait_for(work, 0.5)
        self.assertTrue(cancelled.is_set())
        self.assertNotIn(stream, rich_message._chat_gates[1].streams)

    async def test_guard_does_not_start_work_in_a_chat_paused_too_long(self):
        pause_chat(1, flood(120))
        started = AsyncMock()
        async with RichDraftStream(self.bot, chat_id=1, draft_id=2) as stream:
            with self.assertRaises(ReplyUndeliverable):
                await stream.guard(started())
        started.assert_not_awaited()

    async def test_blocked_bot_stops_the_stream_and_its_work(self):
        self.typing.side_effect = Forbidden("Forbidden: bot was blocked by the user")
        async with RichDraftStream(
            self.bot, chat_id=1, draft_id=2, interval=0.01,
            send_typing=self.record_typing, typing_interval=0.01,
        ) as stream:
            with self.assertRaisesRegex(ReplyUndeliverable, "blocked"):
                await stream.guard(asyncio.sleep(10))
            stream.update("text")
            await asyncio.sleep(0.05)
        self.assertEqual(self.typing.await_count, 1)
        self.assertEqual(self.sent(), [])

    async def test_late_block_is_known_after_close_even_when_the_work_finished(self):
        async def blocked_later(*args, **kwargs):
            await asyncio.sleep(0.05)
            raise Forbidden("Forbidden: bot was blocked by the user")

        self.send.side_effect = blocked_later
        async with RichDraftStream(self.bot, chat_id=1, draft_id=2, interval=0.01) as stream:
            stream.update("text")
            await asyncio.sleep(0.01)  # The draft call is in flight.
            self.assertEqual(await stream.guard(asyncio.sleep(0, "done")), "done")
            self.assertFalse(stream.undeliverable)
        self.assertTrue(stream.undeliverable)

    async def test_first_typing_action_is_sent_before_work_starts(self):
        async with RichDraftStream(self.bot, chat_id=1, draft_id=2, send_typing=self.record_typing) as stream:
            self.typing.assert_awaited_once()
        self.typing.reset_mock()

        self.typing.side_effect = Forbidden("Forbidden: bot was blocked by the user")
        started = AsyncMock()
        async with RichDraftStream(self.bot, chat_id=1, draft_id=2, send_typing=self.record_typing) as stream:
            with self.assertRaises(ReplyUndeliverable):
                await stream.guard(started())
        started.assert_not_awaited()

    async def test_first_typing_action_waits_no_longer_than_a_reply_would(self):
        loop = asyncio.get_running_loop()

        async def slow():
            await asyncio.sleep(0.3)

        with patch("whaleyeah.rich_message.FLOOD_MAX_DELAY", 0.05):
            ahead = asyncio.create_task(retry_on_flood(slow, chat_id=1))
            await asyncio.sleep(0)
            started = loop.time()
            work = AsyncMock()
            async with RichDraftStream(self.bot, chat_id=1, draft_id=2, send_typing=self.record_typing) as stream:
                self.assertLess(loop.time() - started, 0.15)
                with self.assertRaises(ReplyUndeliverable):
                    await stream.guard(work())
            work.assert_not_awaited()
            self.typing.assert_not_awaited()

            # Pauses that each fit the limit but add up past it count together.
            await ahead
            pause_chat(1, flood(0.04))
            loop.call_later(0.03, pause_chat, 1, flood(0.04))
            async with RichDraftStream(self.bot, chat_id=1, draft_id=3, send_typing=self.record_typing) as stream:
                self.assertTrue(stream.undeliverable)
            self.typing.assert_not_awaited()

            # A pause ending just in time, but a stalled event loop resuming too late.
            rich_message._chat_gates.clear()
            pause_chat(1, flood(0.04))
            loop.call_later(0.035, time.sleep, 0.05)
            async with RichDraftStream(self.bot, chat_id=1, draft_id=4, send_typing=self.record_typing) as stream:
                self.assertTrue(stream.undeliverable)
            self.typing.assert_not_awaited()

    async def test_group_streams_send_typing_but_no_drafts(self):
        async with RichDraftStream(
            self.bot, chat_id=-1001234567890, draft_id=2, interval=0.01,
            send_typing=self.record_typing, typing_interval=0.02,
        ) as stream:
            for index in range(5):
                stream.update("x" * (index + 1))
                await asyncio.sleep(0.02)
        self.assertEqual(self.sent(), [])
        self.assertGreaterEqual(self.typing.await_count, 3)

    async def test_block_found_by_any_call_stops_every_answer_in_the_chat(self):
        self.typing.side_effect = Forbidden("Forbidden: bot was kicked from the group chat")
        other = RichDraftStream(self.bot, chat_id=1, draft_id=1)
        elsewhere = RichDraftStream(self.bot, chat_id=2, draft_id=1)
        async with other, elsewhere:
            other_work = asyncio.create_task(other.guard(asyncio.sleep(10)))
            elsewhere_work = asyncio.create_task(elsewhere.guard(asyncio.sleep(0.2, "ok")))
            async with RichDraftStream(self.bot, chat_id=1, draft_id=2, send_typing=self.record_typing):
                with self.assertRaises(ReplyUndeliverable):
                    await asyncio.wait_for(other_work, 0.5)
            self.assertEqual(await elsewhere_work, "ok")

        # A final reply that finds it out stops the others too, without a fallback.
        rich_message._chat_gates.clear()
        fallback = AsyncMock()
        async with RichDraftStream(self.bot, chat_id=1, draft_id=1) as other:
            other_work = asyncio.create_task(other.guard(asyncio.sleep(10)))
            with self.assertRaises(Forbidden):
                await retry_on_flood(
                    AsyncMock(side_effect=Forbidden("Forbidden: bot was blocked by the user")),
                    fallback=fallback, chat_id=1,
                )
            with self.assertRaises(ReplyUndeliverable):
                await asyncio.wait_for(other_work, 0.5)
        fallback.assert_not_awaited()

    async def test_terminal_typing_errors_stop_the_answer_and_transient_ones_do_not(self):
        for error, chat_wide in [
            (ChatMigrated(-1009), True),
            (InvalidToken("Unauthorized"), False),
            (BadRequest("Chat not found"), False),
        ]:
            rich_message._chat_gates.clear()
            self.typing.reset_mock()
            self.typing.side_effect = error
            other = RichDraftStream(self.bot, chat_id=1, draft_id=1)
            async with other, RichDraftStream(
                self.bot, chat_id=1, draft_id=2, send_typing=self.record_typing, typing_interval=0.01,
            ) as stream:
                with self.assertRaises(ReplyUndeliverable):
                    await asyncio.wait_for(stream.guard(asyncio.sleep(10)), 0.5)
                self.assertEqual(other.undeliverable, chat_wide)
            self.assertEqual(self.typing.await_count, 1)

        rich_message._chat_gates.clear()
        self.typing.side_effect = NetworkError("connection reset")
        async with RichDraftStream(
            self.bot, chat_id=1, draft_id=2, send_typing=self.record_typing, typing_interval=0.01, interval=0.01,
        ) as stream:
            self.assertEqual(await stream.guard(asyncio.sleep(0.1, "done")), "done")
        self.assertFalse(stream.undeliverable)
        self.assertGreaterEqual(self.typing.await_count, 2)

    async def test_missing_rich_methods_disable_drafts_and_fall_back_to_plain_text(self):
        # PTB raises InvalidToken for "404 Not Found: method not found" as well.
        self.send.side_effect = InvalidToken("Not Found")
        async with RichDraftStream(
            self.bot, chat_id=1, draft_id=2, interval=0.01,
            send_typing=self.record_typing, typing_interval=0.02,
        ) as stream:
            for index in range(5):
                stream.update("x" * (index + 1))
                await asyncio.sleep(0.02)
            self.assertEqual(await stream.guard(asyncio.sleep(0, "done")), "done")
        self.assertFalse(stream.undeliverable)
        self.assertEqual(self.send.await_count, 1)
        self.assertGreaterEqual(self.typing.await_count, 2)

        plain = AsyncMock(return_value="plain")
        rich = AsyncMock(side_effect=InvalidToken("Not Found"))
        self.assertEqual(await retry_on_flood(rich, fallback=plain, chat_id=1), "plain")

    async def test_cancelled_guard_waits_for_the_work_to_clean_up(self):
        cleaned_up = asyncio.Event()

        async def generate():
            try:
                await asyncio.sleep(10)
            finally:
                await asyncio.sleep(0.02)  # e.g. closing the HTTP stream
                cleaned_up.set()

        async with RichDraftStream(self.bot, chat_id=1, draft_id=2) as stream:
            work = asyncio.create_task(stream.guard(generate()))
            await asyncio.sleep(0.01)
            work.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await work
            self.assertTrue(cleaned_up.is_set())

    async def test_default_intervals_follow_the_module_constants(self):
        with patch("whaleyeah.rich_message.RICH_DRAFT_INTERVAL", 0.3):
            stream = RichDraftStream(self.bot, chat_id=1, draft_id=2)
        self.assertEqual(stream._interval, 0.3)
        self.assertEqual(stream._typing_interval, rich_message.CHAT_ACTION_INTERVAL)


class FloodRetryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        for patcher in [
            patch("whaleyeah.rich_message._CHAT_MESSAGE_GAP", 0.0),
            patch.dict(rich_message._chat_gates, clear=True),
        ]:
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_retry_after_seconds_reads_both_forms_without_deprecation_warnings(self):
        whole, partial = flood(3), flood(0.5)
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            self.assertEqual(retry_after_seconds(whole), 3.0)
            self.assertEqual(retry_after_seconds(partial), 0.5)

    async def test_final_send_is_retried_only_after_the_requested_wait(self):
        loop = asyncio.get_running_loop()
        attempts = []

        async def send():
            attempts.append(loop.time())
            if len(attempts) == 1:
                raise flood(0.2)
            return "sent"

        self.assertEqual(await retry_on_flood(send, chat_id=1), "sent")
        self.assertEqual(len(attempts), 2)
        self.assertGreaterEqual(attempts[1] - attempts[0], 0.2)

    async def test_concurrent_replies_wait_for_the_chat_pause_extended_meanwhile(self):
        loop = asyncio.get_running_loop()
        attempts = {"slow": [], "fast": []}

        def sender(name, delay, in_flight=0.0):
            async def send():
                attempts[name].append(loop.time())
                await asyncio.sleep(in_flight)
                if len(attempts[name]) == 1:
                    raise flood(delay)
                return name
            return send

        with patch.dict(rich_message._chat_gates, clear=True):
            slow_reply = asyncio.create_task(retry_on_flood(sender("slow", 0.4, in_flight=0.05), chat_id=1))
            await asyncio.sleep(0)
            fast_reply = asyncio.create_task(retry_on_flood(sender("fast", 0.1), chat_id=1))
            self.assertEqual(await asyncio.gather(slow_reply, fast_reply), ["slow", "fast"])
        slow_flooded_at = attempts["slow"][0] + 0.05
        self.assertGreaterEqual(attempts["fast"][1], slow_flooded_at + 0.4 - 0.01)
        self.assertGreaterEqual(attempts["slow"][1], slow_flooded_at + 0.4 - 0.01)

    async def test_send_waits_for_an_existing_pause_and_gives_up_on_a_long_one(self):
        with patch.dict(rich_message._chat_gates, clear=True):
            loop = asyncio.get_running_loop()
            pause_chat(1, flood(0.2))
            paused_at = loop.time()
            sent_at = []

            async def send():
                sent_at.append(loop.time())
                return "sent"

            self.assertEqual(await retry_on_flood(send, chat_id=1), "sent")
            self.assertGreaterEqual(sent_at[0] - paused_at, 0.19)

            pause_chat(1, flood(120))
            with self.assertRaises(RetryAfter):
                await retry_on_flood(send, chat_id=1)
            with self.assertRaises(RetryAfter):
                check_flood_control(1)
            check_flood_control(2)
            self.assertEqual(len(sent_at), 1)

    async def test_long_or_repeated_flood_control_is_raised(self):
        long_wait = AsyncMock(side_effect=flood(120))
        with self.assertRaises(RetryAfter):
            await retry_on_flood(long_wait, chat_id=1)
        self.assertEqual(long_wait.await_count, 1)
        rich_message._chat_gates.clear()

        always = AsyncMock(side_effect=flood(0.01))
        with self.assertRaises(RetryAfter):
            await retry_on_flood(always, attempts=2, chat_id=1)
        self.assertEqual(always.await_count, 2)

    async def test_fallback_keeps_the_reply_turn(self):
        sent = []
        rich_started = asyncio.Event()

        async def rich():
            rich_started.set()
            await asyncio.sleep(0.02)
            raise RuntimeError("Can't parse entities")

        async def plain(name):
            sent.append(name)
            return name

        first = asyncio.create_task(retry_on_flood(rich, fallback=lambda: plain("first"), chat_id=1))
        await rich_started.wait()
        second = asyncio.create_task(retry_on_flood(lambda: plain("second"), chat_id=1))
        self.assertEqual(await asyncio.gather(first, second), ["first", "second"])
        self.assertEqual(sent, ["first", "second"])

        broken = AsyncMock(side_effect=RuntimeError("network"))
        with self.assertRaisesRegex(RuntimeError, "network"):
            await retry_on_flood(broken, fallback=broken, chat_id=1)
        self.assertEqual(broken.await_count, 2)

    async def test_replies_queued_before_a_block_are_dropped_and_later_ones_sent(self):
        async def blocked():
            await asyncio.sleep(0.02)
            raise Forbidden("Forbidden: bot was blocked by the user")

        queued = AsyncMock(return_value="queued")
        first = asyncio.create_task(retry_on_flood(blocked, chat_id=1))
        await asyncio.sleep(0)
        second = asyncio.create_task(retry_on_flood(queued, chat_id=1))
        with self.assertRaises(Forbidden):
            await first
        with self.assertRaises(ReplyUndeliverable):
            await second
        queued.assert_not_awaited()
        # The user may unblock the bot; a new reply is tried again.
        await asyncio.sleep(0.01)
        self.assertEqual(await retry_on_flood(queued, chat_id=1), "queued")

    async def test_max_delay_bounds_the_whole_reply(self):
        loop = asyncio.get_running_loop()
        floods = AsyncMock(side_effect=[flood(0.06), flood(0.06), "sent"])
        started = loop.time()
        with self.assertRaises(RetryAfter):
            await retry_on_flood(floods, chat_id=1, max_delay=0.1)
        # The second pause would end past the deadline, so the reply gives up then.
        self.assertEqual(floods.await_count, 2)
        self.assertLess(loop.time() - started, 0.1)
        rich_message._chat_gates.clear()

        async def slow():
            await asyncio.sleep(0.3)
            return "slow"

        queued = AsyncMock(return_value="queued")
        ahead = asyncio.create_task(retry_on_flood(slow, chat_id=1))
        await asyncio.sleep(0)
        started = loop.time()
        with self.assertRaises(RetryAfter):
            await retry_on_flood(queued, chat_id=1, max_delay=0.05)
        self.assertLess(loop.time() - started, 0.15)
        queued.assert_not_awaited()
        self.assertEqual(await ahead, "slow")
        rich_message._chat_gates.clear()

        async def slow_failure():
            await asyncio.sleep(0.1)
            raise RuntimeError("Can't parse entities")

        fallback = AsyncMock(return_value="plain")
        with self.assertRaises(RetryAfter):
            await retry_on_flood(slow_failure, fallback=fallback, chat_id=1, max_delay=0.05)
        fallback.assert_not_awaited()

    async def test_group_replies_keep_the_group_gap(self):
        loop = asyncio.get_running_loop()
        sent = {-5: [], 5: []}

        def sender(chat):
            async def send():
                sent[chat].append(loop.time())
            return send

        with patch("whaleyeah.rich_message._GROUP_MESSAGE_GAP", 0.1):
            await asyncio.gather(*(retry_on_flood(sender(chat), chat_id=chat) for chat in (-5, -5, 5, 5)))
        group, private = sent[-5], sent[5]
        self.assertGreaterEqual(group[1] - group[0], 0.095)
        self.assertLess(private[1] - private[0], 0.05)

    async def test_pause_skips_waiters_that_already_gave_up(self):
        loop = asyncio.get_running_loop()
        gate = rich_message._chat_gate(1)
        with self.assertRaises(TimeoutError):
            async with asyncio.timeout(0) as expired:
                await asyncio.sleep(1)
        # As between a waiter's timeout firing and its cleanup running.
        gate._waiting[expired] = loop.time()
        pause_chat(1, flood(1))
        self.assertGreater(gate.paused_until, loop.time())

    async def test_first_queued_reply_keeps_its_turn_across_flood_retries(self):
        sent = []

        def sender(name, floods):
            async def send():
                if floods:
                    raise floods.pop()
                sent.append(name)
                return name
            return send

        with patch.dict(rich_message._chat_gates, clear=True):
            first = asyncio.create_task(retry_on_flood(
                sender("first", [flood(0.1)]), chat_id=1,
            ))
            await asyncio.sleep(0)
            second = asyncio.create_task(retry_on_flood(
                sender("second", []), chat_id=1,
            ))
            self.assertEqual(await asyncio.gather(first, second), ["first", "second"])
        self.assertEqual(sent, ["first", "second"])

    async def test_concurrent_final_replies_after_a_pause_are_sent_in_order_and_spaced(self):
        # A chat that accepts one message per gap: replies released together by
        # the end of a pause would otherwise collide and exhaust their retries.
        loop = asyncio.get_running_loop()
        gap = 0.05
        sent = []

        def sender(name):
            async def send():
                now = loop.time()
                if sent and now - sent[-1][1] < gap * 0.9:
                    raise flood(gap)
                sent.append((name, now))
                return name
            return send

        with (
            patch("whaleyeah.rich_message._CHAT_MESSAGE_GAP", gap),
            patch.dict(rich_message._chat_gates, clear=True),
        ):
            pause_chat(1, flood(0.1))
            paused_at = loop.time()
            replies = []
            for index in range(4):
                replies.append(asyncio.create_task(retry_on_flood(sender(index), attempts=1, chat_id=1)))
                await asyncio.sleep(0)
            self.assertEqual(await asyncio.gather(*replies), [0, 1, 2, 3])
        self.assertEqual([name for name, _ in sent], [0, 1, 2, 3])
        self.assertGreaterEqual(sent[0][1] - paused_at, 0.1 - 0.01)
        for (_, earlier), (_, later) in zip(sent, sent[1:]):
            self.assertGreaterEqual(later - earlier, gap * 0.95)


class OpenAICompatibleCallbackTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        with patch("whaleyeah.plugins.openai_compatible.openaibot_compatible.AsyncOpenAI"):
            self.bot = OpenAICompatibleBot({"api_key": "test-key", "model": "test-model", "whitelist_chat": [-101]})
        self.bot._build_message_from_tg_message = AsyncMock(return_value={"role": "user", "content": "hi"})

        async def stream(messages):
            for part in ["Hello", " world"]:
                yield part
                await asyncio.sleep(0.02)

        self.bot._stream_response_text = stream
        telegram = SimpleNamespace(
            name="@whale", token="123456:secret",
            get_chat_administrators=AsyncMock(return_value=(SimpleNamespace(user=SimpleNamespace(id=42)),)),
        )
        self.message = SimpleNamespace(
            text="/openai hi", caption=None, id=1, chat_id=10, reply_to_message=None,
            message_thread_id=None, get_bot=lambda: telegram,
            reply_chat_action=AsyncMock(), reply_text=AsyncMock(),
        )
        self.update = SimpleNamespace(
            effective_message=self.message, edited_message=None,
            effective_user=SimpleNamespace(id=42), update_id=123, get_bot=lambda: telegram,
        )
        self.context = SimpleNamespace(bot=telegram, job_queue=Mock())
        self.drafts = AsyncMock(return_value=True)
        self.reply = AsyncMock()
        for patcher in [
            patch("whaleyeah.rich_message.send_rich_message_draft", self.drafts),
            patch("whaleyeah.rich_message.RICH_DRAFT_INTERVAL", 0.01),
            patch("whaleyeah.rich_message._CHAT_CALL_GAP", 0.0),
            patch("whaleyeah.rich_message._CHAT_MESSAGE_GAP", 0.0),
            patch.dict(rich_message._chat_gates, clear=True),
            patch("whaleyeah.plugins.openai_compatible.openaibot_compatible.reply_rich_message", self.reply),
        ]:
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_admin_lookup_retries_a_timeout_in_the_same_command(self):
        lookup = self.update.get_bot().get_chat_administrators
        lookup.side_effect = [TimedOut(), lookup.return_value]
        self.reply.return_value = SimpleNamespace(id=100, chat_id=10)
        await self.bot.callback(self.update, SimpleNamespace())
        self.assertEqual(lookup.await_count, 2)
        self.reply.assert_awaited_once()

    async def test_streamed_answer_is_drafted_replied_and_remembered(self):
        self.reply.side_effect = [flood(0.01), SimpleNamespace(id=100, chat_id=10)]
        await self.bot.callback(self.update, SimpleNamespace())

        drafts = [call.kwargs["markdown"] for call in self.drafts.await_args_list]
        self.assertEqual(drafts[0], "Hello")
        self.assertNotIn("", drafts)
        self.assertEqual(self.reply.await_count, 2)
        self.assertEqual(self.reply.await_args.kwargs["markdown"], "Hello world")
        self.message.reply_text.assert_not_awaited()
        self.assertEqual(self.bot.memory["10<-100"][-1], {"role": "assistant", "content": "Hello world"})

    async def test_exhausted_flood_control_sends_nothing_else(self):
        self.reply.side_effect = flood(120)
        await self.bot.callback(self.update, SimpleNamespace())

        self.assertEqual(self.reply.await_count, 1)
        self.message.reply_text.assert_not_awaited()
        self.assertEqual(self.bot.memory, {})
        drafts = [call.kwargs["markdown"] for call in self.drafts.await_args_list]
        self.assertIn("Hello", drafts)
        self.assertNotIn("", drafts)

    async def test_long_flood_pause_skips_generation_and_early_replies_wait_their_turn(self):
        generated = AsyncMock()

        async def stream(messages):
            await generated()
            yield "never"

        self.bot._stream_response_text = stream
        pause_chat(10, flood(120))
        await self.bot.callback(self.update, SimpleNamespace())
        self.bot._build_message_from_tg_message.assert_not_awaited()
        generated.assert_not_awaited()
        self.drafts.assert_not_awaited()
        self.reply.assert_not_awaited()

        rich_message._chat_gates.clear()
        self.message.text = "/openai"
        pause_chat(10, flood(0.1))
        paused_at = asyncio.get_running_loop().time()
        await self.bot.callback(self.update, self.context)
        self.message.reply_text.assert_awaited_once_with("食用方式：/openai 你好")
        self.assertGreaterEqual(asyncio.get_running_loop().time() - paused_at, 0.09)
        self.context.job_queue.run_once.assert_called_once()

    async def test_empty_caption_hint_can_already_be_deleted(self):
        self.message.chat_id = -101
        self.message.text = None
        self.message.caption = "/openai@whale"
        delete = AsyncMock(side_effect=BadRequest("Message to delete not found"))
        self.message.reply_text.return_value = SimpleNamespace(delete=delete)

        await self.bot.callback(self.update, self.context)

        self.bot._build_message_from_tg_message.assert_not_awaited()
        schedule = self.context.job_queue.run_once
        schedule.assert_called_once()
        delete.assert_not_awaited()
        await schedule.call_args.args[0](self.context)
        delete.assert_awaited_once_with()
        self.message.reply_text.assert_awaited_once_with("食用方式：/openai@whale 你好")

    async def test_undelivered_usage_hint_schedules_no_deletion(self):
        self.message.text = "/openai"
        self.message.reply_text.side_effect = Forbidden("Bot was blocked")
        await self.bot.callback(self.update, self.context)
        self.message.reply_text.assert_awaited_once()
        self.context.job_queue.run_once.assert_not_called()

    async def test_generation_stops_when_typing_finds_a_long_pause(self):
        self.message.reply_chat_action.side_effect = flood(120)
        produced = []

        async def stream(messages):
            for part in ["a", "b", "c", "d"]:
                await asyncio.sleep(0.02)
                produced.append(part)
                yield part

        self.bot._stream_response_text = stream
        await self.bot.callback(self.update, SimpleNamespace())
        self.message.reply_chat_action.assert_awaited_once()
        self.assertEqual(produced, [])
        self.reply.assert_not_awaited()
        self.message.reply_text.assert_not_awaited()

    async def test_generation_stops_when_the_bot_is_blocked(self):
        self.message.reply_chat_action.side_effect = Forbidden("Forbidden: bot was blocked by the user")
        produced = []

        async def stream(messages):
            for part in ["a", "b"]:
                await asyncio.sleep(0.02)
                produced.append(part)
                yield part

        self.bot._stream_response_text = stream
        await self.bot.callback(self.update, SimpleNamespace())
        self.assertEqual(produced, [])
        self.drafts.assert_not_awaited()
        self.reply.assert_not_awaited()
        self.message.reply_text.assert_not_awaited()
        self.assertEqual(self.bot.memory, {})

    async def test_block_found_while_closing_skips_delivery(self):
        async def blocked_later(*args, **kwargs):
            await asyncio.sleep(0.1)
            raise Forbidden("Forbidden: bot was blocked by the user")

        # The draft call is still in flight when the answer is complete.
        self.drafts.side_effect = blocked_later
        await self.bot.callback(self.update, SimpleNamespace())
        self.drafts.assert_awaited_once()
        self.reply.assert_not_awaited()
        self.message.reply_text.assert_not_awaited()
        self.assertEqual(self.bot.memory, {})

    async def test_non_text_response_content_is_reported_as_an_error(self):
        async def stream(messages):
            yield "Hello"
            yield [{"type": "text", "text": "structured"}]

        self.bot._stream_response_text = stream
        await self.bot.callback(self.update, SimpleNamespace())
        markdown = self.reply.await_args.kwargs["markdown"]
        self.assertTrue(markdown.startswith("Hello"))
        self.assertIn("unexpected response content: list", markdown)

    async def test_no_error_report_to_a_chat_that_blocked_the_bot(self):
        self.reply.side_effect = Forbidden("Forbidden: bot was blocked by the user")
        await self.bot.callback(self.update, SimpleNamespace())
        self.assertEqual(self.reply.await_count, 1)
        self.message.reply_text.assert_not_awaited()

    async def test_error_report_goes_through_flood_control(self):
        self.reply.side_effect = RuntimeError("bad markdown")
        self.message.reply_text.side_effect = [RuntimeError("plain text failed"), flood(120)]
        await self.bot.callback(self.update, SimpleNamespace())

        self.assertEqual(self.message.reply_text.await_count, 2)
        self.assertEqual(self.message.reply_text.await_args.args, ("plain text failed",))
        self.assertGreater(rich_message._chat_gates[10].paused_until, asyncio.get_running_loop().time() + 100)


if __name__ == "__main__":
    unittest.main()
