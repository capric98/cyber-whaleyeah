"""A job that announces when somebody starts to stream on live.bilibili.com."""

import asyncio
import logging
from typing import Any

import httpx

from ..config import ChatId, ChatIds, FeatureSettings
from ..feature import Feature, Services
from ..storage.database import describe
from ..storage.state import State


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
_NO_TIME = "0000-00-00 00:00:00"  # The website may also leave the time out.


class Settings(FeatureSettings):
    rooms: tuple[int, ...]
    chat_id: ChatIds


async def create(settings: Settings, services: Services) -> Feature:
    # When the stream began that was announced last for a room in a chat, until the room is seen offline. Empty if the
    # website did not tell.
    state = State(services.database, "bilivestalker")

    async def check_rooms() -> None:
        try:
            announced = await state.load()
        except Exception as error:
            # Nobody knows what is announced already, so wait for the next check.
            logger.warning(f"could not check the rooms without the database: {describe(error)}")
            return
        async with asyncio.TaskGroup() as tasks:
            for room in dict.fromkeys(settings.rooms):
                tasks.create_task(check(room, announced))

    async def check(room: int, announced: dict[str, str]) -> None:
        try:
            info = await _ask_about(room, services.http)
            if info["live_status"] == _STREAMING:
                began_at = info.get("live_time") or ""
                if began_at == _NO_TIME:
                    began_at = ""
                async with asyncio.TaskGroup() as tasks:
                    for chat_id in settings.chat_id:
                        known = announced.get(_key(room, chat_id))
                        tasks.create_task(tell(chat_id, room, info["title"], began_at, known))
            else:
                keys = [_key(room, chat_id) for chat_id in settings.chat_id]
                await state.save({key: None for key in keys if key in announced})
        except Exception as error:
            logger.warning(f"could not check room {room}: {type(error).__name__}: {error}")

    async def tell(chat_id: ChatId, room: int, title: str, began_at: str, known: str | None) -> None:
        """Announce a stream in a chat that does not know it. If it cannot be reached, the next check tries again."""
        if _is_same_stream(known, began_at):
            if known or not began_at:
                return
            # Only now the website tells the time. Remember it, because it tells the next stream apart from this one.
        elif not await services.delivery.notify([chat_id], f"有人开始直播啦！\n{title}：https://live.bilibili.com/{room}"):
            return
        await state.save({_key(room, chat_id): began_at})  # not before the message is sent, see State

    return Feature(job=check_rooms, close=state.close)


def _key(room: int, chat_id: ChatId) -> str:
    return f"{room}/{chat_id}"


async def _ask_about(room: int, http: httpx.AsyncClient) -> dict[str, Any]:
    response = await http.get(_URL, params={"room_id": room}, headers=_HEADERS, timeout=_TIMEOUT)
    answer = response.json()
    if answer["code"] != 0:
        raise ValueError(answer["message"])
    return answer["data"]


def _is_same_stream(announced: str | None, began_at: str) -> bool:
    # The website does not always tell the time. Then assume that the announced stream still runs.
    return announced is not None and (announced == began_at or "" in (announced, began_at))
