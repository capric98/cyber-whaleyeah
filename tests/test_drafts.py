"""Rich message drafts stay within Telegram's per-chat flood limits."""

import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from telegram.error import BadRequest, ChatMigrated, Forbidden, InvalidToken, NetworkError, RetryAfter

from fake_clock import InstantLoop
from fake_telegram import flood
from whaleyeah.tg import drafts
from whaleyeah.tg.delivery import Delivery, ReplyUndeliverable
from whaleyeah.tg.drafts import RichDraftStream


class DraftIntervalTests(unittest.TestCase):
    def test_chat_gap_stays_below_telegram_limits_and_fits_three_answers(self):
        gap = drafts._CHAT_CALL_GAP
        # Calls are at least `gap` apart; count both ends of a closed window.
        self.assertLess(int(30 / gap) + 1, 40)
        self.assertLess(int(5 / gap) + 1, 20)
        self.assertLessEqual(3 * gap, drafts.RICH_DRAFT_INTERVAL)


class DraftStreamTests(unittest.IsolatedAsyncioTestCase):
    loop_factory = InstantLoop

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
        self.delivery = Delivery(SimpleNamespace())
        for patcher in [
            patch("whaleyeah.tg.drafts.send_rich_message_draft", record_draft),
            patch("whaleyeah.tg.drafts._CHAT_CALL_GAP", 0.0),
            patch("whaleyeah.tg.delivery._CHAT_MESSAGE_GAP", 0.0),
        ]:
            patcher.start()
            self.addCleanup(patcher.stop)

    def sent(self):
        return [text for kind, text, _ in self.calls if kind == "draft"]

    def assert_calls_apart(self, interval):
        times = [at for _, _, at in self.calls]
        for earlier, later in zip(times, times[1:]):
            self.assertGreaterEqual(later, earlier + interval)

    async def test_text_is_coalesced_until_the_interval_and_then_flushed(self):
        async with RichDraftStream(self.delivery, chat_id=1, draft_id=2, interval=0.2) as stream:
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
            async with RichDraftStream(self.delivery, chat_id=1, draft_id=2, interval=0.05) as stream:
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
        with patch("whaleyeah.tg.drafts.RICH_MESSAGE_MAX_LENGTH", 10):
            async with RichDraftStream(self.delivery, chat_id=1, draft_id=2, interval=0.01) as stream:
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
            self.delivery, chat_id=1, draft_id=2, interval=0.1,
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
            self.delivery, chat_id=1, draft_id=2, interval=0.02,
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
            self.delivery, chat_id=1, draft_id=2, interval=0.05,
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
        self.assertTrue(all(at >= flooded_at + 0.3 for _, _, at in self.calls[flooded + 1:]))

    async def test_unsupported_chat_stops_drafts_but_keeps_typing(self):
        self.send.side_effect = RuntimeError("Textdraft_peer_invalid")
        async with RichDraftStream(
            self.delivery, chat_id=1, draft_id=2, interval=0.01,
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
        async with RichDraftStream(self.delivery, chat_id=1, draft_id=2, interval=0.1) as stream:
            stream.update("a")
            await asyncio.sleep(0.02)
            stream.update("ab")
        await asyncio.sleep(0.15)
        self.assertEqual(self.sent(), ["a"])

    async def test_streams_in_one_chat_share_the_call_gap_and_flood_pause(self):
        with patch("whaleyeah.tg.drafts._CHAT_CALL_GAP", 0.1):
            streams = [RichDraftStream(self.delivery, chat_id=1, draft_id=index, interval=0.01) for index in (1, 2, 3)]
            elsewhere = RichDraftStream(self.delivery, chat_id=9, draft_id=1, interval=0.01)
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

            self.delivery.pause(1, flood(0.3))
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
            self.delivery, chat_id=1, draft_id=2, interval=0.02,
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
            self.delivery, chat_id=1, draft_id=2, interval=0.02,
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
            self.delivery, chat_id=1, draft_id=2, interval=0.03,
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
        with patch("whaleyeah.tg.drafts._CHAT_CALL_GAP", 0.05):
            async with RichDraftStream(self.delivery, chat_id=1, draft_id=2) as stream:
                stream.update("a")
                await asyncio.sleep(0.01)
            await self.delivery.send(2, AsyncMock())
            self.assertIn(1, self.delivery._gates)
            await asyncio.sleep(0.06)
            # Any new chat sweeps idle ones, streamed or not.
            await self.delivery.send(3, AsyncMock())
            self.assertEqual(list(self.delivery._gates), [3])

    async def test_final_reply_flood_pauses_drafts_in_the_chat(self):
        async with RichDraftStream(self.delivery, chat_id=1, draft_id=2, interval=0.01) as other:
            send = AsyncMock(side_effect=[flood(0.3), "sent"])
            reply = asyncio.create_task(self.delivery.send(1, send))
            await asyncio.sleep(0.05)
            other.update("other")
            await asyncio.sleep(0.1)
            self.assertEqual(self.sent(), [])
            self.assertEqual(await reply, "sent")
            await asyncio.sleep(0.05)
            self.assertEqual(self.sent(), ["other"])

    async def test_more_streams_than_fit_take_turns_in_one_chat(self):
        with patch("whaleyeah.tg.drafts._CHAT_CALL_GAP", 0.03):
            streams = [RichDraftStream(self.delivery, chat_id=1, draft_id=index, interval=0.05) for index in range(5)]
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
        streams = [RichDraftStream(self.delivery, chat_id=1, draft_id=index, interval=0.01) for index in (1, 2)]
        for stream in streams:
            await stream.__aenter__()
        self.delivery.pause(1, flood(10))
        for stream in streams:
            stream.update("text")
        await asyncio.sleep(0.05)
        for stream in streams:
            await asyncio.wait_for(stream.aclose(), 0.5)
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.delivery.gate(1).queued, 0)

    async def test_queued_reply_gives_up_as_soon_as_a_long_pause_starts(self):
        loop = asyncio.get_running_loop()
        stream = RichDraftStream(self.delivery, chat_id=1, draft_id=1, interval=0.01)
        await stream.__aenter__()
        self.delivery.pause(1, flood(0.3))
        stream.update("text")
        await asyncio.sleep(0.02)  # The stream now holds the chat's turn through the pause.
        send = AsyncMock(return_value="sent")
        reply = asyncio.create_task(self.delivery.send(1, send))
        await asyncio.sleep(0.02)
        self.assertFalse(reply.done())
        self.delivery.pause(1, flood(120))
        started = loop.time()
        with self.assertRaises(RetryAfter):
            await reply
        self.assertLess(loop.time() - started, 0.1)
        send.assert_not_awaited()
        await asyncio.wait_for(stream.aclose(), 0.5)
        self.assertEqual(self.sent(), [])

    async def test_guard_returns_the_work_result_or_its_error(self):
        async with RichDraftStream(self.delivery, chat_id=1, draft_id=2) as stream:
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

        async with RichDraftStream(self.delivery, chat_id=1, draft_id=2) as stream:
            work = asyncio.create_task(stream.guard(generate()))
            await asyncio.sleep(0.02)
            self.delivery.pause(1, flood(30))
            await asyncio.sleep(0.02)
            self.assertFalse(work.done())  # A pause the reply can wait out.
            self.delivery.pause(1, flood(120))
            with self.assertRaises(ReplyUndeliverable):
                await asyncio.wait_for(work, 0.5)
        self.assertTrue(cancelled.is_set())
        self.assertNotIn(stream, self.delivery.gate(1).streams)

    async def test_guard_does_not_start_work_in_a_chat_paused_too_long(self):
        self.delivery.pause(1, flood(120))
        started = AsyncMock()
        async with RichDraftStream(self.delivery, chat_id=1, draft_id=2) as stream:
            with self.assertRaises(ReplyUndeliverable):
                await stream.guard(started())
        started.assert_not_awaited()

    async def test_blocked_bot_stops_the_stream_and_its_work(self):
        self.typing.side_effect = Forbidden("Forbidden: bot was blocked by the user")
        async with RichDraftStream(
            self.delivery, chat_id=1, draft_id=2, interval=0.01,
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
        async with RichDraftStream(self.delivery, chat_id=1, draft_id=2, interval=0.01) as stream:
            stream.update("text")
            await asyncio.sleep(0.01)  # The draft call is in flight.
            self.assertEqual(await stream.guard(asyncio.sleep(0, "done")), "done")
            self.assertFalse(stream.undeliverable)
        self.assertTrue(stream.undeliverable)

    async def test_first_typing_action_is_sent_before_work_starts(self):
        async with RichDraftStream(self.delivery, chat_id=1, draft_id=2, send_typing=self.record_typing) as stream:
            self.typing.assert_awaited_once()
        self.typing.reset_mock()

        self.typing.side_effect = Forbidden("Forbidden: bot was blocked by the user")
        started = AsyncMock()
        async with RichDraftStream(self.delivery, chat_id=1, draft_id=2, send_typing=self.record_typing) as stream:
            with self.assertRaises(ReplyUndeliverable):
                await stream.guard(started())
        started.assert_not_awaited()

    async def test_first_typing_action_waits_no_longer_than_a_reply_would(self):
        loop = asyncio.get_running_loop()

        async def slow():
            await asyncio.sleep(0.3)

        with patch("whaleyeah.tg.drafts.FLOOD_MAX_DELAY", 0.05), patch("whaleyeah.tg.delivery.FLOOD_MAX_DELAY", 0.05):
            ahead = asyncio.create_task(self.delivery.send(1, slow))
            await asyncio.sleep(0)
            started = loop.time()
            work = AsyncMock()
            async with RichDraftStream(self.delivery, chat_id=1, draft_id=2, send_typing=self.record_typing) as stream:
                self.assertLess(loop.time() - started, 0.15)
                with self.assertRaises(ReplyUndeliverable):
                    await stream.guard(work())
            work.assert_not_awaited()
            self.typing.assert_not_awaited()

            # Pauses that each fit the limit but add up past it count together.
            await ahead
            self.delivery.pause(1, flood(0.04))
            loop.call_later(0.03, self.delivery.pause, 1, flood(0.04))
            async with RichDraftStream(self.delivery, chat_id=1, draft_id=3, send_typing=self.record_typing) as stream:
                self.assertTrue(stream.undeliverable)
            self.typing.assert_not_awaited()

            # A pause ending just in time, but a stalled event loop resuming too late.
            self.delivery = Delivery(SimpleNamespace())
            self.delivery.pause(1, flood(0.04))
            loop.call_later(0.035, loop.stall, 0.05)
            async with RichDraftStream(self.delivery, chat_id=1, draft_id=4, send_typing=self.record_typing) as stream:
                self.assertTrue(stream.undeliverable)
            self.typing.assert_not_awaited()

            # The same limit holds for a stream that is already open.
            self.delivery = Delivery(SimpleNamespace())
            async with RichDraftStream(self.delivery, chat_id=1, draft_id=5) as stream:
                self.delivery.pause(1, flood(0.04))
                self.assertFalse(stream.undeliverable)
                self.delivery.pause(1, flood(0.1))
                self.assertTrue(stream.undeliverable)

    async def test_group_streams_send_typing_but_no_drafts(self):
        async with RichDraftStream(
            self.delivery, chat_id=-1001234567890, draft_id=2, interval=0.01,
            send_typing=self.record_typing, typing_interval=0.02,
        ) as stream:
            for index in range(5):
                stream.update("x" * (index + 1))
                await asyncio.sleep(0.02)
        self.assertEqual(self.sent(), [])
        self.assertGreaterEqual(self.typing.await_count, 3)

    async def test_block_found_by_any_call_stops_every_answer_in_the_chat(self):
        self.typing.side_effect = Forbidden("Forbidden: bot was kicked from the group chat")
        other = RichDraftStream(self.delivery, chat_id=1, draft_id=1)
        elsewhere = RichDraftStream(self.delivery, chat_id=2, draft_id=1)
        async with other, elsewhere:
            other_work = asyncio.create_task(other.guard(asyncio.sleep(10)))
            elsewhere_work = asyncio.create_task(elsewhere.guard(asyncio.sleep(0.2, "ok")))
            async with RichDraftStream(self.delivery, chat_id=1, draft_id=2, send_typing=self.record_typing):
                with self.assertRaises(ReplyUndeliverable):
                    await asyncio.wait_for(other_work, 0.5)
            self.assertEqual(await elsewhere_work, "ok")

        # A final reply that finds it out stops the others too, without a fallback.
        self.delivery = Delivery(SimpleNamespace())
        fallback = AsyncMock()
        async with RichDraftStream(self.delivery, chat_id=1, draft_id=1) as other:
            other_work = asyncio.create_task(other.guard(asyncio.sleep(10)))
            with self.assertRaises(Forbidden):
                await self.delivery.send(
                    1, AsyncMock(side_effect=Forbidden("Forbidden: bot was blocked by the user")), fallback=fallback,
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
            self.delivery = Delivery(SimpleNamespace())
            self.typing.reset_mock()
            self.typing.side_effect = error
            other = RichDraftStream(self.delivery, chat_id=1, draft_id=1)
            async with other, RichDraftStream(
                self.delivery, chat_id=1, draft_id=2, send_typing=self.record_typing, typing_interval=0.01,
            ) as stream:
                with self.assertRaises(ReplyUndeliverable):
                    await asyncio.wait_for(stream.guard(asyncio.sleep(10)), 0.5)
                self.assertEqual(other.undeliverable, chat_wide)
            self.assertEqual(self.typing.await_count, 1)

        self.delivery = Delivery(SimpleNamespace())
        self.typing.side_effect = NetworkError("connection reset")
        async with RichDraftStream(
            self.delivery, chat_id=1, draft_id=2, send_typing=self.record_typing, typing_interval=0.01, interval=0.01,
        ) as stream:
            self.assertEqual(await stream.guard(asyncio.sleep(0.1, "done")), "done")
        self.assertFalse(stream.undeliverable)
        self.assertGreaterEqual(self.typing.await_count, 2)

    async def test_missing_rich_methods_disable_drafts_and_fall_back_to_plain_text(self):
        # PTB raises InvalidToken for "404 Not Found: method not found" as well.
        self.send.side_effect = InvalidToken("Not Found")
        async with RichDraftStream(
            self.delivery, chat_id=1, draft_id=2, interval=0.01,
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
        self.assertEqual(await self.delivery.send(1, rich, fallback=plain), "plain")

    async def test_cancelled_guard_waits_for_the_work_to_clean_up(self):
        cleaned_up = asyncio.Event()

        async def generate():
            try:
                await asyncio.sleep(10)
            finally:
                await asyncio.sleep(0.02)  # e.g. closing the HTTP stream
                cleaned_up.set()

        async with RichDraftStream(self.delivery, chat_id=1, draft_id=2) as stream:
            work = asyncio.create_task(stream.guard(generate()))
            await asyncio.sleep(0.01)
            work.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await work
            self.assertTrue(cleaned_up.is_set())

    async def test_log_names_only_the_type_of_what_fails_after_a_cancellation(self):
        async def generate():
            try:
                await asyncio.sleep(10)
            finally:
                raise RuntimeError("cannot answer this prompt")

        async with RichDraftStream(self.delivery, chat_id=1, draft_id=2) as stream:
            asyncio.get_running_loop().call_later(0.01, stream.abort, "blocked")
            with self.assertLogs("whaleyeah", "WARNING") as log, self.assertRaisesRegex(ReplyUndeliverable, "blocked"):
                await stream.guard(generate())
        self.assertRegex("\n".join(log.output), "WARNING.*RuntimeError")
        self.assertNotIn("prompt", "\n".join(log.output))

    async def test_guard_leaves_no_task_behind(self):
        async def fail():
            raise RuntimeError("model failed")

        async with RichDraftStream(self.delivery, chat_id=1, draft_id=2) as stream:
            before = asyncio.all_tasks()
            await stream.guard(asyncio.sleep(0))
            self.assertEqual(asyncio.all_tasks() - before, set())
            with self.assertRaisesRegex(RuntimeError, "model failed"):
                await stream.guard(fail())
            self.assertEqual(asyncio.all_tasks() - before, set())

            work = asyncio.create_task(stream.guard(asyncio.sleep(10)))
            await asyncio.sleep(0.01)
            work.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await work
            self.assertEqual(asyncio.all_tasks() - before, set())

            asyncio.get_running_loop().call_later(0.01, stream.abort, "blocked")
            with self.assertRaisesRegex(ReplyUndeliverable, "blocked"):
                await stream.guard(asyncio.sleep(10))
            self.assertEqual(asyncio.all_tasks() - before, set())

    async def test_guard_never_leaves_work_running_if_it_is_cancelled_while_it_gives_up(self):
        for steps in range(6):
            with self.subTest(steps=steps):
                before = asyncio.all_tasks()
                async with RichDraftStream(self.delivery, chat_id=1, draft_id=2) as stream:
                    guarded = asyncio.create_task(stream.guard(asyncio.sleep(10)))
                    await asyncio.sleep(0.01)
                    stream.abort("blocked")
                    for _ in range(steps):
                        await asyncio.sleep(0)
                    guarded.cancel()
                    with self.assertRaises((asyncio.CancelledError, ReplyUndeliverable)):
                        await guarded
                await asyncio.sleep(0.01)
                self.assertEqual(asyncio.all_tasks() - before, set())

    async def test_cancelled_close_waits_for_the_call_in_flight_to_clean_up(self):
        sending, cleaned_up = asyncio.Event(), asyncio.Event()

        async def send_slowly(*args, **kwargs):
            sending.set()
            try:
                await asyncio.sleep(10)
            finally:
                await asyncio.sleep(0.02)  # e.g. closing the connection
                cleaned_up.set()

        self.send.side_effect = send_slowly
        before = asyncio.all_tasks()
        stream = await RichDraftStream(self.delivery, chat_id=1, draft_id=2).__aenter__()
        stream.update("a")
        await sending.wait()
        closing = asyncio.create_task(stream.aclose())
        await asyncio.sleep(0.01)
        self.assertFalse(closing.done())  # A call in flight may finish, unless closing is cancelled too.
        closing.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await closing
        self.assertTrue(cleaned_up.is_set())
        self.assertEqual(asyncio.all_tasks(), before)
        self.assertEqual(self.delivery.gate(1).streams, set())

    async def test_default_intervals_follow_the_module_constants(self):
        with patch("whaleyeah.tg.drafts.RICH_DRAFT_INTERVAL", 0.3):
            stream = RichDraftStream(self.delivery, chat_id=1, draft_id=2)
        self.assertEqual(stream._interval, 0.3)
        self.assertEqual(stream._typing_interval, drafts.CHAT_ACTION_INTERVAL)


if __name__ == "__main__":
    unittest.main()
