"""OpenAI, and the many services that imitate its Chat Completions or its Responses API."""

import base64
import json
import logging
from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator, Sequence
from contextlib import aclosing
from typing import Annotated, Any

import httpx2
from openai import AsyncOpenAI
from pydantic import AliasChoices, BeforeValidator, Field

from ...feature import Feature, Services
from ...tg.media import Attachment
from .chat import ChatSettings, CommandNames, chat_feature
from .provider import Answer, Json, Prompt, TextDelta


logger = logging.getLogger(__name__)


# null means off.
type Switch = Annotated[bool, BeforeValidator(lambda value: value or False)]


class Settings(ChatSettings):
    command: CommandNames = ("openai",)
    endpoint: Annotated[str | None, Field(validation_alias=AliasChoices("endpoint", "base_url"))] = None
    api_type: Annotated[str | None, Field(validation_alias=AliasChoices("api_type", "message_format"))] = None
    use_responses_api: bool | None = None  # counts if there is no api_type
    create_params: dict[str, Any] = {}  # passed on
    stream: Switch = True
    enable_vision: Annotated[
        Switch, Field(validation_alias=AliasChoices("enable_vision", "multimodal", "support_vision")),
    ] = True


async def create(settings: Settings, services: Services) -> Feature:
    provider = _provider_for(settings)
    await _warm_up(settings, provider)
    client = AsyncOpenAI(api_key=settings.api_key.get_secret_value(), base_url=settings.endpoint or None)
    try:
        return chat_feature(settings, services, provider(client, settings), client.close)
    except BaseException:
        await client.close()
        raise


def _provider_for(settings: Settings) -> type[_OpenAI]:
    match (settings.api_type or "").lower():
        case "chat" | "chat_completion" | "chat_completions" | "chat-completions":
            return _ChatCompletions
        case "responses" | "response" | "new":
            return _Responses
        case "":
            pass
        case unknown:
            logger.warning(f"/{settings.command[0]}: there is no api_type {unknown!r}, only chat and responses")
    return _ChatCompletions if settings.use_responses_api is False else _Responses


async def _warm_up(settings: Settings, provider: type[_OpenAI]) -> None:
    """Let the SDK answer once without a service, before the bot receives updates.

    It loads modules and builds types for its first answer, which would stop the event loop for up to 0.3 s during
    somebody's first prompt. The transport takes the place of the network.
    """
    message = {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "", "annotations": []}]}
    response = {"output": [message]}
    choice = {"index": 0, "message": {"content": ""}, "delta": {"content": ""}}
    answer = {"type": "response.completed", "response": response, **response, "choices": [choice]}  # in every format

    def serve(_: httpx2.Request) -> httpx2.Response:
        if settings.stream:
            return httpx2.Response(200, text=f"data: {json.dumps(answer)}\n\n")
        return httpx2.Response(200, json=answer)

    async with AsyncOpenAI(
        api_key="none", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(serve)),
    ) as client:
        async with aclosing(provider(client, settings).generate([])) as events:
            async for _ in events:
                pass


class _OpenAI(ABC):
    """What both formats have in common."""

    format: str

    def __init__(self, client: AsyncOpenAI, settings: Settings) -> None:
        self.attachments = frozenset({"image"} if settings.enable_vision else ())
        # The query as the SDK sends it, but sorted, because another order means the same.
        query = dict(sorted((settings.create_params.get("extra_query") or {}).items()))
        self.address = str(client.base_url.copy_merge_params(client.qs.stringify(query)))
        self._client = client
        self._options = {
            "model": settings.model,
            **{name: value for name, value in settings.create_params.items() if name != "stream"},
        }
        self._stream = settings.stream

    @abstractmethod
    def user_items(self, prompt: Prompt) -> list[Json]:
        """See ``Provider``."""

    @abstractmethod
    def _texts(self, items: list[Json]) -> AsyncGenerator[str | None]:
        """Yield the pieces of the answer, and None for other events, such as thoughts."""

    async def generate(self, items: Sequence[Json]) -> AsyncGenerator[TextDelta | Answer]:
        parts = []
        async with aclosing(self._texts(list(items))) as texts:
            async for text in texts:
                text = text or ""
                if not isinstance(text, str):
                    raise TypeError(f"unexpected response content: {type(text).__name__}")
                parts.append(text)
                yield TextDelta(text)
        text = "".join(parts).strip()
        yield Answer(text=text, items=[{"role": "assistant", "content": text}])


class _ChatCompletions(_OpenAI):
    format = "openai-chat"

    def user_items(self, prompt: Prompt) -> list[Json]:
        if not prompt.attachments:
            return [{"role": "user", "content": prompt.text}]  # Some services know nothing else.
        texts = [{"type": "text", "text": prompt.text}] if prompt.text else []
        images = [{"type": "image_url", "image_url": {"url": _data_url(file)}} for file in prompt.attachments]
        return [{"role": "user", "content": [*texts, *images]}]

    async def _texts(self, items: list[Json]) -> AsyncGenerator[str | None]:
        if not self._stream:
            completion = await self._client.chat.completions.create(messages=items, **self._options)
            if error := getattr(completion, "error", None):  # Some services report it with the status 200.
                raise RuntimeError(_reason(error))
            for choice in (completion.choices or [])[:1]:
                yield choice.message.content
            return
        async with await self._client.chat.completions.create(messages=items, stream=True, **self._options) as chunks:
            async for chunk in chunks:
                for choice in (chunk.choices or [])[:1]:  # The last chunk often has none.
                    yield choice.delta.content


class _Responses(_OpenAI):
    format = "openai-responses"

    def user_items(self, prompt: Prompt) -> list[Json]:
        texts = [{"type": "input_text", "text": prompt.text}] if prompt.text else []
        images = [{"type": "input_image", "image_url": _data_url(file)} for file in prompt.attachments]
        return [{"role": "user", "content": [*texts, *images]}]

    async def _texts(self, items: list[Json]) -> AsyncGenerator[str | None]:
        if not self._stream:
            response = await self._client.responses.create(input=items, **self._options)
            if response.status == "failed" or response.error:
                raise RuntimeError(_reason(response.error))
            yield response.output_text
            return
        async with await self._client.responses.create(input=items, stream=True, **self._options) as events:
            async for event in events:
                match getattr(event, "type", None):
                    case "response.output_text.delta":
                        yield event.delta
                    case "error":
                        raise RuntimeError(_reason(event))
                    case "response.failed":
                        raise RuntimeError(_reason(event.response.error))
                    case _:
                        yield None
        # Imitations may leave out "response.completed", so its absence is no error.


def _data_url(file: Attachment) -> str:
    return f"data:{file.mime_type};base64,{base64.b64encode(file.content).decode()}"


def _reason(error: object) -> str:
    match error:
        case str(text) | {"message": str(text)} | object(message=str(text)) if text:
            return text
    return "OpenAI streaming error"
