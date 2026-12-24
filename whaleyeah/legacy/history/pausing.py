"""Lets new updates wait at Telegram while no bot runs."""

from telegram import Bot
from telegram.error import TelegramError

from ...config import Settings, WebhookSettings
from ...tg.server import server_addresses
from ...tool import Problem, say


async def pause(settings: Settings) -> bool:
    """Remove the webhook. Without one, Telegram keeps new updates for a day; with one, it soon gives up."""
    if not isinstance(settings, WebhookSettings):
        say("The bot asks Telegram for updates itself, without a webhook. So they wait anyway, and nothing was changed.")
        return True
    try:
        async with Bot(settings.token.get_secret_value(), **server_addresses()) as bot:
            await bot.delete_webhook(drop_pending_updates=False)
            webhook = await bot.get_webhook_info()
    except TelegramError as error:
        raise Problem(f"The webhook could not be removed: {error}") from None
    if webhook.url:
        raise Problem("There is a webhook again, so a bot must have started just now. Stop it, and run the command again.")
    say(f"The webhook is removed. {webhook.pending_update_count} updates are waiting, and Telegram keeps new ones for 24 hours.")
    return True
