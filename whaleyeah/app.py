"""Opens everything that the bot needs, receives updates, and closes everything again."""

import asyncio
import logging
import signal
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterator, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from importlib import import_module
from typing import Any

import httpx
import telegram.ext
from telegram import Update
from telegram.error import TelegramError
from telegram.ext import Application, CallbackContext, Updater

from .config import Redactor, Settings, WebhookSettings
from .database import init_database, init_database_indexes
from .feature import JOBS, PLUGINS, Entry, Services
from .iwaku import iwaku_history_handler, iwaku_inline_handler, iwaku_locate_handler
from .tg.access import Administrators
from .tg.commands import Call, Command, CommandHandler, CommandRule
from .tg.delivery import Delivery


logger = logging.getLogger(__name__)

# PTB hands an update to one handler of each group, group by group.
ANSWERING, OBSERVING = 0, 1


async def run(settings: Settings, entries: Sequence[Entry], redact: Redactor) -> None:
    """Run the bot until SIGTERM or SIGINT, or until Telegram rejects the token."""
    stop = asyncio.Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(signum, stop.set)

    async with AsyncExitStack() as resources:  # closes in reverse order, also if the start fails
        init_database({
            "uri": settings.database.uri.get_secret_value(),
            "db_name": settings.database.db_name,
            "IWAKU_GROUP_ID": settings.database.group_id,
        })
        await init_database_indexes()
        http = await resources.enter_async_context(httpx.AsyncClient())
        application = build_application(settings)
        resources.push_async_callback(application.bot.shutdown)  # PTB forgets it if Telegram rejects the token
        await resources.enter_async_context(application)
        services = Services(
            bot=application.bot,
            delivery=Delivery(application.bot),
            administrators=await resources.enter_async_context(Administrators(application.bot)),
            http=http,
            redact=redact,
            job_queue=application.job_queue,
            commands=CommandRule(
                [
                    *[*entry.settings.command_names for entry in entries],
                    *[
                        str(values.get("command", module.removesuffix("_compatible"))).lower()
                        for _, module, values in _legacy_plugins(settings)
                    ],
                ],
                application.bot.username,
            ),
            enabled=[],
        )
        for entry in entries:
            await add_feature(application, entry, services, resources)
        _add_legacy(application, settings, services)
        await resources.enter_async_context(receiving(application, settings, stop))
        await stop.wait()


def build_application(settings: Settings) -> Application:
    return Application.builder().token(settings.token.get_secret_value()).concurrent_updates(True).build()


async def add_feature(application: Application, entry: Entry, services: Services, resources: AsyncExitStack) -> None:
    """Create a feature and register what it provides. If that fails, the others still work."""
    try:
        feature = await entry.module.create(entry.settings, services)
        if feature.close:
            resources.push_async_callback(_close, entry.key, feature.close)
        if {command.name for command in feature.commands} != set(entry.settings.command_names):
            raise ValueError("its settings name other commands than it provides")  # The history believes the settings.
        if entry.schedule:
            arguments = {"name": entry.key, **entry.schedule.model_extra}
            getattr(application.job_queue, entry.schedule.method)(_as_callback(feature.job), **arguments)
    except Exception as error:
        logger.warning(f"{entry.key}: disabled because of {type(error).__name__}: {error}")
        return
    if feature.commands:
        application.add_handler(CommandHandler(feature.commands, application.bot.username), ANSWERING)
    application.add_handlers(feature.handlers, ANSWERING)
    application.add_handlers(feature.observers, OBSERVING)
    if entry.listed_as:
        services.enabled.append(entry.listed_as)


def _as_callback(job: Callable[[], Awaitable[None]]) -> Callable[[Any], Awaitable[None]]:
    async def callback(context: Any) -> None:
        await job()
    return callback


async def _close(key: str, close: Callable[[], Awaitable[None]]) -> None:
    try:
        await close()
    except Exception:
        logger.warning(f"{key}: could not be closed", exc_info=True)


