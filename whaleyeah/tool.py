"""How the command line tools report what they do, and how they end.

The terminal shows numbers, ids and reasons, but no texts of messages. Errors of a database may quote them, so of an
unexpected error only the kind and the place are shown.
"""

import asyncio
import time
import traceback
from collections.abc import Coroutine, Iterator
from typing import Any

import psycopg

from .config import Redactor, Settings
from .storage.database import Database
from .storage.status import NotReady, names_mongodb


PROGRESS_INTERVAL = 10  # seconds
LISTED = 50  # so many ids are named


class Problem(Exception):
    """Keeps a tool from doing its work. The message tells the owner why, without texts of messages."""


def run_tool(work: Coroutine[Any, Any, bool], redact: Redactor) -> None:
    """Run a tool, and end the program with exit code 0 only if it returns True. The next command relies on that."""
    began = time.monotonic()
    try:
        succeeded = asyncio.run(work)
    except KeyboardInterrupt:
        say("Interrupted.")
        succeeded = False
    except Exception as error:
        say(redact(explain(error)))
        succeeded = False
    say(f"{"Finished" if succeeded else "Failed"} after {duration(time.monotonic() - began)}.")
    raise SystemExit(0 if succeeded else 1)


def say(text: str) -> None:
    print(text, flush=True)


def history_database(settings: Settings, address: str | None) -> Database:
    """Return the PostgreSQL database with this address, or without one that of the configuration."""
    address = address or settings.database.uri.get_secret_value()
    if names_mongodb(address):
        raise Problem("Name the PostgreSQL database with --to, such as --to postgresql://whaleyeah@whaleyeah-postgres/whaleyeah.")
    try:
        return Database(address)
    except ValueError as error:
        raise Problem(f"The history cannot be opened: {error}") from None


def own_id(settings: Settings) -> int:
    """The id with which the token of the bot begins."""
    number = settings.token.get_secret_value().partition(":")[0]
    if not number.isdecimal():
        raise Problem("The token in the configuration does not begin with the id of the bot.")
    return int(number)


def explain(error: BaseException) -> str:
    if isinstance(error, Problem | NotReady):
        return str(error)
    if isinstance(error, psycopg.OperationalError) and error.sqlstate is None:
        return f"The connection to PostgreSQL failed: {error}"
    if isinstance(error, TimeoutError):
        return f"This took too long: {str(error) or "the database did not answer in time"}"
    return "\n".join(["An unexpected error stopped the tool.", *_places(error)])


def _places(error: BaseException | None) -> Iterator[str]:
    """Describe an error, and those that led to it, without their messages."""
    while error is not None:
        yield "".join(traceback.format_tb(error.__traceback__)).rstrip()
        yield " ".join(filter(None, [type(error).__qualname__, getattr(error, "sqlstate", None)]))
        error = error.__cause__ or error.__context__


def duration(seconds: float) -> str:
    minutes, seconds = divmod(round(seconds), 60)
    return f"{minutes} min {seconds} s" if minutes else f"{seconds} s"


class Ids:
    """Counts what has an id, and names the first of them."""

    def __init__(self) -> None:
        self._number = 0
        self._first: list[str] = []

    def add(self, name: object) -> None:
        self._number += 1
        if len(self._first) < LISTED:
            self._first.append(str(name))

    def __len__(self) -> int:
        return self._number

    def __str__(self) -> str:
        more = self._number - len(self._first)
        return ", ".join(self._first) + (f" and {more:,} more" if more else "")


class Progress:
    """Says now and then how far a tool is."""

    def __init__(self, what: str, total: int | None = None) -> None:
        self._what = what
        self._total = f" of {total:,}" if total else ""
        self._said = time.monotonic()

    def at(self, number: int) -> None:
        if time.monotonic() - self._said >= PROGRESS_INTERVAL:
            say(f"  {number:,}{self._total} {self._what}")
            self._said = time.monotonic()
