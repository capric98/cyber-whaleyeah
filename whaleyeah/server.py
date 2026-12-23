import logging
import json
import re

from os import PathLike
from importlib import import_module

from telegram import Update
from telegram.ext import Application, ContextTypes
from telegram.ext import CommandHandler
from telegramify_markdown import markdownify
from telegramify_markdown.config import get_runtime_config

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

def _check_webhook_secret(secret: object) -> None:
    """Refuse to start with a webhook that would accept forged updates."""
    if (
        not isinstance(secret, str)
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", secret)
        or secret == "optional-for-webhook-security"  # published in earlier versions of config.sample.json
    ):
        raise SystemExit(
            'The configuration has a "webhook" but no usable "secret", so anybody could send forged updates. '
            'Set "secret" to the output of "openssl rand -hex 32". Telegram allows 1 to 256 characters '
            'out of A-Z, a-z, 0-9, "_" and "-"; values from config.sample.json are refused.'
        )

def serve_config(config: PathLike) -> None:
    with open(config, "r", encoding="utf-8") as f:
        config: dict = json.load(f)

    if "log_level" not in config: config["log_level"] = "info"

    logging.basicConfig(level=logging.getLevelName(config["log_level"].upper()))
    formatter = _RedactingFormatter(
        "[%(levelname)s] %(asctime)s - %(name)s - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        # The bot id before the colon is public. Without a colon, take the whole text as secret.
        credentials=[config["token"].rpartition(":")[2]],
    )
    for handler in logging.getLogger().handlers:
        handler.setFormatter(formatter)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    logger = logging.getLogger(__name__)

    if "webhook" in config:
        _check_webhook_secret(config.get("secret"))
        # At debug level, PTB logs the parameters of setWebhook.
        formatter.credentials.append(config["secret"])

    md_config = config.get("markdown_customize", {})

    md_render_config = get_runtime_config()
    md_render_config.cite_expandable = md_config.get("cite_expandable", md_render_config.cite_expandable)
    if hasattr(md_render_config, "unescape_html"):
        md_render_config.unescape_html = md_config.get("unescape_html", md_render_config.unescape_html)

    md_render_config.markdown_symbol.heading_level_1 = md_config.get("heading_level_1", md_config.get("head_level_1", md_render_config.markdown_symbol.heading_level_1))
    md_render_config.markdown_symbol.heading_level_2 = md_config.get("heading_level_2", md_config.get("head_level_2", md_render_config.markdown_symbol.heading_level_2))
    md_render_config.markdown_symbol.heading_level_3 = md_config.get("heading_level_3", md_config.get("head_level_3", md_render_config.markdown_symbol.heading_level_3))
    md_render_config.markdown_symbol.heading_level_4 = md_config.get("heading_level_4", md_config.get("head_level_4", md_render_config.markdown_symbol.heading_level_4))


    init_database(config["database"])

    app = (
        Application.
        builder().
        token(config["token"]).
        concurrent_updates(True).
        post_init(init_database_indexes).
        build()
    )

    app.add_handler(CommandHandler("start", hello_world))
    app.add_handler(CommandHandler("help", _helper))

    global plugins_dict
    plugins = config["plugins"]
    for (name, pconf) in plugins.items():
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


    for (jname, jconf) in config["jobs"].items():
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
        _run(app, config)
    except Exception:
        # Python would print the traceback to stderr itself, past the formatter. The
        # error for a token that Telegram rejects contains the whole token.
        logger.critical("The bot stopped because of an error", exc_info=True)
        raise SystemExit(1)

def _run(app: Application, config: dict) -> None:
    logger = logging.getLogger(__name__)

    if "webhook" in config:
        logger.info(f"Webhook is listening on {config["listen"]}")
        app.run_webhook(
            listen=config["listen"].split(":")[0],
            port=int(config["listen"].split(":")[1]),
            webhook_url=config["webhook"],
            url_path=config["webhook"].split("://")[-1].split("/", maxsplit=1)[-1],
            allowed_updates=Update.ALL_TYPES,
            secret_token=config["secret"],
        )
    else:
        logger.info(f"Start polling mode...")
        app.run_polling(allowed_updates=Update.ALL_TYPES)
