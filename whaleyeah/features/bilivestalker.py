"""A job that announces when somebody starts to stream on live.bilibili.com."""

import asyncio
import logging
from typing import Any

import httpx

from ..config import ChatId, ChatIds, FeatureSettings
from ..feature import Feature, Services


logger = logging.getLogger(__name__)

_URL = "https://api.live.bilibili.com/room/v1/Room/get_info"
_TIMEOUT = 5.0  # seconds
_HEADERS = {  # those of a browser on the website
    "accept": "application/json, text/plain, */*",
    "accept-language": "zh-CN,zh;q=0.9,en;q=0.8,en-GB;q=0.7,en-US;q=0.6",
    "cache-control": "no-cache",
    "origin": "https://live.bilibili.com",
    "pragma": "no-cache",
    "user-agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36 Edg/124.0.0.0"
    ),
}
_STREAMING = 1  # 0 means offline, and 2 that the room repeats recordings.


class Settings(FeatureSettings):
    rooms: tuple[int, ...]
    chat_id: ChatIds


async def create(settings: Settings, services: Services) -> Feature:
    # When the stream began that was announced last for a room in a chat, until the room is seen offline.
    announced: dict[tuple[int, ChatId], str] = {}

    async def check_rooms() -> None:
        async with asyncio.TaskGroup() as tasks:
            for room in dict.fromkeys(settings.rooms):
                tasks.create_task(check(room))

    async def check(room: int) -> None:
        try:
            info = await _ask_about(room, services.http)
            if info["live_status"] == _STREAMING:
                await announce(room, info["title"], info.get("live_time") or "")
            else:
                for chat_id in settings.chat_id:
                    announced.pop((room, chat_id), None)
        except Exception as error:
            logger.warning(f"could not check room {room}: {type(error).__name__}: {error}")

    async def announce(room: int, title: str, began_at: str) -> None:
        """Tell the chats that do not know yet. Those that cannot be reached now are tried again at the next check."""
        uninformed = [
            chat_id for chat_id in settings.chat_id if not _is_same_stream(announced.get((room, chat_id)), began_at)
        ]
        text = f"有人开始直播啦！\n{title}：https://live.bilibili.com/{room}"
        for chat_id in await services.delivery.notify(uninformed, text):
            announced[room, chat_id] = began_at

    return Feature(job=check_rooms)


async def _ask_about(room: int, http: httpx.AsyncClient) -> dict[str, Any]:
    response = await http.get(_URL, params={"room_id": room}, headers=_HEADERS, timeout=_TIMEOUT)
    answer = response.json()
    if answer["code"] != 0:
        raise ValueError(answer["message"])
    return answer["data"]


def _is_same_stream(announced: str | None, began_at: str) -> bool:
    # The website does not always tell the time. Then assume that the announced stream still runs.
    return announced is not None and (announced == began_at or "" in (announced, began_at))
