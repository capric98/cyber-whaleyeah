"""The Bot API server that the bot talks to: that of Telegram, or one of the user's own."""

from os import environ

from telegram import Bot
from telegram.error import TelegramError

from ..config import Settings
from ..tool import Problem, say


def own_server() -> str:
    """Return the address of the user's own server, which docker-compose.bot-api.yml sets, or nothing."""
    return environ.get("TELEGRAM_API_URL", "").rstrip("/")


def server_addresses() -> dict[str, str]:
    """Return the options of ``Bot`` and of ``ApplicationBuilder`` that name the server. That of Telegram needs none."""
    if not (server := own_server()):
        return {}
    return {"base_url": f"{server}/bot", "base_file_url": f"{server}/file/bot"}


async def log_out(settings: Settings) -> bool:
    """Log the bot out of the server that it uses now. Otherwise, another one may not get all updates."""
    try:
        async with Bot(settings.token.get_secret_value(), **server_addresses()) as bot:
            await bot.log_out()
    except TelegramError as error:
        raise Problem(f"The bot could not be logged out: {error}") from None
    if own_server():
        say("The bot is logged out of your own Bot API server.")
    else:
        say("The bot is logged out of the Bot API server of Telegram, which refuses it for the next 10 minutes. "
            "Your own server can take it at once.")
    return True
