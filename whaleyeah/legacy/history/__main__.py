"""The commands that move the history: python -m whaleyeah.legacy.history <command>"""

import argparse
from collections.abc import Collection, Sequence
from contextlib import AbstractAsyncContextManager

from ...__main__ import prepare
from ...app import answered_commands
from ...config import Settings
from ...tg.commands import NON_ASCII, CommandRule
from ...tool import history_database, own_id, run_tool
from .comparison import compare
from .copying import copy
from .inspection import inspect
from .mongodb import OldHistory, old_history
from .pausing import pause
from .verification import verify


def main(arguments: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="python -m whaleyeah.legacy.history",
        description="Move the history from MongoDB to PostgreSQL. No command changes anything in MongoDB. The exit code is 0 only "
        "if everything is as it should be, so the commands can be joined with &&.",
    )
    commands = parser.add_subparsers(dest="command", metavar="COMMAND", required=True)
    inspecting = commands.add_parser(
        "inspect", help="count what MongoDB contains",
        description="Count the documents in MongoDB by chat, origin and defect. The old bot may run meanwhile.",
    )
    copying = commands.add_parser(
        "copy", help="copy the recorded messages to PostgreSQL",
        description="Copy the messages that the bot has recorded to PostgreSQL. As long as the new bot has not used the tables, "
        "they are emptied first. The old bot may run meanwhile. After an interruption, run the command again.",
    )
    verifying = commands.add_parser(
        "verify", help="compare the tables with MongoDB and the export",
        description="Work out from MongoDB and the export what the tables have to contain, and compare. Copy and import before. "
        "The old bot may run meanwhile, but not with --final.",
    )
    verifying.add_argument(
        "--export", metavar="FILE", action="append", required=True,
        help="the export that has been imported; with several chats, repeat this for the export of each one",
    )
    verifying.add_argument(
        "--final", action="store_true",
        help="the old bot has stopped before the export and the copy: if everything matches, the new bot may start within an hour",
    )
    verifying.add_argument(
        "--skip-sender", metavar="ID", type=int, action="append", default=[], help="the same as for import-history",
    )
    verifying.add_argument(
        "--unreadable", metavar="NUMBER", type=int, default=0,
        help="accept so many documents and exported messages that cannot be read, after you have looked at them",
    )
    comparing = commands.add_parser(
        "compare", help="answer queries with the old and the new search",
        description="Answer the queries in a text file with both searches, and write next to it a report of what only one of them "
        "finds and how long they take. Both bots may run meanwhile.",
    )
    comparing.add_argument("queries", metavar="QUERIES", help="a file with one query per line")
    commands.add_parser(
        "pause", help="let new updates wait at Telegram while the bots are changed",
        description="Remove the webhook, so that Telegram keeps new updates for a day. The next start of a bot sets it again. "
        "Without a webhook in the configuration, this changes nothing. It needs no database.",
    )
    for command in (inspecting, copying, verifying, comparing):
        command.add_argument(
            "--from", dest="source", metavar="URI",
            help="the address of the MongoDB database (default: database.uri in the configuration)",
        )
    for command in (copying, verifying, comparing):
        command.add_argument(
            "--to", metavar="URI", help="the address of the PostgreSQL database (default: database.uri in the configuration)",
        )
    for command in commands.choices.values():
        command.add_argument("-c", "--config", default="/config.json", help="the configuration (default: %(default)s)")
    options = parser.parse_args(arguments)

    addresses = [address for name in ("source", "to") if (address := getattr(options, name, None))]
    settings, entries, redact = prepare(options.config, addresses)
    names = answered_commands(entries)
    match options.command:
        case "inspect":
            run_tool(run_inspect(settings, options, names), redact)
        case "copy":
            run_tool(run_copy(settings, options, names), redact)
        case "verify":
            run_tool(run_verify(settings, options, names), redact)
        case "compare":
            run_tool(run_compare(settings, options), redact)
        case "pause":
            run_tool(pause(settings), redact)


async def run_inspect(settings: Settings, options: argparse.Namespace, commands: Collection[str | NON_ASCII]) -> bool:
    async with open_source(settings, options) as source:
        return await inspect(source, chats=settings.database.group_ids, commands=commands, own_id=own_id(settings))


async def run_copy(settings: Settings, options: argparse.Namespace, commands: Collection[str | NON_ASCII]) -> bool:
    rule = CommandRule(commands, None)  # The configuration does not tell the name of the bot, so commands for any bot count.
    async with open_source(settings, options) as source, history_database(settings, options.to) as database:
        return await copy(source, database, chats=settings.database.group_ids, commands=rule)


async def run_verify(settings: Settings, options: argparse.Namespace, commands: Collection[str | NON_ASCII]) -> bool:
    bots = [own_id(settings), *options.skip_sender]
    async with open_source(settings, options) as source, history_database(settings, options.to) as database:
        return await verify(
            source, database, options.export, chats=settings.database.group_ids, commands=commands, bots=bots,
            final=options.final, accepted=options.unreadable,
        )


async def run_compare(settings: Settings, options: argparse.Namespace) -> bool:
    async with open_source(settings, options) as source, history_database(settings, options.to) as database:
        return await compare(source, database, options.queries, chats=settings.database.group_ids)


def open_source(settings: Settings, options: argparse.Namespace) -> AbstractAsyncContextManager[OldHistory]:
    return old_history(options.source or settings.database.uri.get_secret_value(), settings.database.db_name)


if __name__ == "__main__":
    main()
