"""Which messages are commands for this bot, and who answers them."""

from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import Any

from telegram import Message, MessageEntity, Update
from telegram.ext import BaseHandler


# Stands for every name with other than ASCII characters, such as /拍.
NON_ASCII = sentinel("NON_ASCII")


@dataclass(frozen=True, slots=True, kw_only=True)
class Call:
    """A message that starts with a command."""

    message: Message
    edited: bool  # Telegram sends a message again after an edit.
    command: str  # as it was typed, but without the slash and the name of the bot
    text: str  # what follows, without surrounding space


@dataclass(frozen=True, slots=True)
class Command:
    """The name of a command, in lower case, and the function that answers it."""

    name: str | NON_ASCII
    answer: Callable[[Call], Awaitable[None]]


class CommandRule:
    """Tells which messages are commands that this bot answers.

    Telegram marks a command. The mark has to be at the very start of a text or a caption. Capitals do not matter, and
    a name behind an @ has to be that of this bot.

    A caption does not count if the message was forwarded or comes from an inline bot: who sent it gave no command.
    A text does, because the results of the search insert commands.

    Telegram does not mark names with other than ASCII characters. They end at the first space, and count in texts
    only, not in messages that were forwarded or come from an inline bot.
    """

    def __init__(self, names: Iterable[str | NON_ASCII], bot_name: str | None) -> None:
        """Without the name of the bot, commands for any bot count."""
        self._names = frozenset(names)
        self._bot_name = bot_name

    def find(self, update: Update) -> Call | None:
        """Return the command in a new or edited message. Posts in channels and business messages are not for the bot."""
        message = update.message or update.edited_message
        if message is None:
            return None
        copied = message.via_bot is not None or message.forward_origin is not None
        if copied and message.text is None:
            return None
        text = message.text or message.caption or ""
        marked = next((
            text[:entity.length] for entity in message.entities or message.caption_entities
            if entity.type == MessageEntity.BOT_COMMAND and entity.offset == 0
        ), "")
        if (found := self.match(text, marked, only_marked=message.text is None or copied)) is None:
            return None
        command, rest = found
        return Call(message=message, edited=message is update.edited_message, command=command, text=rest)

    def match(self, text: str, marked: str, *, only_marked: bool) -> tuple[str, str] | None:
        """Return a command as it was typed, and what follows, if this bot answers it.

        ``marked`` is what Telegram marks as a command at the very start of the text. Unlike ``find``, this also works
        for messages from an export. Leave out captions that were forwarded or come from an inline bot.
        """
        if marked:
            command, _, bot_name = marked.removeprefix("/").partition("@")
            rest = text.removeprefix(marked)
            if bot_name and self._bot_name and bot_name.lower() != self._bot_name.lower():
                return None
        else:
            word, _, rest = text.strip().partition(" ")
            if only_marked or not word.startswith("/") or word.isascii():
                return None
            command = word.removeprefix("/")
        return (command, rest.strip()) if _name(command) in self._names else None


class CommandHandler(BaseHandler[Update, Any, None]):
    """Hands a message that starts with one of the commands, be it a text or a caption, to the function behind it."""

    def __init__(self, commands: Iterable[Command], bot_name: str) -> None:
        super().__init__(self.handle_update)
        self._answers = {command.name: command.answer for command in commands}
        self._rule = CommandRule(self._answers, bot_name)

    def check_update(self, update: object) -> Call | None:
        return self._rule.find(update) if isinstance(update, Update) else None

    async def handle_update(self, update: Update, application: Any, check_result: Call, context: Any) -> None:
        await self._answers[_name(check_result.command)](check_result)


def _name(command: str) -> str | NON_ASCII:
    return command.lower() if command.isascii() else NON_ASCII
