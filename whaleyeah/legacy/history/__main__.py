"""The commands that move the history: python -m whaleyeah.legacy.history <command>"""

import argparse
from collections.abc import Collection, Sequence
from contextlib import AbstractAsyncContextManager

from ...__main__ import prepare
from ...app import answered_commands
from ...config import Settings
from ...tg.commands import NON_ASCII, CommandRule
from ...tool import history_database, own_id, run_tool
from .copying import copy
from .inspection import inspect
from .mongodb import OldHistory, old_history
from .pausing import pause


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
    commands.add_parser(
        "pause", help="let new updates wait at Telegram while the bots are changed",
        description="Remove the webhook, so that Telegram keeps new updates for a day. The next start of a bot sets it again. "
        "Without a webhook in the configuration, this changes nothing. It needs no database.",
    )
    for command in (inspecting, copying):
        command.add_argument(
            "--from", dest="source", metavar="URI",
            help="the address of the MongoDB database (default: database.uri in the configuration)",
        )
    for command in (copying,):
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
        case "pause":
            run_tool(pause(settings), redact)


async def run_inspect(settings: Settings, options: argparse.Namespace, commands: Collection[str | NON_ASCII]) -> bool:
    async with open_source(settings, options) as source:
        return await inspect(source, chats=[settings.database.group_id], commands=commands, own_id=own_id(settings))


async def run_copy(settings: Settings, options: argparse.Namespace, commands: Collection[str | NON_ASCII]) -> bool:
    rule = CommandRule(commands, None)  # The configuration does not tell the name of the bot, so commands for any bot count.
    async with open_source(settings, options) as source, history_database(settings, options.to) as database:
        return await copy(source, database, chats=[settings.database.group_id], commands=rule)


def open_source(settings: Settings, options: argparse.Namespace) -> AbstractAsyncContextManager[OldHistory]:
    return old_history(options.source or settings.database.uri.get_secret_value(), settings.database.db_name)


if __name__ == "__main__":
    main()
