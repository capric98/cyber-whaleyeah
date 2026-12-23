"""Messages to a chat take turns, keep their gaps, and wait for the end of flood control."""

import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
import warnings

from telegram import Message
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, RetryAfter

from fake_clock import InstantLoop
from fake_telegram import GROUP, FakeTelegram, flood, message
from whaleyeah.tg import delivery
from whaleyeah.tg.delivery import Delivery, ReplyUndeliverable, retry_after_seconds


class MessageGapTests(unittest.TestCase):
    def test_group_message_gap_stays_below_twenty_a_minute(self):
        self.assertLess(int(60 / delivery._GROUP_MESSAGE_GAP) + 1, 20 + 1)
        self.assertEqual(delivery._message_gap(42), delivery._CHAT_MESSAGE_GAP)
        for group in (-42, -1001234567890, "@channel"):
            self.assertEqual(delivery._message_gap(group), delivery._GROUP_MESSAGE_GAP)


class FloodRetryTests(unittest.IsolatedAsyncioTestCase):
    loop_factory = InstantLoop

    async def asyncSetUp(self):
        self.enterContext(patch("whaleyeah.tg.delivery._CHAT_MESSAGE_GAP", 0.0))
        self.delivery = Delivery(SimpleNamespace())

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

        self.assertEqual(await self.delivery.send(1, send), "sent")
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

        slow_reply = asyncio.create_task(self.delivery.send(1, sender("slow", 0.4, in_flight=0.05)))
        await asyncio.sleep(0)
        fast_reply = asyncio.create_task(self.delivery.send(1, sender("fast", 0.1)))
        self.assertEqual(await asyncio.gather(slow_reply, fast_reply), ["slow", "fast"])
        slow_flooded_at = attempts["slow"][0] + 0.05
        self.assertGreaterEqual(attempts["fast"][1], slow_flooded_at + 0.4 - 0.01)
        self.assertGreaterEqual(attempts["slow"][1], slow_flooded_at + 0.4 - 0.01)

    async def test_send_waits_for_an_existing_pause_and_gives_up_on_a_long_one(self):
        loop = asyncio.get_running_loop()
        self.delivery.pause(1, flood(0.2))
        paused_at = loop.time()
        sent_at = []

        async def send():
            sent_at.append(loop.time())
            return "sent"

        self.assertTrue(self.delivery.can_answer(1))
        self.assertEqual(await self.delivery.send(1, send), "sent")
        self.assertGreaterEqual(sent_at[0] - paused_at, 0.19)

        self.delivery.pause(1, flood(120))
        with self.assertRaises(RetryAfter):
            await self.delivery.send(1, send)
        with self.assertRaises(RetryAfter):
            self.delivery.check_pause(1)
        self.delivery.check_pause(2)
        with self.assertLogs("whaleyeah.tg.delivery", "ERROR"):
            self.assertFalse(self.delivery.can_answer(1))
        self.assertTrue(self.delivery.can_answer(2))
        self.assertEqual(len(sent_at), 1)

    async def test_long_or_repeated_flood_control_is_raised(self):
        long_wait = AsyncMock(side_effect=flood(120))
        with self.assertRaises(RetryAfter):
            await self.delivery.send(1, long_wait)
        self.assertEqual(long_wait.await_count, 1)

        always = AsyncMock(side_effect=flood(0.01))
        with self.assertRaises(RetryAfter):
            await self.delivery.send(2, always)
        self.assertEqual(always.await_count, 3)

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

        first = asyncio.create_task(self.delivery.send(1, rich, fallback=lambda: plain("first")))
        await rich_started.wait()
        second = asyncio.create_task(self.delivery.send(1, lambda: plain("second")))
        self.assertEqual(await asyncio.gather(first, second), ["first", "second"])
        self.assertEqual(sent, ["first", "second"])

        broken = AsyncMock(side_effect=RuntimeError("network"))
        with self.assertRaisesRegex(RuntimeError, "network"):
            await self.delivery.send(1, broken, fallback=broken)
        self.assertEqual(broken.await_count, 2)

    async def test_replies_queued_before_a_block_are_dropped_and_later_ones_sent(self):
        async def blocked():
            await asyncio.sleep(0.02)
            raise Forbidden("Forbidden: bot was blocked by the user")

        queued = AsyncMock(return_value="queued")
        first = asyncio.create_task(self.delivery.send(1, blocked))
        await asyncio.sleep(0)
        second = asyncio.create_task(self.delivery.send(1, queued))
        with self.assertRaises(Forbidden):
            await first
        with self.assertRaises(ReplyUndeliverable):
            await second
        queued.assert_not_awaited()
        # The user may unblock the bot; a new reply is tried again.
        await asyncio.sleep(0.01)
        self.assertEqual(await self.delivery.send(1, queued), "queued")

    async def test_max_delay_bounds_the_whole_reply(self):
        loop = asyncio.get_running_loop()
        floods = AsyncMock(side_effect=[flood(0.06), flood(0.06), "sent"])
        started = loop.time()
        with patch("whaleyeah.tg.delivery.FLOOD_MAX_DELAY", 0.1), self.assertRaises(RetryAfter):
            await self.delivery.send(1, floods)
        # The second pause would end past the deadline, so the reply gives up then.
        self.assertEqual(floods.await_count, 2)
        self.assertLess(loop.time() - started, 0.1)

        async def slow():
            await asyncio.sleep(0.3)
            return "slow"

        queued = AsyncMock(return_value="queued")
        ahead = asyncio.create_task(self.delivery.send(2, slow))
        await asyncio.sleep(0)
        started = loop.time()
        with patch("whaleyeah.tg.delivery.FLOOD_MAX_DELAY", 0.05), self.assertRaises(RetryAfter):
            await self.delivery.send(2, queued)
        self.assertLess(loop.time() - started, 0.15)
        queued.assert_not_awaited()
        self.assertEqual(await ahead, "slow")

        async def slow_failure():
            await asyncio.sleep(0.1)
            raise RuntimeError("Can't parse entities")

        fallback = AsyncMock(return_value="plain")
        with patch("whaleyeah.tg.delivery.FLOOD_MAX_DELAY", 0.05), self.assertRaises(RetryAfter):
            await self.delivery.send(3, slow_failure, fallback=fallback)
        fallback.assert_not_awaited()

        # Nothing waits for a gap that ends too late.
        with (
            patch("whaleyeah.tg.delivery._CHAT_MESSAGE_GAP", 0.3),
            patch("whaleyeah.tg.delivery.FLOOD_MAX_DELAY", 0.05),
        ):
            await self.delivery.send(4, AsyncMock())
            started = loop.time()
            with self.assertRaises(RetryAfter):
                await self.delivery.send(4, queued)
        self.assertLess(loop.time() - started, 0.2)
        queued.assert_not_awaited()

    async def test_group_replies_keep_the_group_gap(self):
        loop = asyncio.get_running_loop()
        sent = {-5: [], 5: []}

        def sender(chat):
            async def send():
                sent[chat].append(loop.time())
            return send

        with patch("whaleyeah.tg.delivery._GROUP_MESSAGE_GAP", 0.1):
            await asyncio.gather(*(self.delivery.send(chat, sender(chat)) for chat in (-5, -5, 5, 5)))
        group, private = sent[-5], sent[5]
        self.assertGreaterEqual(group[1] - group[0], 0.095)
        self.assertLess(private[1] - private[0], 0.05)

    async def test_gates_with_queued_calls_are_not_forgotten(self):
        gate = self.delivery.gate(1)
        far_future = asyncio.get_running_loop().time() + 100

        async def queue():
            async with gate.turn():
                pass

        async with gate.turn():
            waiter = asyncio.create_task(queue())
            await asyncio.sleep(0)
            self.delivery._forget_idle_gates(far_future)
            self.assertIs(self.delivery._gates[1], gate)
        # The lock is free again, but the queued call has not resumed yet.
        self.assertFalse(gate._turn.locked())
        self.assertFalse(waiter.done())
        self.delivery._forget_idle_gates(far_future)
        self.assertIs(self.delivery._gates[1], gate)
        await waiter
        self.delivery._forget_idle_gates(far_future)
        self.assertNotIn(1, self.delivery._gates)

    async def test_pause_skips_waiters_that_already_gave_up(self):
        loop = asyncio.get_running_loop()
        gate = self.delivery.gate(1)
        with self.assertRaises(TimeoutError):
            async with asyncio.timeout(0) as expired:
                await asyncio.sleep(1)
        # As between a waiter's timeout firing and its cleanup running.
        gate._waiting[expired] = loop.time()
        self.delivery.pause(1, flood(1))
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

        first = asyncio.create_task(self.delivery.send(1, sender("first", [flood(0.1)])))
        await asyncio.sleep(0)
        second = asyncio.create_task(self.delivery.send(1, sender("second", [])))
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
            patch("whaleyeah.tg.delivery._FLOOD_ATTEMPTS", 1),
        ):
            self.delivery.pause(1, flood(0.1))
            paused_at = loop.time()
            replies = []
            for index in range(4):
                replies.append(asyncio.create_task(self.delivery.send(1, sender(index))))
                await asyncio.sleep(0)
            self.assertEqual(await asyncio.gather(*replies), [0, 1, 2, 3])
        self.assertEqual([name for name, _ in sent], [0, 1, 2, 3])
        self.assertGreaterEqual(sent[0][1] - paused_at, 0.1 - 0.01)
        for (_, earlier), (_, later) in zip(sent, sent[1:]):
            self.assertGreaterEqual(later, earlier + gap)

    async def test_reply_that_cannot_arrive_is_logged_and_others_fail(self):
        message = SimpleNamespace(chat_id=1, reply_text=AsyncMock(return_value="reply"))
        self.assertEqual(await self.delivery.reply_text(message, "<b>hi</b>", parse_mode=ParseMode.HTML), "reply")
        message.reply_text.assert_awaited_once_with("<b>hi</b>", parse_mode=ParseMode.HTML)

        for error in [Forbidden("Forbidden: bot was blocked by the user"), flood(120)]:
            message.reply_text.side_effect = error
            with self.subTest(error), self.assertLogs("whaleyeah.tg.delivery", "ERROR"):
                self.assertIsNone(await self.delivery.reply_text(message, "hi"))

        message = SimpleNamespace(chat_id=2, reply_text=AsyncMock(side_effect=BadRequest("Can't parse entities")))
        with self.assertRaises(BadRequest):
            await self.delivery.reply_text(message, "<b>hi", parse_mode=ParseMode.HTML)


