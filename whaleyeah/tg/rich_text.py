import re

from typing import Any

from telegram import Bot, Message, ReplyParameters


RICH_MESSAGE_MAX_LENGTH = 32768

_FENCED_CODE_RE = re.compile(r"(^|\n)(`{3,}|~{3,})")
_INLINE_CODE_RE = re.compile(r"(?<!`)`(?!`)")


def _rich_text_to_plain(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(_rich_text_to_plain(item) for item in value)
    if isinstance(value, dict):
        parts = []
        for key in ("text", "alternative_text", "expression", "label"):
            if key in value:
                parts.append(_rich_text_to_plain(value[key]))
        return "".join(parts)
    return ""


def _rich_block_to_plain(block: Any) -> str:
    if isinstance(block, str):
        return block
    if isinstance(block, list):
        return "\n".join(filter(None, (_rich_block_to_plain(item) for item in block)))
    if not isinstance(block, dict):
        return ""

    parts = []
    if "text" in block:
        parts.append(_rich_text_to_plain(block["text"]))
    if "expression" in block:
        parts.append(str(block["expression"]))
    if "blocks" in block:
        parts.append(_rich_block_to_plain(block["blocks"]))
    if "items" in block:
        parts.extend(_rich_block_to_plain(item.get("blocks", [])) for item in block["items"] if isinstance(item, dict))
    if "cells" in block:
        for row in block["cells"]:
            parts.append("\t".join(_rich_text_to_plain(cell.get("text", "")) for cell in row if isinstance(cell, dict)))
    if "caption" in block:
        parts.append(_rich_text_to_plain(block["caption"]))

    return "\n".join(part for part in parts if part)


def extract_message_text(message: Message) -> str:
    text = (message.text or message.caption or "").strip()
    if text:
        return text

    rich_message = getattr(message, "rich_message", None)
    if rich_message is None:
        rich_message = getattr(message, "api_kwargs", {}).get("rich_message")
    if hasattr(rich_message, "to_dict"):
        rich_message = rich_message.to_dict()
    if isinstance(rich_message, dict):
        return _rich_block_to_plain(rich_message.get("blocks", [])).strip()

    return ""


def _is_odd(value: int) -> bool:
    return value % 2 == 1


def complete_markdown_draft(markdown: str) -> str:
    """Best-effort closure for partial LLM Markdown streamed as a draft."""
    if not markdown:
        return markdown

    completed = markdown

    fences = _FENCED_CODE_RE.findall(completed)
    if _is_odd(len(fences)):
        completed += f"\n{fences[-1][1]}"

    if _is_odd(len(_INLINE_CODE_RE.findall(completed))):
        completed += "`"

    for marker in ("**", "__", "~~"):
        if _is_odd(completed.count(marker)):
            completed += marker

    if completed.count("[") > completed.count("]"):
        completed += "]"

    last_link_start = completed.rfind("](")
    if last_link_start != -1 and completed.find(")", last_link_start) == -1:
        completed += ")"

    return completed


async def send_rich_message_draft(
    bot: Bot, *, chat_id: int, draft_id: int, markdown: str, message_thread_id: int | None = None,
) -> None:
    await bot._post("sendRichMessageDraft", data={  # type: ignore[attr-defined]
        "chat_id": chat_id,
        "draft_id": draft_id,
        "message_thread_id": message_thread_id,
        "rich_message": {"markdown": complete_markdown_draft(markdown)},
    })


async def reply_rich_message(message: Message, *, markdown: str) -> Message:
    bot, topic = message.get_bot(), message.direct_messages_topic
    result = await bot._post("sendRichMessage", data={  # type: ignore[attr-defined]
        "chat_id": message.chat_id,
        "message_thread_id": message.message_thread_id,
        "direct_messages_topic_id": topic and topic.topic_id,
        "business_connection_id": message.business_connection_id,
        "reply_parameters": ReplyParameters(message_id=message.id),
        "rich_message": {"markdown": markdown},
    })
    return Message.de_json(result, bot)
