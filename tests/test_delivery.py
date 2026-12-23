"""Messages to a chat take turns, keep their gaps, and wait for the end of flood control."""

import asyncio
import unittest
from unittest.mock import AsyncMock, patch
import warnings

from telegram.error import Forbidden, RetryAfter

from fake_telegram import flood
from whaleyeah.tg import delivery
from whaleyeah.tg.delivery import (
    ReplyUndeliverable,
    check_flood_control,
    pause_chat,
    retry_after_seconds,
    retry_on_flood,
)


class MessageGapTests(unittest.TestCase):
    def test_group_message_gap_stays_below_twenty_a_minute(self):
        self.assertLess(int(60 / delivery._GROUP_MESSAGE_GAP) + 1, 20 + 1)
        self.assertEqual(delivery._message_gap(42), delivery._CHAT_MESSAGE_GAP)
        for group in (-42, -1001234567890, "@channel"):
            self.assertEqual(delivery._message_gap(group), delivery._GROUP_MESSAGE_GAP)


class FloodRetryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        for patcher in [
            patch("whaleyeah.tg.delivery._CHAT_MESSAGE_GAP", 0.0),
            patch.dict(delivery.chat_gates, clear=True),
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

        with patch.dict(delivery.chat_gates, clear=True):
            slow_reply = asyncio.create_task(retry_on_flood(sender("slow", 0.4, in_flight=0.05), chat_id=1))
            await asyncio.sleep(0)
            fast_reply = asyncio.create_task(retry_on_flood(sender("fast", 0.1), chat_id=1))
            self.assertEqual(await asyncio.gather(slow_reply, fast_reply), ["slow", "fast"])
        slow_flooded_at = attempts["slow"][0] + 0.05
        self.assertGreaterEqual(attempts["fast"][1], slow_flooded_at + 0.4 - 0.01)
        self.assertGreaterEqual(attempts["slow"][1], slow_flooded_at + 0.4 - 0.01)

    async def test_send_waits_for_an_existing_pause_and_gives_up_on_a_long_one(self):
        with patch.dict(delivery.chat_gates, clear=True):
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
        delivery.chat_gates.clear()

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
        delivery.chat_gates.clear()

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
        delivery.chat_gates.clear()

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

        with patch("whaleyeah.tg.delivery._GROUP_MESSAGE_GAP", 0.1):
            await asyncio.gather(*(retry_on_flood(sender(chat), chat_id=chat) for chat in (-5, -5, 5, 5)))
        group, private = sent[-5], sent[5]
        self.assertGreaterEqual(group[1] - group[0], 0.095)
        self.assertLess(private[1] - private[0], 0.05)

    async def test_gates_with_queued_calls_are_not_forgotten(self):
        gate = delivery.chat_gate(1)
        far_future = asyncio.get_running_loop().time() + 100

        async def queue():
            async with gate.turn():
                pass

        async with gate.turn():
            waiter = asyncio.create_task(queue())
            await asyncio.sleep(0)
            delivery._forget_idle_chat_gates(far_future)
            self.assertIs(delivery.chat_gates[1], gate)
        # The lock is free again, but the queued call has not resumed yet.
        self.assertFalse(gate._turn.locked())
        self.assertFalse(waiter.done())
        delivery._forget_idle_chat_gates(far_future)
        self.assertIs(delivery.chat_gates[1], gate)
        await waiter
        delivery._forget_idle_chat_gates(far_future)
        self.assertNotIn(1, delivery.chat_gates)

    async def test_pause_skips_waiters_that_already_gave_up(self):
        loop = asyncio.get_running_loop()
        gate = delivery.chat_gate(1)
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

        with patch.dict(delivery.chat_gates, clear=True):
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
            patch("whaleyeah.tg.delivery._CHAT_MESSAGE_GAP", gap),
            patch.dict(delivery.chat_gates, clear=True),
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


if __name__ == "__main__":
    unittest.main()
