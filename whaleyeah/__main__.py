"""The commands of the program: python -m whaleyeah <command>."""

import argparse
import asyncio
import logging
from collections.abc import Sequence
from os import PathLike

from . import app
from .config import Redactor, Settings, load_settings, set_up_log
from .feature import Entry, read_entries
lazy from .features.history.importer import import_history
from .storage.status import NotReady
from .tg.commands import CommandRule
lazy from .tg.server import log_out
lazy from .tool import history_database, own_id, run_tool


logger = logging.getLogger(__package__)


def main(arguments: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="python -m whaleyeah", description="Yet another telegram bot.", epilog="_(:з」∠)_",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="run the bot until it gets SIGTERM or SIGINT")
    importer = commands.add_parser(
        "import-history", help="add the messages of a Telegram Desktop export to the history in PostgreSQL",
        description="Add the messages of a Telegram Desktop export to the history in PostgreSQL. The file has to be the export of "
        "a configured supergroup in the format JSON. The bot may run meanwhile. After an interruption, run the command again.",
    )
    importer.add_argument("file", metavar="FILE", help="the export, usually named result.json")
    importer.add_argument(
        "--to", metavar="URI", help="the address of the PostgreSQL database (default: database.uri in the configuration)",
    )
    importer.add_argument(
        "--complete", action="store_true",
        help="the export covers the whole chat: replace all messages from before the group became a supergroup, which are left "
        "out otherwise",
    )
    importer.add_argument(
        "--skip-sender", metavar="ID", type=int, action="append", default=[],
        help="leave out the messages of this sender, because an export does not tell who is a bot; can be repeated",
    )
    leaver = commands.add_parser(
        "log-out", help="log the bot out of the Bot API server that it uses, before it changes to another one",
        description="Log the bot out of the Bot API server that it uses now. Without this, it may miss updates after a change between "
        "the server of Telegram and one of your own. Stop the bot before, and change the configuration afterwards. The server of "
        "Telegram then refuses the bot for 10 minutes.",
    )
    for command in (run, importer, leaver):
        command.add_argument("-c", "--config", default="/config.json", help="the configuration (default: %(default)s)")
    options = parser.parse_args(arguments)

    match options.command:
        case "run":
            run_bot(options.config)
        case "import-history":
            settings, entries, redact = prepare(options.config, [options.to] if options.to else [])
            run_tool(run_import(settings, entries, options), redact)
        case "log-out":
            settings, _, redact = prepare(options.config)
            run_tool(log_out(settings), redact)


def run_bot(path: str | PathLike[str]) -> None:
    settings, entries, redact = prepare(path)
    try:
        asyncio.run(app.run(settings, entries, redact))
    except NotReady as reason:
        logger.critical(f"The bot does not start. {reason}")
        raise SystemExit(1) from None
    except Exception:
        # Python would print the traceback itself, past the redaction. The error for a token that Telegram rejects
        # contains the whole token.
        logger.critical("The bot stopped because of an error", exc_info=True)
        raise SystemExit(1) from None


async def run_import(settings: Settings, entries: Sequence[Entry], options: argparse.Namespace) -> bool:
    bots = [own_id(settings), *options.skip_sender]
    async with history_database(settings, options.to) as database:
        return await import_history(
            database, options.file,
            chats=settings.database.group_ids,
            commands=CommandRule(app.answered_commands(entries), None),
            bots=bots,
            complete=options.complete,
        )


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