@asynccontextmanager
async def receiving(application: Application, settings: Settings, stop: asyncio.Event) -> AsyncGenerator[None]:
    """Receive and handle updates. At the end, finish those that were accepted."""
    try:
        await application.start()
        await start_updater(application.updater, settings)
        for task in asyncio.all_tasks():  # PTB gives up polling if Telegram rejects the token; then stop.
            if task.get_name() == "Updater:start_polling:polling_task":
                task.add_done_callback(lambda _: stop.set())
        yield
    finally:
        try:
            if application.running:
                # Before the updater, which takes a while to stop if Telegram cannot be reached. PTB itself lets jobs
                # begin until the very end.
                application.job_queue.scheduler.pause()
            if application.updater.running:
                await application.updater.stop()  # Accept nothing new. This raises what ended the polling.
        finally:
            if application.running:
                await application.stop()


async def start_updater(updater: Updater, settings: Settings) -> None:
    if isinstance(settings, WebhookSettings):
        await updater.start_webhook(
            listen=settings.listen.host,
            port=settings.listen.port,
            webhook_url=settings.webhook,
            url_path=settings.webhook.split("://")[-1].split("/", maxsplit=1)[-1],
            allowed_updates=Update.ALL_TYPES,
            secret_token=settings.secret.get_secret_value(),
        )
        logger.info(f"Webhook is listening on {settings.listen.host}:{settings.listen.port}")
    else:
        await updater.start_polling(allowed_updates=Update.ALL_TYPES, error_callback=_log_polling_error)
        logger.info("Polling Telegram for updates")


def _log_polling_error(error: TelegramError) -> None:
    # PTB tries again. Its own message would contain a traceback each time.
    logger.warning(f"Could not ask Telegram for updates: {type(error).__name__}: {error}")


def _add_legacy(application: Application, settings: Settings, services: Services) -> None:
    """Load what is not a feature yet: ``plugins``, ``jobs`` and the history. This goes away with the last of them."""
    def through_our_rule(handler: telegram.ext.CommandHandler) -> CommandHandler:
        async def answer(call: Call) -> None:
            update = Update(call.message.id, **{"edited_message" if call.edited else "message": call.message})
            update.set_bot(application.bot)
            await handler.callback(update, CallbackContext(application))
        return CommandHandler([Command(name, answer) for name in handler.commands], application.bot.username)

    for name, module, values in _legacy_plugins(settings):
        try:
            handler = import_module(f".plugins.{module}", __package__).get_handler(values, services)
            is_command = isinstance(handler, telegram.ext.CommandHandler)
            application.add_handler(through_our_rule(handler) if is_command else handler, ANSWERING)
        except Exception as error:
            logger.warning(f"plugins.{name}: disabled because of {type(error).__name__}: {error}")
        else:
            services.enabled.append(name)

    application.add_handlers([iwaku_inline_handler(), iwaku_locate_handler(), iwaku_history_handler()], ANSWERING)
    services.enabled.append("iwaku")

    for name, values in settings.jobs.items():
        if JOBS.get(name, "") is not None:
            continue
        try:
            arguments = {key: value for key, value in values.items() if key not in ("type", "settings")}
            callback = import_module(f".jobs.{name}", __package__).get_handler(values["settings"])
            getattr(application.job_queue, f"run_{values["type"]}")(callback, **arguments)
        except Exception as error:
            logger.warning(f"jobs.{name}: disabled because of {type(error).__name__}: {error}")


def _legacy_plugins(settings: Settings) -> Iterator[tuple[str, str, dict[str, Any]]]:
    for name, values in settings.plugins.items():
        module, values = name, dict(values) if isinstance(values, dict) else {}
        if "__module_name__" in values:
            module, values = values.pop("__module_name__"), {"command": name, **values}
        if isinstance(module, str) and PLUGINS.get(module, "") is None:
            yield name, module, values