class NotificationTests(unittest.IsolatedAsyncioTestCase):
    loop_factory = InstantLoop

    async def asyncSetUp(self):
        self.telegram = FakeTelegram()
        self.delivery = Delivery(await self.telegram.make_bot())

    def notified(self):
        return [sent["chat_id"] for sent in self.telegram.sent("sendMessage")]

    async def test_every_chat_that_can_be_reached_gets_the_text(self):
        self.telegram.errors["sendMessage", 2] = "Bad Request: chat not found"
        with self.assertLogs("whaleyeah.tg.delivery", "WARNING") as logs:
            reached = await self.delivery.notify([1, 2, "@channel"], "<b>news</b>", parse_mode=ParseMode.HTML)
        self.assertEqual(reached, [1, "@channel"])
        self.assertEqual(self.telegram.sent("sendMessage"), [
            {"chat_id": chat, "text": "<b>news</b>", "parse_mode": "HTML"} for chat in [1, 2, "@channel"]
        ])
        [line] = logs.output
        self.assertIn("chat 2", line)
        self.assertNotIn("news", line)

    async def test_a_paused_chat_does_not_delay_the_others(self):
        self.delivery.pause(1, flood(0.2))
        self.delivery.pause(2, flood(120))
        notification = asyncio.create_task(self.delivery.notify([1, 2, 3], "news"))
        await asyncio.sleep(0.05)
        self.assertEqual(self.notified(), [3])
        self.assertEqual(await notification, [1, 3])
        self.assertEqual(self.notified(), [3, 1])


class DeletionTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_deletion_is_only_logged(self):
        telegram = FakeTelegram()
        bot = await telegram.make_bot()
        command = Message.de_json(message("/say news", message_id=7), bot)
        await Delivery(bot).delete(command)
        self.assertEqual(telegram.sent("deleteMessage"), [{"chat_id": GROUP["id"], "message_id": 7}])

        telegram.errors["deleteMessage"] = "Bad Request: message can't be deleted"
        with self.assertLogs("whaleyeah.tg.delivery", "WARNING") as logs:
            await Delivery(bot).delete(command)
        [line] = logs.output
        self.assertRegex(line, rf"chat {GROUP["id"]}: Message can't be deleted")
        self.assertNotIn("news", line)


if __name__ == "__main__":
    unittest.main()
