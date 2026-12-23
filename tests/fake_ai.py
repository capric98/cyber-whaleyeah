"""The whole bot with fake AI services, which answer the HTTP requests of the real SDKs."""

import asyncio
import base64
from collections.abc import Awaitable, Callable, Sequence
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
import json
import re
from typing import Any
from unittest.mock import patch

import httpx
import httpx2
from psycopg import OperationalError

from fake_bot import BotTestCase
from fake_conversations import FakeConversations
from fake_telegram import BOT, GROUP, TOKEN, message
from whaleyeah.tg import drafts


JPEG = b"\xff\xd8\xff a photo"
PNG = b"\x89PNG\r\n\x1a\n a picture"
KEY = "sk-test-1234567890"

# A photo and a picture that was sent as a document, as Telegram describes them in a message.
PHOTO = {"photo": [
    {"file_id": "small.jpg", "file_unique_id": "1", "width": 90, "height": 90},
    {"file_id": "photo.jpg", "file_unique_id": "2", "width": 800, "height": 800},
]}
PICTURE = {"document": {"file_id": "picture.png", "file_unique_id": "3", "file_name": "picture.png", "mime_type": "image/png"}}


async def soon() -> None:
    """Let other tasks run, as the pauses of a real stream do."""
    await asyncio.sleep(0.002)


@dataclass(kw_only=True)
class Reply:
    """What a service answers, whatever its format is."""

    parts: Sequence[str] = ("Hello", " world")
    picture: bytes | None = None  # only Gemini sends any
    error: str | None = None  # breaks the answer off after its parts, or replaces it if there is a status
    status: int = 200
    pause: Callable[[], Awaitable[None]] = soon  # what happens after each part


@dataclass
class Service:
    """A fake AI service. It answers with ``replies``, one after the other, and then with "Hello world"."""

    options: dict[str, Any]  # its entry in the configuration
    host: str
    streams: bool = True
    requests: list[httpx2.Request] = field(default_factory=list)
    replies: list[Reply | httpx2.Response | Exception] = field(default_factory=list)
    open_streams: int = 0

    async def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        reply = self.replies.pop(0) if self.replies else Reply()
        match reply:
            case Exception():
                raise reply
            case httpx2.Response():
                return reply
            case Reply(status=200) if self.streams:
                return self.stream(*self.events(reply), pause=reply.pause)
            case Reply(status=200):
                await reply.pause()
                return httpx2.Response(200, json=self.whole(reply))
        return httpx2.Response(reply.status, json={"error": {"message": reply.error, "code": reply.status}})

    def stream(self, beginning=(), parts=(), end=(), *, pause=soon, done=True) -> httpx2.Response:
        """Answer with these events, pausing after each part, and count the stream as open until the bot closes it."""
        service = self
        service.open_streams += 1

        async def content():
            for event in beginning:
                yield service.encode(event)
            for event in parts:
                yield service.encode(event)
                await pause()
            for event in end:
                yield service.encode(event)
            if done:
                yield b"data: [DONE]\n\n"

        class Body(httpx2.AsyncByteStream):
            def __init__(self):
                self.content = content()

            def __aiter__(self):
                return self.content

            async def aclose(self):
                service.open_streams -= 1

        return httpx2.Response(200, headers={"Content-Type": "text/event-stream"}, stream=Body())

    @property
    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(request.content) for request in self.requests]

    # What each format adds

    def encode(self, event: dict[str, Any]) -> bytes:
        return f"data: {json.dumps(event)}\n\n".encode()

    def events(self, reply: Reply) -> tuple[list[dict[str, Any]], ...]:
        """Return the events before the parts of the answer, those with the parts, and those after them."""
        raise NotImplementedError

    def whole(self, reply: Reply) -> dict[str, Any]:
        raise NotImplementedError

    def turns(self) -> list[tuple[str, ...]]:
        """Return the conversation in the last request: for each turn who said it, the text, and "type content" of each file."""
        raise NotImplementedError


