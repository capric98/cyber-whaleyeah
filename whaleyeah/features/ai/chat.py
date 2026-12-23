"""The conversation with an AI service, which is the same for all of them.

An entry of the configuration becomes a command with a service, called provider here, and with conversations of its own.
A reply to an answer continues the conversation behind it, so replies to the same answer are branches. The turn of a user
is kept as ``{"text": ..., "files": [...]}`` with the ids of the files, and an answer as ``{"items": [...]}`` in the
format of the provider.
"""

import asyncio
import itertools
import logging
from collections.abc import Awaitable, Callable, Sequence
from contextlib import aclosing
from dataclasses import asdict
from typing import Annotated

import httpx
from pydantic import BeforeValidator, Field, SecretStr
from telegram import Message
from telegram.constants import MessageLimit

from ...config import ChatIds, CommandName, FeatureSettings, Size
from ...feature import Feature, Services
from ...storage.database import describe
from ...tg.commands import Call, Command
from ...tg.delivery import GIVE_UP_ERRORS, ReplyUndeliverable
from ...tg.drafts import RichDraftStream
from ...tg.media import AttachmentError, File, download, find_file
from ...tg.rich_text import RICH_MESSAGE_MAX_LENGTH, extract_message_text, reply_rich_message
from . import paste
from .provider import Answer, Json, Prompt, Provider, TextDelta, TextSnapshot, service_of
from .store import ConversationStore


logger = logging.getLogger(__name__)

USAGE_HINT_SECONDS = 15

# Answers that stream into the same chat at the same time need different ids, whichever command they belong to.
_draft_ids = itertools.count(1)

# One name or a list of names.
type CommandNames = Annotated[
    tuple[CommandName, ...],
    BeforeValidator(lambda value: value if isinstance(value, list | tuple) else [value]),
    Field(min_length=1),
]


class ChatSettings(FeatureSettings):
    """What can be set for every service."""

    api_key: SecretStr
    model: str | None  # null is passed on: a service may have only one
    command: CommandNames
    memory_size: int = 10  # how many answers can be continued; 0: none
    whitelist_chat: ChatIds = ()  # Their administrators may use the command.
    max_attachment_size: Size = 10 * 2**20

    @property
    def command_names(self) -> tuple[str, ...]:
        return self.command


def chat_feature(
    settings: ChatSettings, services: Services, provider: Provider, close: Callable[[], Awaitable[None]],
) -> Feature:
    chat = _Chat(settings, services, provider)
    return Feature(commands=tuple(Command(name, chat.answer) for name in settings.command_names), close=close)


