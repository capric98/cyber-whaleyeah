"""The files in messages."""

import asyncio
import logging
import mimetypes
from collections.abc import Collection
from dataclasses import dataclass
from typing import Literal, Set
import httpx
from telegram import Bot, Message
from humanfriendly import format_size
from whaleyeah.tg.rich_text import extract_message_text


logger = logging.getLogger(__name__)


type Kind = Literal["image", "audio", "video", "document"]

# The type of a photo until it is downloaded, because Telegram does not name it.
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


def find_file(message: Message) -> File | None:
    """Return the file in a message, whatever it was sent as. There is never more than one."""
    if message.photo:
        photo = max(message.photo, key=lambda size: size.width)
        return File(file_id=photo.file_id, mime_type=_PHOTO, size=photo.file_size)
    if sticker := message.sticker:
        mime_type = "video/webm" if sticker.is_video else "application/x-tgsticker" if sticker.is_animated else "image/webp"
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
            path = (await bot.get_file(file.file_id)).file_path
            response = await http.get(path, follow_redirects=True, timeout=10)
            response.raise_for_status()
        except Exception as error:
            problem = AttachmentError(f"failed to download attachment: {str(error) or type(error).__name__}")
            logger.warning(problem)
            raise problem from error
        check_size(len(response.content))
        mime_type = _photo_type(path, response.content) if file.mime_type == _PHOTO else file.mime_type
        return Attachment(kind=file.kind, mime_type=mime_type, content=response.content)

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


def _photo_type(path: str, content: bytes) -> str:
    if mime_type := mimetypes.guess_type(path)[0]:
        return mime_type
    return next((mime_type for start, mime_type in _SIGNATURES.items() if content.startswith(start)), "image/jpeg")


# What follows serves the plugin for OpenAI until it becomes a feature.

@dataclass
class ExtractedAttachment:
    type: Literal["photo", "audio", "document"]
    mime_type: str
    file_name: str
    bytes: bytes


@dataclass
class ExtractedMessage:
    text: str
    attachments: list[ExtractedAttachment]


class AttachmentTooLargeError(Exception):
    pass


class AttachmentDownloadError(Exception):
    pass


async def get_url_bytes(url: str, timeout: float = 10.0) -> bytes:
    async with httpx.AsyncClient() as client:
        response = await client.get(url, follow_redirects=True, timeout=timeout)
        response.raise_for_status()
        return response.content


def strip_bot_command(text: str, command: str, bot_name: str) -> str:
    return text.removeprefix(f"/{command}").removeprefix(bot_name).strip()


async def extract_media(
    message: Message,
    max_attach_size: int,
    allowed_types: Set[str],
    is_command: bool = False,
    command: str = "",
) -> ExtractedMessage:
    """
    Extracts text and specified attachments from a Telegram message.
    Raises AttachmentTooLargeError or AttachmentDownloadError on failure.
    """
    if is_command:
        source = message.caption or message.text
        if source:
            text = strip_bot_command(source, command, message.get_bot().name)
        else:
            text = ""
    else:
        text = extract_message_text(message)

    attachments = []

    # 1. Photo
    if "photo" in allowed_types and message.photo:
        photos = list(message.photo)
        photos.sort(key=lambda v: v.width, reverse=True)
        photo = photos[0]

        file_size = getattr(photo, "file_size", None)
        if file_size and file_size > max_attach_size:
            raise AttachmentTooLargeError(f"附件超出 {format_size(max_attach_size, binary=True)} 大小限制！")

        file_bytes: bytes | None = None
        try:
            tg_file = await photo.get_file()

            if tg_file.file_path:
                file_bytes = await get_url_bytes(tg_file.file_path)
        except Exception as e:
            raise AttachmentDownloadError(str(e))

        if file_bytes:
            if len(file_bytes) > max_attach_size:
                raise AttachmentTooLargeError(f"附件超出 {format_size(max_attach_size, binary=True)} 大小限制！")

            file_name = "photo.jpg"
            mime_type = "image/jpeg"
            file_path = tg_file.file_path

            if file_path:
                file_name = file_path.split("/")[-1]
                guessed_mime = mimetypes.guess_type(file_path)[0]
                if guessed_mime:
                    mime_type = guessed_mime
                else:
                    if file_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
                        mime_type = "image/png"
                    elif file_bytes.startswith(b"\xff\xd8\xff"):
                        mime_type = "image/jpeg"
                    elif file_bytes.startswith(b"RIFF") and b"WEBP" in file_bytes[8:16]:
                        mime_type = "image/webp"
                    elif file_bytes.startswith(b"GIF8"):
                        mime_type = "image/gif"

            attachments.append(ExtractedAttachment(
                type="photo",
                mime_type=mime_type,
                file_name=file_name,
                bytes=file_bytes
            ))

    # 2. Audio & Document
    for atype in ["audio", "document"]:
        if atype in allowed_types:
            attachment = getattr(message, atype, None)
            if attachment:
                file_size = getattr(attachment, "file_size", None)
                if file_size and file_size > max_attach_size:
                    raise AttachmentTooLargeError(f"附件超出 {format_size(max_attach_size, binary=True)} 大小限制！")

                file_name = getattr(attachment, "file_name", None) or atype
                mime_type = getattr(attachment, "mime_type", None) or mimetypes.guess_type(file_name)[0] or "application/octet-stream"

                try:
                    tg_file = await attachment.get_file()
                    file_bytes = await get_url_bytes(tg_file.file_path)
                except Exception as e:
                    raise AttachmentDownloadError(str(e))

                if len(file_bytes) > max_attach_size:
                    raise AttachmentTooLargeError(f"附件超出 {format_size(max_attach_size, binary=True)} 大小限制！")

                attachments.append(ExtractedAttachment(
                    type=atype,  # type: ignore
                    mime_type=mime_type,
                    file_name=file_name,
                    bytes=file_bytes
                ))

    return ExtractedMessage(text=text, attachments=attachments)
