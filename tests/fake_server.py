"""Start the bot from a configuration, up to the point where it would connect to Telegram."""

import contextlib
import io
import json
import logging
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from telegram.ext import Application

from fake_telegram import TOKEN
from whaleyeah import iwaku, server


def start_server(run=lambda application, **kwargs: None, *, init_database=lambda config: None, log=None, **settings):
    """Call run(application, **kwargs) instead of run_polling() or run_webhook(), and return what goes to stderr.

    Pass a StringIO as log to read it even if the server exits.
    """
    config = {"token": TOKEN, "database": {"IWAKU_GROUP_ID": -1001145141919}, "plugins": {}, "jobs": {}, **settings}
    log = log or io.StringIO()
    root = logging.getLogger()
    level = root.level
    with (
        TemporaryDirectory() as folder,
        contextlib.redirect_stderr(log),
        patch.object(root, "handlers", []),
        patch.object(iwaku, "plugins_from_server", {}),
        patch.object(server, "plugins_dict", {}),
        patch.object(server, "init_database", init_database),
        patch.object(Application, "run_polling", run),
        patch.object(Application, "run_webhook", run),
    ):
        path = Path(folder, "config.json")
        path.write_text(json.dumps(config), encoding="utf-8")
        try:
            server.serve_config(path)
        finally:
            root.setLevel(level)
    return log.getvalue()
