import logging

from telegram import Message
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from whaleyeah.tg.delivery import Delivery


logger = logging.getLogger(__name__)
USAGE_HINT_SECONDS = 15


async def reply_usage_hint(
    delivery: Delivery, target: Message, command: str, context: ContextTypes.DEFAULT_TYPE, *, mention_bot: bool,
) -> None:
    suffix = context.bot.name if mention_bot else ""
    hint = await delivery.reply_text(target, f"食用方式：/{command}{suffix} 你好")
    if hint is None or context.job_queue is None:
        return

    async def delete_hint(_: ContextTypes.DEFAULT_TYPE) -> None:
        try:
            await hint.delete()
        except TelegramError as exc:
            logger.debug("Could not delete usage hint: %s", exc)

    context.job_queue.run_once(delete_hint, when=USAGE_HINT_SECONDS)
