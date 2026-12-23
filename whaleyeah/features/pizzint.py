"""A job that announces changes of the Pentagon pizza index, a DEFCON level guessed from how busy the pizzerias are."""

import asyncio
import logging
from html import escape

import httpx
from telegram.constants import ParseMode

from ..config import ChatId, ChatIds, FeatureSettings
from ..feature import Feature, Services
from ..storage.database import describe
from ..storage.state import State


logger = logging.getLogger(__name__)

_URL = "https://www.pizzint.watch/api/dashboard-data"
_TIMEOUT = 5.0  # seconds
_HEADERS = {  # those of a browser on the website
    "accept": "application/json, text/plain, */*",
    "cache-control": "no-cache",
    "pragma": "no-cache",
    "user-agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36 Edg/124.0.0.0"
    ),
}


class Settings(FeatureSettings):
    chat_id: ChatIds
    description: tuple[str, ...] = (  # of the levels from 1 on; a lower level means a higher risk
        "最高等级，大的要来了。",
        "临战等级，五角大楼通宵达旦。",
        "警戒等级，可能出现紧张局势。",
        "日常等级，一切正常。",
        "最低等级，今日无事。",
    )


async def create(settings: Settings, services: Services) -> Feature:
    # The last level that each chat was told. The first one is only remembered.
    state = State(services.database, "pizzint")

    async def check_level() -> None:
        try:
            known_levels = await state.load()
        except Exception as error:
            # Nobody knows what the chats were told, so wait for the next check.
            logger.warning(f"could not check the pizza index without the database: {describe(error)}")
            return
        try:
            level = await _ask_for_level(services.http)
        except Exception as error:
            logger.warning(f"could not get the pizza index: {type(error).__name__}: {error}")
            return
        await state.save({str(chat_id): level for chat_id in settings.chat_id if str(chat_id) not in known_levels})
        async with asyncio.TaskGroup() as tasks:
            for chat_id in settings.chat_id:
                if (known := known_levels.get(str(chat_id), level)) != level:
                    tasks.create_task(tell(chat_id, known, level))

    async def tell(chat_id: ChatId, known: int, level: int) -> None:
        """Tell a chat the new level. If it cannot be reached, it is tried again at the next check."""
        text = f"当前披萨指数：<b>DEFCON {level}</b>"
        if level <= len(settings.description):
            trend = "上升至" if level < known else "下降至"
            text += f"\n披萨指数{trend}{escape(settings.description[level - 1])}"
        if await services.delivery.notify([chat_id], text, parse_mode=ParseMode.HTML):
            await state.save({str(chat_id): level})  # not earlier, see State

    return Feature(job=check_level, close=state.close)


async def _ask_for_level(http: httpx.AsyncClient) -> int:
    response = await http.get(_URL, headers=_HEADERS, timeout=_TIMEOUT)
    answer = response.json()
    match answer:
        case {"success": True, "defcon_level": int(level)} if level > 0:
            return level
    raise ValueError(f"no level in the answer {str(answer):.200}")
