"""Features that exist only in a test, and what features share, for tests that create one without the rest of the bot."""

import contextlib
import sys
from types import ModuleType
from unittest.mock import Mock, patch

from pydantic import SecretStr

from whaleyeah import feature
from whaleyeah.config import CommandName, FeatureSettings
from whaleyeah.feature import Feature, Services
from whaleyeah.tg.access import Administrators
from whaleyeah.tg.commands import Command, CommandRule
from whaleyeah.tg.delivery import Delivery


def make_services(bot, **others) -> Services:
    return Services(**{
        "bot": bot,
        "delivery": Delivery(bot),
        "administrators": Administrators(bot),
        "http": Mock(),
        "database": Mock(),
        "redact": str,
        "paste_url": "",
        "job_queue": Mock(),
        "commands": CommandRule([], "whale_bot"),
        "enabled": [],
        **others,
    })


class EchoSettings(FeatureSettings):
    command: CommandName = "echo"
    api_key: SecretStr = SecretStr("")


async def create_echo(settings, services):
    async def echo(call):
        await services.delivery.reply_text(call.message, f"{settings.command}: {call.text}")

    return Feature(commands=(Command(settings.command, echo),))


@contextlib.contextmanager
def known_feature(name, create=create_echo, *, settings=EchoSettings, registry=feature.PLUGINS):
    """Let the configuration enable a feature with this name. It echoes a text unless told otherwise."""
    module = ModuleType(f"whaleyeah.features.fake_{name}")
    module.Settings, module.create = settings, create
    with patch.dict(sys.modules, {module.__name__: module}), patch.dict(registry, {name: f"fake_{name}"}):
        yield module
