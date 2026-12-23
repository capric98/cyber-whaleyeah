import logging

from os import PathLike
from importlib import import_module

from telegram import Update
from telegram.ext import Application, ContextTypes
from telegram.ext import CommandHandler
from telegramify_markdown import markdownify

from .config import Settings, WebhookSettings, load_settings
from .credentials import remove_credentials
from .iwaku import iwaku_history_handler, iwaku_inline_handler, iwaku_locate_handler, iwaku_plugins_copy
from .database import init_database, init_database_indexes


plugins_dict = {}


class _RedactingFormatter(logging.Formatter):
    """Remove credentials from the finished text, tracebacks included."""

    def __init__(self, *args, credentials: list[str], **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.credentials = credentials

    def format(self, record: logging.LogRecord) -> str:
        return remove_credentials(super().format(record), self.credentials)


async def hello_world(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_markdown(
        "`Hello World!`"
    )

async def _helper(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_markdown_v2(
        markdownify(
            "Enabled Plugins:\n  - `" + "`\n  - `".join([k for k in plugins_dict]) + "`"
        )
    )

def serve_config(config: PathLike) -> None:
    settings, complaints = load_settings(config)
    token = settings.token.get_secret_value()

    logging.basicConfig(level=settings.log_level)
    formatter = _RedactingFormatter(
        "[%(levelname)s] %(asctime)s - %(name)s - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        # The bot id before the colon is public. Without a colon, take the whole text as secret.
        credentials=[token.rpartition(":")[2]],
    )
    for handler in logging.getLogger().handlers:
        handler.setFormatter(formatter)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    logger = logging.getLogger(__name__)

    if isinstance(settings, WebhookSettings):
        # At debug level, PTB logs the parameters of setWebhook.
        formatter.credentials.append(settings.secret.get_secret_value())
    for complaint in complaints:
        logger.warning(complaint)

    init_database({
        "uri": settings.database.uri.get_secret_value(),
        "db_name": settings.database.db_name,
        "IWAKU_GROUP_ID": settings.database.group_id,
    })

    app = (
        Application.
        builder().
        token(token).
        concurrent_updates(True).
        post_init(init_database_indexes).
        build()
    )

    app.add_handler(CommandHandler("start", hello_world))
    app.add_handler(CommandHandler("help", _helper))

    global plugins_dict
    for (name, pconf) in settings.plugins.items():
        try:
            if "__module_name__" in pconf:
                if "command" not in pconf: pconf["command"] = name
                pname = pconf["__module_name__"]
            else:
                pname = name

            logger.info(f"Dynamically load plugin => {pname}...")
            plugin  = import_module(f"{__package__}.plugins.{pname}")
            handler = getattr(plugin, "get_handler")(pconf)

            # logger.info(f"Added handler '{handler}'.")
            app.add_handler(handler)
        except Exception as e:
            logger.warning(f"Error: '{e}'")
        else:
            plugins_dict[name] = handler

    app.add_handler(iwaku_inline_handler())
    app.add_handler(iwaku_locate_handler())
    app.add_handler(iwaku_history_handler())
    iwaku_plugins_copy(plugins_dict)

    plugins_dict["iwaku"] = None


    for (jname, jconf) in settings.jobs.items():
        try:
            logger.info(f"Dynamically load job => {jname}...")

            kwargs = {}
            for (k, v) in jconf.items():
                if k=="type" or k=="settings": continue
                kwargs[k] = v

            logger.debug(f"kwargs: {kwargs}")


            plugin  = import_module(f"{__package__}.jobs.{jname}")
            handler = getattr(plugin, "get_handler")(jconf["settings"])

            app.job_queue.__getattribute__(f"run_{jconf["type"]}")(
                callback=handler,
                **kwargs,
            )
        except Exception as e:
            logger.warning(f"Error: '{e}'")

    # job_task = asyncio.create_task(app.job_queue.start())

    try:
        _run(app, settings)
    except Exception:
        # Python would print the traceback to stderr itself, past the formatter. The
        # error for a token that Telegram rejects contains the whole token.
        logger.critical("The bot stopped because of an error", exc_info=True)
        raise SystemExit(1)

def _run(app: Application, settings: Settings) -> None:
    logger = logging.getLogger(__name__)

    if isinstance(settings, WebhookSettings):
        logger.info(f"Webhook is listening on {settings.listen.host}:{settings.listen.port}")
        app.run_webhook(
            listen=settings.listen.host,
            port=settings.listen.port,
            webhook_url=settings.webhook,
            url_path=settings.webhook.split("://")[-1].split("/", maxsplit=1)[-1],
            allowed_updates=Update.ALL_TYPES,
            secret_token=settings.secret.get_secret_value(),
        )
    else:
        logger.info(f"Start polling mode...")
        app.run_polling(allowed_updates=Update.ALL_TYPES)
