"""/start and /help."""

from html import escape

from telegram.constants import ParseMode

from ..config import FeatureSettings
from ..feature import Feature, Services
from ..tg.commands import Call, Command


class Settings(FeatureSettings):
    @property
    def command_names(self) -> tuple[str, ...]:
        return "start", "help"


async def create(settings: Settings, services: Services) -> Feature:
    async def greet(call: Call) -> None:
        await services.delivery.reply_text(call.message, "<code>Hello World!</code>", parse_mode=ParseMode.HTML)

    async def list_features(call: Call) -> None:
        lines = ["Enabled Plugins:", *(f"⦁ <code>{escape(name)}</code>" for name in services.enabled)]
        await services.delivery.reply_text(call.message, "\n".join(lines), parse_mode=ParseMode.HTML)

    return Feature(commands=(Command("start", greet), Command("help", list_features)))
