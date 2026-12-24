"""Opens everything that the bot needs, receives updates, and closes everything again."""

import asyncio
import logging
import signal
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any

import httpx
import psycopg
from telegram import Update
from telegram.error import TelegramError
from telegram.ext import Application, Updater

from .config import Redactor, Settings, WebhookSettings
from .feature import Entry, Services
from .storage.database import Database
from .storage.status import NotReady, begin_use, check_address, check_status
from .tg.access import Administrators
from .tg.commands import NON_ASCII, CommandHandler, CommandRule
from .tg.delivery import Delivery
from .tg.server import server_addresses


logger = logging.getLogger(__name__)

# PTB hands an update to one handler of each group, group by group. All that answers shares the first group, and each
# observer has a group of its own behind it.
ANSWERING = 0


async def run(settings: Settings, entries: Sequence[Entry], redact: Redactor) -> None:
    """Run the bot until SIGTERM or SIGINT, or until Telegram rejects the token."""
    stop = asyncio.Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(signum, stop.set)

    async with AsyncExitStack() as resources:  # closes in reverse order, also if the start fails
        database = await open_database(settings.database.uri.get_secret_value(), resources)
        if stop.is_set():
            return
        http = await resources.enter_async_context(httpx.AsyncClient())
        application = build_application(settings)
        resources.push_async_callback(application.bot.shutdown)  # PTB forgets it if Telegram rejects the token
        await resources.enter_async_context(application)
        services = Services(
            bot=application.bot,
            delivery=Delivery(application.bot),
            administrators=await resources.enter_async_context(Administrators(application.bot)),
            http=http,
            database=database,
            redact=redact,
            paste_url=settings.paste_url,
            job_queue=application.job_queue,
            commands=CommandRule(answered_commands(entries), application.bot.username),
            enabled=[],
        )
        for entry in entries:
            await add_feature(application, entry, services, resources)
        if stop.is_set():
            return
        await begin_use(database)
        await resources.enter_async_context(receiving(application, settings, stop))
        await stop.wait()


async def open_database(address: str, resources: AsyncExitStack) -> Database:
    """Open the database if the bot may start with it. Otherwise raise NotReady, which tells the owner what to do."""
    check_address(address)
    try:
        database = await resources.enter_async_context(Database(address))
        await check_status(database)
    except (ValueError, TimeoutError, psycopg.OperationalError) as error:
        reason = " ".join(str(error).split()) or "it does not answer"
        raise NotReady(
            f"The database that database.uri in the configuration names cannot be used: {reason}. "
            "Check this address, whether PostgreSQL is running, and the password. The bot takes it from the environment variable "
            "PGPASSWORD, which docker-compose.yml sets to POSTGRES_PASSWORD from the file .env."
        ) from None
    return database


def answered_commands(entries: Sequence[Entry]) -> frozenset[str | NON_ASCII]:
    """The names of all commands that the bot answers, also for the command line tools, which run without a bot."""
    return frozenset([*entry.settings.command_names for entry in entries])


def build_application(settings: Settings) -> Application:
    builder = Application.builder().token(settings.token.get_secret_value()).concurrent_updates(True)
    if addresses := server_addresses():
        logger.info("Using the Bot API server that TELEGRAM_API_URL names")
        builder.base_url(addresses["base_url"]).base_file_url(addresses["base_file_url"])
    return builder.build()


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
    for observer in feature.observers:
        application.add_handler(observer, max(application.handlers, default=ANSWERING) + 1)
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
