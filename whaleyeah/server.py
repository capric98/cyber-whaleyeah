import logging

from os import PathLike
from importlib import import_module

from telegram import Update
from telegram.ext import Application, ContextTypes
from telegram.ext import CommandHandler
from telegramify_markdown import markdownify

from .config import Redactor, Settings, WebhookSettings, load_settings, set_up_log
from .iwaku import iwaku_history_handler, iwaku_inline_handler, iwaku_locate_handler, iwaku_plugins_copy
from .database import init_database, init_database_indexes
from .feature import Services
from .tg.access import Administrators
from .tg.delivery import Delivery


plugins_dict = {}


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

    set_up_log(settings.log_level, Redactor(settings))
    logger = logging.getLogger(__name__)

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

    services = Services(bot=app.bot, delivery=Delivery(app.bot), administrators=Administrators(app.bot))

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
            handler = getattr(plugin, "get_handler")(pconf, services)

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
