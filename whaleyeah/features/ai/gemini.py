"""Gemini, through its Interactions API."""

import base64
import logging
from collections.abc import AsyncGenerator, Sequence
from typing import Any

from google import genai
from google.genai import types

from ...feature import Feature, Services
from .chat import ChatSettings, CommandNames, chat_feature
from .interactions import InteractionStream
from .provider import Answer, Json, Prompt, TextSnapshot


logger = logging.getLogger(__name__)

TOOLS = frozenset({"google_search", "url_context", "code_execution", "google_maps"})


class Settings(ChatSettings):
    model: str = "gemini-3.5-flash-lite"
    command: CommandNames = ("gemini",)
    generation_config: dict[str, Any] | None = {}  # passed on
    tools: list[str] = []


async def create(settings: Settings, services: Services) -> Feature:
    client = genai.Client(
        api_key=settings.api_key.get_secret_value(),
        # The time limit, in milliseconds, is that of the SDK for OpenAI. By default there is none.
        http_options=types.HttpOptions(api_version="v1beta", timeout=600_000),
    )
    client.close()  # the synchronous half, which nothing uses
    try:
        client.aio.interactions  # Loading it at the first prompt would stop the event loop.
        return chat_feature(settings, services, _Gemini(client, settings), client.aio.aclose)
    except BaseException:
        await client.aio.aclose()
        raise


class _Gemini:
    format = "gemini"
    attachments = frozenset({"image", "audio", "video", "document"})

    def __init__(self, client: genai.Client, settings: Settings) -> None:
        self.address = client.aio.interactions.sdk_configuration.server_url
        self._client = client
        self._options = {
            "model": settings.model,
            "generation_config": settings.generation_config,
            "tools": [{"type": name} for name in _known_tools(settings.tools)],
        }

    def user_items(self, prompt: Prompt) -> list[Json]:
        texts = [{"type": "text", "text": prompt.text}] if prompt.text else []
        files = [
            {"type": file.kind, "mime_type": file.mime_type, "data": base64.b64encode(file.content).decode()}
            for file in prompt.attachments
        ]
        return [{"type": "user_input", "content": [*texts, *files]}]

    async def generate(self, items: Sequence[Json]) -> AsyncGenerator[TextSnapshot | Answer]:
        answer = InteractionStream()
        # The bot itself remembers the conversation.
        events = await self._client.aio.interactions.create(input=list(items), stream=True, store=False, **self._options)
        async with events:
            async for event in events:
                answer.consume(event)
                yield TextSnapshot(answer.text)
        steps = answer.finish()
        yield Answer(text=answer.text, picture=answer.image_bytes, items=steps)


def _known_tools(names: Sequence[str]) -> list[str]:
    names = [name.strip().lower().removeprefix("tool_") for name in names]
    if unknown := [name for name in names if name not in TOOLS]:
        logger.warning(f"unknown tools for Gemini: {", ".join(unknown)}")
    return [name for name in names if name in TOOLS]
