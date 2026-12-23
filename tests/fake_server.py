"""Run the program from a configuration, with a fake Telegram, up to the point where it would receive updates."""

import contextlib
import inspect
import io
import json
import logging
from pathlib import Path
import signal
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from telegram.ext import Updater
from telegram.request import HTTPXRequest

from fake_telegram import TOKEN, FakeTelegram
from whaleyeah import app
from whaleyeah.__main__ import main


@contextlib.contextmanager
def configured(telegram, log, *, database=None, **settings):
    """Give the path of a configuration. The bot talks to the fake Telegram, and what goes to stderr goes to the log."""
    database = {
        "uri": "postgresql://127.0.0.1/whaleyeah", "IWAKU_GROUP_ID": -1001145141919,
        **(database or {}),
    }
    loggers = [logging.getLogger(name) for name in [None, "whaleyeah", "httpx", "httpx2", "psycopg.pool", "pymongo"]]
    levels = [logger.level for logger in loggers]
    with (
        TemporaryDirectory() as folder,
        contextlib.redirect_stderr(log),
        patch.object(logging.getLogger(), "handlers", []),
        patch.object(HTTPXRequest, "do_request", telegram.do_request),
    ):
        path = Path(folder, "config.json")
        path.write_text(json.dumps({"token": TOKEN, "database": database, **settings}))
        try:
            yield path
        finally:
            for logger, level in zip(loggers, levels, strict=True):
                logger.setLevel(level)


class FakeDatabase:
    """Takes the place of a PostgreSQL database that nothing uses."""

    def __init__(self, address):
        self.address = address

    async def __aenter__(self):
        return self

    async def __aexit__(self, *error):
        pass


@contextlib.contextmanager
def without_postgres(check_status=None):
    """Let the bot start without a database server. The function decides whether it may."""
    with (
        patch.object(app, "Database", FakeDatabase),
        patch.object(app, "check_status", check_status or AsyncMock()),
        patch.object(app, "begin_use", AsyncMock()),
    ):
        yield


@contextlib.contextmanager
def built_applications():
    """Give a list of the applications that the bot builds from now on."""
    applications = []
    build = app.build_application

    def remember(settings):
        applications.append(build(settings))
        return applications[-1]

    with patch.object(app, "build_application", remember):
        yield applications


def start_server(
    run=lambda application, **kwargs: None, *, check_status=None, telegram=None, log=None, **settings,
):
    """Call run(application, **kwargs) instead of start_polling() or start_webhook(), then stop the bot.

    Return what goes to stderr. Pass a StringIO as log to read it even if the program fails.
    """
    log = log or io.StringIO()

    async def receive(updater, **kwargs):
        result = run(applications[0], **kwargs)
        if inspect.isawaitable(result):
            await result
        signal.raise_signal(signal.SIGTERM)

    with (
        configured(telegram or FakeTelegram(), log, **settings) as path,
        built_applications() as applications,
        without_postgres(check_status),
        patch.object(Updater, "start_polling", receive),
        patch.object(Updater, "start_webhook", receive),
    ):
        main(["run", "-c", str(path)])
    return log.getvalue()
