"""Run /openai and /gemini with fake answers and a fake web server."""

from functools import partial
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import httpx

from fake_telegram import TOKEN
from whaleyeah.feature import Services
from whaleyeah.plugins.gemini.gemini_bot import GeminiBot
from whaleyeah.plugins.openai_compatible.openaibot_compatible import OpenAICompatibleBot
from whaleyeah.tg.access import Administrators
from whaleyeah.tg.delivery import Delivery


FILE_URL = f"https://api.telegram.org/file/bot{TOKEN}/photos/file_1.jpg"


class GeminiAnswer:
    """The event stream of an Interactions API response."""

    def __init__(self, text):
        self.text = text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *error):
        pass

    async def __aiter__(self):
        yield {"event_type": "step.start", "index": 0, "step": {"type": "model_output"}}
        yield {"event_type": "step.delta", "index": 0, "delta": {"type": "text", "text": self.text}}
        yield {"event_type": "step.stop", "index": 0}
        yield {"event_type": "interaction.completed", "interaction": {"id": "1", "status": "completed"}}


class AIPluginTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.reply_rich = AsyncMock(return_value=SimpleNamespace(id=100, chat_id=10))
        self.respond = lambda request: httpx.Response(404)
        transport = httpx.MockTransport(lambda request: self.respond(request))
        for patcher in [
            patch("httpx.AsyncClient", partial(httpx.AsyncClient, transport=transport)),
            patch("whaleyeah.tg.drafts.send_rich_message_draft", AsyncMock()),
            patch("whaleyeah.tg.drafts._CHAT_CALL_GAP", 0.0),
            patch("whaleyeah.tg.delivery._CHAT_MESSAGE_GAP", 0.0),
            patch("whaleyeah.plugins.openai_compatible.openaibot_compatible.reply_rich_message", self.reply_rich),
            patch("whaleyeah.plugins.gemini.gemini_bot.reply_rich_message", self.reply_rich),
        ]:
            patcher.start()
            self.addCleanup(patcher.stop)

    async def ask(self, command, answer="Hello", *, photo=False, reply_text=None):
        """Send a command, which the model answers with a text or an exception, and return the plain replies."""
        administrators = (SimpleNamespace(user=SimpleNamespace(id=42)),)
        telegram = SimpleNamespace(
            name="@whale", token=TOKEN, get_chat_administrators=AsyncMock(return_value=administrators),
        )
        services = Services(bot=telegram, delivery=Delivery(telegram), administrators=Administrators(telegram))
        config = {"api_key": "test-key", "model": "test-model", "whitelist_chat": [-101]}
        if command == "openai":
            with patch("whaleyeah.plugins.openai_compatible.openaibot_compatible.AsyncOpenAI"):
                bot = OpenAICompatibleBot(config, services)

            async def stream(messages):
                if isinstance(answer, Exception):
                    raise answer
                yield answer

            bot._stream_response_text = stream
        else:
            with patch("whaleyeah.plugins.gemini.gemini_bot.genai.Client"):
                bot = GeminiBot(config, services)
            bot.client.aio.interactions.create = AsyncMock(side_effect=[
                answer if isinstance(answer, Exception) else GeminiAnswer(answer),
            ])

        picture = SimpleNamespace(
            width=10, file_size=10, get_file=AsyncMock(return_value=SimpleNamespace(file_path=FILE_URL)),
        )
        message = SimpleNamespace(
            text=None if photo else f"/{command} hi", caption=f"/{command} hi" if photo else None,
            photo=(picture,) if photo else (), document=None, audio=None,
            id=1, chat_id=10, reply_to_message=None, message_thread_id=None, get_bot=lambda: telegram,
            reply_chat_action=AsyncMock(),
            reply_text=reply_text or AsyncMock(return_value=SimpleNamespace(id=100, chat_id=10)),
        )
        update = SimpleNamespace(
            effective_message=message, edited_message=None, effective_user=SimpleNamespace(id=42),
            update_id=1, get_bot=lambda: telegram,
        )
        await bot.get_callback().callback(update, SimpleNamespace(bot=telegram, job_queue=Mock()))
        return [call.args[0] for call in message.reply_text.await_args_list]
