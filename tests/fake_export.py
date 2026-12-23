"""Exports as Telegram Desktop writes them."""

import json
from typing import Any


GROUP_ID = -1001145141919
START = 1577836800  # 2020-01-01


def exported(message_id: int, text: str | list[Any] | None = "", **fields: Any) -> dict[str, Any]:
    """Return a message as an export contains it. A field with the value ``...`` is left out."""
    message = {
        "id": message_id, "type": "message", "date": "2020-01-01T00:00:00", "date_unixtime": str(START + 60 * abs(message_id)),
        "from": "Member", "from_id": "user43", "text": text, "text_entities": [], **fields,
    }
    return {name: value for name, value in message.items() if value is not ...}


def edited(seconds: int) -> dict[str, str]:
    """Return the fields that an edit adds, so many seconds after START."""
    return {"edited": "2020-01-01T00:00:00", "edited_unixtime": str(START + seconds)}


def service(message_id: int) -> dict[str, Any]:
    return exported(message_id, type="service", actor="Member", actor_id="user43", action="pin_message",
                    **{"from": ..., "from_id": ...})


def write_export(path, messages, *, chat_id=GROUP_ID, **header) -> None:
    """Write an export of a supergroup in the layout of Telegram Desktop."""
    export = {"name": "Group", "type": "private_supergroup", "id": -chat_id - 10**12, **header, "messages": messages}
    path.write_text(json.dumps(export, ensure_ascii=False, indent=1))
