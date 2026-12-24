"""The files in messages."""

import asyncio
import logging
import mimetypes
from collections.abc import Collection
from dataclasses import dataclass
from typing import Literal
from urllib.parse import quote

import httpx
from humanfriendly import format_size
from telegram import Bot, Message


logger = logging.getLogger(__name__)

type Kind = Literal["image", "audio", "video", "document"]

# The bytes of a file that the Bot API server of Telegram lets a bot download. One of the user's own has no limit.
LARGEST_DOWNLOAD = 20 * 2**20
_SERVER_TIMEOUT = 30  # seconds; the server names a file only when it has all of it

# The type of a photo or a thumbnail until it is downloaded, because Telegram does not name it.
_PHOTO = "image/*"
_SIGNATURES = {b"\x89PNG\r\n\x1a\n": "image/png", b"RIFF": "image/webp", b"GIF8": "image/gif"}


@dataclass(frozen=True, slots=True, kw_only=True)
class File:
    """A file in a message. Its id stays valid, so that the bot can download it again."""

    file_id: str
    mime_type: str
    size: int | None = None

    @property
    def kind(self) -> Kind:
        kind = self.mime_type.partition("/")[0]
        return kind if kind in ("image", "audio", "video") else "document"


@dataclass(frozen=True, slots=True, kw_only=True)
class Attachment:
    """The content of a file."""

    kind: Kind
    mime_type: str
    content: bytes


class AttachmentError(Exception):
    """A file cannot be used. The text is for the user."""


def find_file(message: Message, kinds: Collection[Kind]) -> File | None:
    """Return the file in a message, whatever it was sent as. There is never more than one.

    The kinds are those that the receiver takes. They matter only for stickers, which may have a picture instead.
    """
    if message.photo:
        photo = max(message.photo, key=lambda size: size.width)
        return File(file_id=photo.file_id, mime_type=_PHOTO, size=photo.file_size)
    if sticker := message.sticker:
        if sticker.is_animated or (sticker.is_video and "video" not in kinds):
            # An animated sticker has a format of Telegram that no service can read.
            picture = sticker.thumbnail
            return File(file_id=picture.file_id, mime_type=_PHOTO, size=picture.file_size) if picture else None
        mime_type = "video/webm" if sticker.is_video else "image/webp"
        return File(file_id=sticker.file_id, mime_type=mime_type, size=sticker.file_size)
    # An animation is also there as a document.
    for file, usual_type in [
        (message.document, "application/octet-stream"), (message.audio, "audio/mpeg"), (message.video, "video/mp4"),
        (message.voice, "audio/ogg"), (message.video_note, "video/mp4"),
    ]:
        if file:
            mime_type = (
                getattr(file, "mime_type", None) or mimetypes.guess_type(getattr(file, "file_name", None) or "")[0]
                or usual_type
            )
            return File(file_id=file.file_id, mime_type=mime_type, size=file.file_size)
    return None


async def download(
    files: Collection[File], *, bot: Bot, http: httpx.AsyncClient, max_size: int,
) -> dict[File, Attachment]:
    """Download files at the same time. If one of them cannot be used, raise an ``AttachmentError``."""
    def check_size(size: int | None) -> None:
        if size and size > max_size:
            raise AttachmentError(f"附件超出 {format_size(max_size, binary=True)} 大小限制！")

    async def content_of(file: File) -> Attachment:
        try:
            path, content = await fetch(file.file_id, bot=bot, http=http, max_size=max_size)
        except Exception as error:
            problem = AttachmentError(f"failed to download attachment: {str(error) or type(error).__name__}")
            logger.warning(problem)
            raise problem from error
        check_size(len(content))
        mime_type = _photo_type(path, content) if file.mime_type == _PHOTO else file.mime_type
        return Attachment(kind=file.kind, mime_type=mime_type, content=content)

    for file in files:
        check_size(file.size)  # first of all, before anything is downloaded
    try:
        async with asyncio.TaskGroup() as group:
            downloads = {file: group.create_task(content_of(file)) for file in set(files)}
    except* AttachmentError as errors:
        problem = errors.exceptions[0]
    else:
        return {file: task.result() for file, task in downloads.items()}
    raise problem


async def fetch(file_id: str, *, bot: Bot, http: httpx.AsyncClient, max_size: int) -> tuple[str, bytes]:
    """Return the address or path of a file, which contains the token of the bot, and the content.

    The caller has to check the size. Of a file that is larger than ``max_size``, there may be only one byte too many.
    """
    path = (await bot.get_file(file_id, read_timeout=_SERVER_TIMEOUT)).file_path
    if path.startswith("/"):  # The user's own Bot API server shares a directory with the bot, and does not send files.
        return path, await asyncio.to_thread(_read, path, max_size + 1)
    # Telegram does not encode the name of the file, in which "%" and "#" would have another meaning for httpx.
    response = await http.get(quote(path, safe=":/"), follow_redirects=True, timeout=10)
    response.raise_for_status()
    return path, response.content


def _read(path: str, size: int) -> bytes:
    with open(path, "rb") as file:
        return file.read(size)


def _photo_type(path: str, content: bytes) -> str:
    if mime_type := mimetypes.guess_type(path)[0]:
        return mime_type
    return next((mime_type for start, mime_type in _SIGNATURES.items() if content.startswith(start)), "image/jpeg")
