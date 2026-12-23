"""What the features of the bot get from it."""

from dataclasses import dataclass

from telegram import Bot

from .tg.delivery import Delivery


@dataclass(frozen=True, slots=True, kw_only=True)
class Services:
    """What the features share."""

    bot: Bot
    delivery: Delivery