class ChatCompletions(Service):
    def events(self, reply):
        def chunk(**choice):
            choices = [{"index": 0, "finish_reason": None, **choice}] if choice else []
            return {"id": "1", "object": "chat.completion.chunk", "created": 1, "model": "m", "choices": choices}

        error = {"error": {"message": reply.error, "code": 500}}
        return (
            [chunk(delta={"role": "assistant", "content": ""})],
            [chunk(delta={"content": part}) for part in reply.parts],
            [error] if reply.error else [chunk(delta={}, finish_reason="stop"), chunk()],
        )

    def whole(self, reply):
        return {"id": "1", "object": "chat.completion", "created": 1, "model": "m", "choices": [
            {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "".join(reply.parts)}},
        ]}

    def turns(self):
        return [_openai_turn(item, lambda part: part["image_url"]["url"]) for item in self.bodies[-1]["messages"]]


class Responses(Service):
    def encode(self, event):
        return f"event: {event["type"]}\n".encode() + super().encode(event)

    def events(self, reply):
        begun = self.whole(reply) | {"status": "in_progress", "output": []}
        place = {"item_id": "msg_1", "output_index": 0, "content_index": 0, "sequence_number": 1}
        error = {"type": "error", "code": "server_error", "message": reply.error, "param": None, "sequence_number": 2}
        return (
            [{"type": "response.created", "response": begun, "sequence_number": 0}],
            [{"type": "response.output_text.delta", "delta": part, **place} for part in reply.parts],
            [error] if reply.error else
            [{"type": "response.completed", "response": self.whole(reply), "sequence_number": 2}],
        )

    def whole(self, reply):
        content = [{"type": "output_text", "text": "".join(reply.parts), "annotations": []}]
        return {"id": "resp_1", "object": "response", "created_at": 1, "model": "m", "status": "completed", "output": [
            {"type": "message", "id": "msg_1", "role": "assistant", "status": "completed", "content": content},
        ]}

    def turns(self):
        return [_openai_turn(item, lambda part: part["image_url"]) for item in self.bodies[-1]["input"]]


def _openai_turn(item, address_of):
    if isinstance(item["content"], str):
        return item["role"], item["content"]
    texts = [part["text"] for part in item["content"] if part["type"] in ("text", "input_text")]
    files = []
    for part in item["content"]:
        if part["type"] in ("image_url", "input_image"):
            mime_type, content = re.fullmatch(r"data:([^;]*);base64,(.*)", address_of(part)).groups()
            files.append(f"{mime_type} {base64.b64decode(content)}")
    return item["role"], "".join(texts), *files


class Gemini(Service):
    def encode(self, event):
        return f"event: {event["event_type"]}\n".encode() + super().encode(event)

    def events(self, reply):
        deltas = [{"type": "text", "text": part} for part in reply.parts]
        if reply.picture is not None:
            deltas.append({"type": "image", "mime_type": "image/png", "data": base64.b64encode(reply.picture).decode()})
        beginning = [
            {"event_type": "step.start", "index": 0, "step": {"type": "thought"}},
            {"event_type": "step.delta", "index": 0, "delta": {"type": "thought_signature", "signature": "YWJj"}},
            {"event_type": "step.stop", "index": 0},
            {"event_type": "step.start", "index": 1, "step": {"type": "model_output"}},
        ]
        end = [
            {"event_type": "step.stop", "index": 1},
            {"event_type": "interaction.completed", "interaction": {"id": "1", "status": "completed"}},
        ]
        if reply.error:
            end = [{"event_type": "error", "error": {"code": "x", "message": reply.error}}]
        return beginning, [{"event_type": "step.delta", "index": 1, "delta": delta} for delta in deltas], end

    def turns(self):
        turns = []
        for item in self.bodies[-1]["input"]:
            content = item.get("content", [])
            files = [f"{part["mime_type"]} {base64.b64decode(part["data"])}" for part in content if part["type"] != "text"]
            if item["type"] in ("user_input", "model_output"):
                who = "user" if item["type"] == "user_input" else "assistant"
                turns.append((who, "".join(part["text"] for part in content if part["type"] == "text"), *files))
        return turns


