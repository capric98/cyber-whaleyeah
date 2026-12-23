"""The commands of the program: python -m whaleyeah <command>."""

import argparse
import asyncio
import logging
from collections.abc import Sequence
from os import PathLike

from . import app
from .config import Redactor, Settings, load_settings, set_up_log
from .feature import Entry, read_entries


logger = logging.getLogger(__package__)


def main(arguments: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="python -m whaleyeah", description="Yet another telegram bot.", epilog="_(:з」∠)_",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="run the bot until it gets SIGTERM or SIGINT")
    run.add_argument("-c", "--config", default="/config.json", help="the configuration (default: %(default)s)")
    options = parser.parse_args(arguments)

    match options.command:
        case "run":
            run_bot(options.config)


def run_bot(path: str | PathLike[str]) -> None:
    settings, entries, redact = prepare(path)
    try:
        asyncio.run(app.run(settings, entries, redact))
    except Exception:
        # Python would print the traceback itself, past the redaction. The error for a token that Telegram rejects
        # contains the whole token.
        logger.critical("The bot stopped because of an error", exc_info=True)
        raise SystemExit(1) from None


def prepare(path: str | PathLike[str], addresses: Sequence[str] = ()) -> tuple[Settings, list[Entry], Redactor]:
    """Read the configuration, set up the log, and log all complaints about the configuration.

    Passwords in the given addresses of databases become secrets like those in the configuration.
    """
    settings, complaints = load_settings(path)
    entries, more_complaints = read_entries(settings)
    redact = Redactor(settings, [entry.settings for entry in entries], addresses)
    set_up_log(settings.log_level, redact)
    for complaint in complaints + more_complaints:
        logger.warning(complaint)
    return settings, entries, redact


if __name__ == "__main__":
    main()
