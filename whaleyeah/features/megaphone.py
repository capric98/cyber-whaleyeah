"""Turns commands such as /拍 into a line about their sender.

If Alice replies to Bob with "/拍 一下", the bot replaces that with "Alice 拍 Bob 一下".
"""

from html import escape

from telegram import (
    Chat, Message, MessageOriginChannel, MessageOriginChat, MessageOriginHiddenUser, MessageOriginUser, User,
)
from telegram.constants import ParseMode

from ..config import FeatureSettings
from ..feature import Feature, Services
from ..tg.commands import NON_ASCII, Call, Command


# Whom a line can be about. Of some people, Telegram tells only the name.
type Person = User | Chat | str


class Settings(FeatureSettings):
    @property
    def command_names(self) -> tuple[NON_ASCII]:
        return (NON_ASCII,)


async def create(settings: Settings, services: Services) -> Feature:
    async def announce(call: Call) -> None:
        message = call.message
        match sender := _author(message):
            case None | User(is_bot=True):
                return
        words = [_as_html(sender), escape(call.command)]
        other = _addressee(message)
        if other is not None and other != sender:
            words.append(_as_html(other))
        elif call.text:
            words.append("自己")
        words.append(escape(call.text))

        line = " ".join(filter(None, words))
        # Keep the command until its line is there, so that no text gets lost.
        if await services.delivery.notify([message.chat_id], line, parse_mode=ParseMode.HTML):
            await services.delivery.delete(message)

    return Feature(commands=(Command(NON_ASCII, announce),))


def _author(message: Message) -> User | Chat | None:
    # Who writes as a chat, such as an anonymous administrator, has a placeholder as user.
    return message.sender_chat or message.from_user


def _addressee(message: Message) -> Person | None:
    """Return who wrote the message replied to."""
    if message.reply_to_message:
        return _author(message.reply_to_message)
    if message.external_reply:  # to a message in another chat
        match message.external_reply.origin:
            case MessageOriginUser(sender_user=user):
                return user
            case MessageOriginHiddenUser(sender_user_name=name):
                return name
            case MessageOriginChat(sender_chat=chat) | MessageOriginChannel(chat=chat):
                return chat
    return None


def _as_html(person: Person) -> str:
    match person:
        case User():
            return person.mention_html(person.full_name or str(person.id))
        case Chat():  # A link needs the id of a user.
            return escape(person.effective_name or "")
        case name:
            return escape(name)
