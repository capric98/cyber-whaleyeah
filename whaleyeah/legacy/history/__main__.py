"""The commands that move the history: python -m whaleyeah.legacy.history <command>"""

import argparse
from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager

from ...__main__ import prepare
from ...app import answered_commands
from ...config import Settings
from ...tg.commands import CommandRule
from ...tool import history_database, run_tool
from .copying import copy
from .mongodb import OldHistory, old_history


def main(arguments: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="python -m whaleyeah.legacy.history",
        description="Move the history from MongoDB to PostgreSQL. No command changes anything in MongoDB. The exit code is 0 only "
        "if everything is as it should be, so the commands can be joined with &&.",
    )
    commands = parser.add_subparsers(dest="command", metavar="COMMAND", required=True)
    copying = commands.add_parser(
        "copy", help="copy the recorded messages to PostgreSQL",
        description="Copy the messages that the bot has recorded to PostgreSQL. As long as the new bot has not used the tables, "
        "they are emptied first. The old bot may run meanwhile. After an interruption, run the command again.",
    )
    for command in (copying,):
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
    # The tools do not know the name of the bot, so that commands for any bot count.
    rule = CommandRule(answered_commands(entries), None)
    match options.command:
        case "copy":
            run_tool(run_copy(settings, options, rule), redact)


async def run_copy(settings: Settings, options: argparse.Namespace, commands: CommandRule) -> bool:
    async with open_source(settings, options) as source, history_database(settings, options.to) as database:
        return await copy(source, database, chats=[settings.database.group_id], commands=commands)


def open_source(settings: Settings, options: argparse.Namespace) -> AbstractAsyncContextManager[OldHistory]:
    return old_history(options.source or settings.database.uri.get_secret_value(), settings.database.db_name)


if __name__ == "__main__":
    main()
