"""/saucenao: finds the source of a picture."""

import logging
from collections.abc import Iterable
from html import escape
from pathlib import PurePosixPath

from pydantic import SecretStr
from telegram import Document, LinkPreviewOptions, Message, PhotoSize
from telegram.constants import ParseMode

from ...config import CommandName, FeatureSettings
from ...feature import Feature, Services
from ...tg.commands import Call, Command
from ...tg.media import LARGEST_DOWNLOAD, fetch
from .client import Match, find_matches


logger = logging.getLogger(__name__)

_SHOWN_MATCHES = 3


class Settings(FeatureSettings):
    command: CommandName = "saucenao"
    api_key: SecretStr | None  # None: search without an account. This has to be said, so it has no default.


async def create(settings: Settings, services: Services) -> Feature:
    async def find_source(call: Call) -> None:
        message = call.message.reply_to_message or call.message
        if (picture := _picture(message)) is None:
            await services.delivery.reply_text(call.message, "没有发现图片文件哦🤨")
            return
        if message is not call.message:
            await services.delivery.delete(call.message)

        try:
            if matches := await search(picture):
                await services.delivery.reply_text(
                    message, _as_html(matches[:_SHOWN_MATCHES]), parse_mode=ParseMode.HTML,
                    link_preview_options=LinkPreviewOptions(is_disabled=True),
                )
            else:
                await services.delivery.reply_text(message, "没有找到相似的图片哦😢")
        except Exception as error:  # also if Telegram does not accept the answer
            logger.warning(f"could not find the source of a picture: {type(error).__name__}: {error}")
            await services.delivery.reply_text(message, "服务器返回错误，请稍后再试")

    async def search(picture: PhotoSize | Document) -> list[Match]:
        # Anybody may send a file of any size, and only the Bot API server of Telegram would refuse it.
        too_big = ValueError("the file is too big")
        if (picture.file_size or 0) > LARGEST_DOWNLOAD:
            raise too_big
        path, content = await fetch(picture.file_id, bot=services.bot, http=services.http, max_size=LARGEST_DOWNLOAD)
        if len(content) > LARGEST_DOWNLOAD:
            raise too_big
        # Send the picture itself, because its address contains the token of the bot. The name that the user gave it stays
        # private; only the suffix matters, which tells the type.
        name = f"image{PurePosixPath(path).suffix}"
        api_key = settings.api_key and settings.api_key.get_secret_value()
        return await find_matches(services.http, api_key, name, content)

    return Feature(commands=(Command(settings.command, find_source),))


def _picture(message: Message) -> PhotoSize | Document | None:
    # Telegram offers a photo in several sizes.
    return max(message.photo, key=lambda size: size.width, default=None) or message.document


def _as_html(matches: Iterable[Match]) -> str:
    lines = []
    for number, match in enumerate(matches, start=1):
        source = escape(match.database)
        if match.address:
            source = f'<a href="{escape(match.address)}">{source}</a>'
        author = f"{escape(match.author)}: " if match.author else ""
        lines.append(f"{number}. {author}{source}")
    return "\n".join(lines)