class _Chat:
    def __init__(self, settings: ChatSettings, services: Services, provider: Provider) -> None:
        self._settings = settings
        self._services = services
        self._delivery = services.delivery
        self._provider = provider
        self._conversations = ConversationStore(
            services.database,
            commands=settings.command_names, service=service_of(provider), size=settings.memory_size,
        )

    async def answer(self, call: Call) -> None:
        if call.edited:
            await self._delivery.reply_text(call.message, "暂不支持更新对话内容！请重新发送更新后的对话内容。")
            return
        if not await self._services.administrators.include(call.message.from_user, self._settings.whitelist_chat):
            return
        target = call.message.reply_to_message or call.message  # what the bot replies to
        if not call.text:
            await self._explain_usage(call, target)
            return
        if not self._delivery.can_answer(target.chat_id):
            return

        turns = [*await self._turns_before(call), self._user_turn(call.text, call.message)]
        try:
            items = await self._translate(turns)
        except AttachmentError as error:
            await self._delivery.reply_text(target, self._services.redact(error))
            return

        if (result := await self._generate(call, target, items)) is None:
            return
        text, answer = result
        try:
            await self._deliver(call, target, text, answer, turns)
        except GIVE_UP_ERRORS as error:
            # Flood control, or the chat cannot be reached: an error report would not help.
            logger.error(f"gave up replying: {error}")
        except Exception as error:
            logger.error(f"/{call.command}: could not deliver the answer: {self._describe(error)}")
            await self._delivery.reply_text(target, self._describe(error))

    def _describe(self, error: Exception) -> str:
        # Some errors, such as time limits, have no text.
        return self._services.redact(error) or type(error).__name__

    async def _explain_usage(self, call: Call, target: Message) -> None:
        bot_name = self._services.bot.name if call.message.caption else ""
        hint = await self._delivery.reply_text(target, f"食用方式：/{call.command}{bot_name} 你好")
        if hint is not None:
            self._services.job_queue.run_once(lambda _: self._delivery.delete(hint), when=USAGE_HINT_SECONDS)

    async def _turns_before(self, call: Call) -> Sequence[Json]:
        """Return the conversation that a command continues, or quote the message to which it replies."""
        if (replied := call.message.reply_to_message) is None:
            return ()
        try:
            if (turns := await self._conversations.load(replied.chat_id, replied.id)) is not None:
                return turns
        except Exception as error:
            logger.warning(f"/{call.command}: could not load a conversation, quoting the message: {describe(error)}")
        turn = self._user_turn(extract_message_text(replied), replied)
        return [turn] if turn["text"] or turn["files"] else ()

    def _user_turn(self, text: str, message: Message) -> Json:
        file = find_file(message, self._provider.attachments)
        return {"text": text, "files": [asdict(file)] if file else []}

    async def _translate(self, turns: Sequence[Json]) -> list[Json]:
        """Write a conversation in the format of the provider. For this, download its files, also those of earlier turns."""
        files = [File(**file) for turn in turns for file in turn.get("files", ())]
        for file in files:
            if file.kind not in self._provider.attachments:
                raise AttachmentError(
                    "当前模型未启用图片输入，请改用文字提问。" if file.kind == "image" else "尚不支持图片以外的文件哦😭"
                )
        attachments = await download(
            files,
            bot=self._services.bot, http=self._services.http, max_size=self._settings.max_attachment_size,
        )

        def items_of(turn: Json) -> Sequence[Json]:
            if "items" in turn:
                return turn["items"]
            contents = [attachments[File(**file)] for file in turn["files"]]
            return self._provider.user_items(Prompt(text=turn["text"], attachments=contents))

        return [*items_of(turn) for turn in turns]

    async def _generate(self, call: Call, target: Message, items: Sequence[Json]) -> tuple[str, Answer | None] | None:
        """Show the answer while it is generated. Return the text to send, and the answer if it is worth remembering.

        Return None, and stop paying for the answer, once it cannot be delivered. The log says why.
        """
        parts: list[str] = []
        drafts = RichDraftStream(
            self._delivery,
            chat_id=target.chat_id,
            draft_id=next(_draft_ids),
            # The message that is replied to does not always name its topic.
            message_thread_id=call.message.message_thread_id,
            send_typing=lambda: call.message.reply_chat_action("typing"),
        )

        async def collect() -> Answer:
            async with aclosing(self._provider.generate(items)) as events:
                async for event in events:
                    # Many may be there at once, for example if a proxy holds them back. Let other tasks run in between.
                    await asyncio.sleep(0)
                    match event:
                        case TextDelta(text):
                            # Joining the whole text for each piece would take quadratic time.
                            parts.append(text)
                            drafts.append(text)
                        case TextSnapshot(text):
                            parts[:] = [text]
                            drafts.update(text)
                        case Answer():
                            return event
            raise RuntimeError("the answer has no end")

        async with drafts:
            try:
                answer = await drafts.guard(collect())
            except ReplyUndeliverable:
                return None
            except Exception as error:
                # The error may repeat the prompt, so only the user gets its text.
                logger.warning(f"/{call.command}: no complete answer because of {type(error).__name__}")
                text, answer = f"{"".join(parts)}\n\n❌ 生成内容时出错:\n{self._describe(error)}", None
            else:
                text = answer.text
                if not text.strip() and not answer.picture:
                    text, answer = "API未返回错误信息，但回复为空。", None
        # Ask only now, because the last draft may still have been on its way.
        return None if drafts.undeliverable else (text.strip(), answer)

    async def _deliver(
        self, call: Call, target: Message, text: str, answer: Answer | None, turns: Sequence[Json],
    ) -> None:
        """Send the text and the picture. A complete answer is remembered as soon as the first message is out."""
        async def remember(message: Message) -> None:
            if answer is None:
                return
            try:
                await self._conversations.save(message.chat_id, message.id, [*turns, {"items": answer.items}])
            except Exception as error:
                # The user has the answer already, and a picture may still follow.
                logger.warning(f"/{call.command}: could not remember an answer: {describe(error)}")

        if text:
            await remember(await self._send_text(target, call.text, text))
        if answer is not None and answer.picture:
            message = await self._delivery.send(target.chat_id, lambda: target.reply_photo(answer.picture))
            if not text:
                await remember(message)

    async def _send_text(self, target: Message, title: str, text: str) -> Message:
        """Send a formatted text, or what replaces it if Telegram rejects it or if it is too long."""
        def send_plain() -> Awaitable[Message]:
            if len(text) <= MessageLimit.MAX_TEXT_LENGTH:
                return target.reply_text(text)
            return target.reply_document(text.encode(), filename="answer.md")

        if len(text) <= RICH_MESSAGE_MAX_LENGTH:
            # The replacement keeps the turn of the formatted text, so replies stay in order. It is never a link:
            # everybody can open those, so only answers that Telegram cannot show get one.
            return await self._delivery.send(
                target.chat_id, lambda: reply_rich_message(target, markdown=text), fallback=send_plain,
            )

        if address := self._services.paste_url:
            try:
                link = await paste.upload(text, title, address=address, http=self._services.http)
            except Exception as error:
                # Its text may contain the link to the answer, or a secret in the address of the service.
                status = f" {error.response.status_code}" if isinstance(error, httpx.HTTPStatusError) else ""
                logger.warning(f"could not upload a long answer, sending a file: {type(error).__name__}{status}")
            else:
                logger.info("uploaded a long answer to the paste service")
                return await self._delivery.send(target.chat_id, lambda: target.reply_text(link))
        return await self._delivery.send(target.chat_id, send_plain)