def make_services() -> dict[str, Service]:
    """Return a service of every format, by the name of its command."""
    def openai(host, **options):
        return {
            "__module_name__": "openai_compatible", "api_key": KEY, "model": "test-model", "whitelist_chat": [GROUP["id"]],
            "endpoint": f"https://{host}/v1", **options,
        }

    return {
        "chat": ChatCompletions(openai("chat.example", api_type="chat"), "chat.example"),
        "chat_whole": ChatCompletions(openai("chat-whole.example", api_type="chat", stream=False), "chat-whole.example", False),
        "responses": Responses(openai("responses.example"), "responses.example"),
        "responses_whole": Responses(openai("responses-whole.example", stream=False), "responses-whole.example", False),
        "gemini": Gemini({
            "__module_name__": "gemini", "api_key": KEY, "whitelist_chat": [GROUP["id"]],
        }, "generativelanguage.googleapis.com"),
    }


class Turns:
    """Counts how often another task runs."""

    def __init__(self):
        self.count = 0
        self.noted = []

    async def run(self):
        while True:
            self.count += 1
            await asyncio.sleep(0)

    async def note(self):
        """Note the count. Unlike a real pause, this does not let other tasks run."""
        self.noted.append(self.count)


class AITestCase(BotTestCase):
    """Run the bot with one command for each format."""

    def setUp(self):
        super().setUp()
        self.services = make_services()
        self.websites |= {service.host: service for service in self.services.values()}
        self.websites["api.telegram.org"] = self.serve_file
        self.telegram.files = {"photo.jpg": JPEG, "picture.png": PNG}
        self.delivered = []  # the messages that the bot sent, as Telegram describes them
        for method in ["sendMessage", "sendRichMessage", "sendPhoto", "sendDocument"]:
            self.telegram.results[method] = self.deliver
        self.enterContext(patch.object(drafts, "RICH_DRAFT_INTERVAL", 0.0))
        self.enterContext(patch.object(drafts, "_CHAT_CALL_GAP", 0.0))

    def serve_file(self, request):
        path = request.url.path.removeprefix(f"/file/bot{TOKEN}/")
        return httpx.Response(200, content=self.telegram.files[path]) if path in self.telegram.files else httpx.Response(404)

    def deliver(self, parameters):
        chat = next(chat for chat in [GROUP, {"id": parameters["chat_id"], "type": "private"}] if chat["id"] == parameters["chat_id"])
        fields = {key: parameters[key] for key in ["text", "message_thread_id"] if key in parameters}
        if rich_message := parameters.get("rich_message"):
            fields["rich_message"] = {"blocks": [{"type": "paragraph", "text": rich_message["markdown"]}]}
        self.delivered.append(message(chat=chat, sender=BOT, **fields))
        return self.delivered[-1]

    async def start(self, **options):
        """Start the bot with a command for each service. The options are added to every entry."""
        await self.start_bot(plugins={name: service.options | options for name, service in self.services.items()})

    @contextmanager
    def without_database(self):
        """The database is away while the block runs. The tests in integration/ replace this."""
        error = OperationalError("the connection is closed")
        with patch.object(FakeConversations, "load", side_effect=error), patch.object(FakeConversations, "save", side_effect=error):
            yield

    async def ask(self, text=None, **fields):
        """Let the bot handle a message, and return what the chat gets: texts, and files as (name, content, type)."""
        await self.receive("message", message(text, **fields))
        return self.answers()

    @asynccontextmanager
    async def turns_of_another_task(self):
        turns = Turns()
        task = asyncio.create_task(turns.run())
        try:
            yield turns
        finally:
            task.cancel()

    def expect_error(self, pattern):
        """An [ERROR] in the log fails a test, unless the test expects it."""
        self.assertRegex(self.log.getvalue(), rf"\[ERROR\][^\n]*{pattern}")
        self.log.seek(0)
        self.log.truncate()

    def answers(self):
        contents = {
            "sendMessage": lambda parameters: parameters["text"],
            "sendRichMessage": lambda parameters: parameters["rich_message"]["markdown"],
            "sendPhoto": lambda parameters: parameters["photo"],
            "sendDocument": lambda parameters: parameters["document"],
        }
        return [contents[method](parameters) for method, parameters in self.telegram.calls if method in contents]
