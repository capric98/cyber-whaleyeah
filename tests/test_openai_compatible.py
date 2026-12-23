"""Run /openai with a fake answer, and see what the chat gets."""

import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from telegram.error import BadRequest, Forbidden, TimedOut

from fake_telegram import flood
from whaleyeah.feature import Services
from whaleyeah.plugins.openai_compatible.openaibot_compatible import OpenAICompatibleBot
from whaleyeah.tg.access import Administrators
from whaleyeah.tg.delivery import Delivery


class OpenAICompatibleCallbackTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        telegram = SimpleNamespace(
            name="@whale", token="123456:secret",
            get_chat_administrators=AsyncMock(return_value=(SimpleNamespace(user=SimpleNamespace(id=42)),)),
        )
        self.delivery = Delivery(telegram)
        with patch("whaleyeah.plugins.openai_compatible.openaibot_compatible.AsyncOpenAI"):
            self.bot = OpenAICompatibleBot(
                {"api_key": "test-key", "model": "test-model", "whitelist_chat": [-101]},
                Services(bot=telegram, delivery=self.delivery, administrators=Administrators(telegram)),
            )
        self.bot._build_message_from_tg_message = AsyncMock(return_value={"role": "user", "content": "hi"})

        async def stream(messages):
            for part in ["Hello", " world"]:
                yield part
                await asyncio.sleep(0.02)

        self.bot._stream_response_text = stream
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
            patch("whaleyeah.tg.drafts.send_rich_message_draft", self.drafts),
            patch("whaleyeah.tg.drafts.RICH_DRAFT_INTERVAL", 0.01),
            patch("whaleyeah.tg.drafts._CHAT_CALL_GAP", 0.0),
            patch("whaleyeah.tg.delivery._CHAT_MESSAGE_GAP", 0.0),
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
        self.delivery.pause(10, flood(120))
        await self.bot.callback(self.update, SimpleNamespace())
        self.bot._build_message_from_tg_message.assert_not_awaited()
        generated.assert_not_awaited()
        self.drafts.assert_not_awaited()
        self.reply.assert_not_awaited()

        self.message.chat_id = 11
        self.message.text = "/openai"
        self.delivery.pause(11, flood(0.1))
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
        self.assertGreater(self.delivery.gate(10).paused_until, asyncio.get_running_loop().time() + 100)


if __name__ == "__main__":
    unittest.main()
