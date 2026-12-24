"""What a feature provides and what it gets, and which feature serves which entry of the configuration.

A feature is a module below ``features`` with a line in ``PLUGINS`` or ``JOBS``. This one repeats what follows /echo:

    from ..config import CommandName, FeatureSettings
    from ..feature import Feature, Services
    from ..tg.commands import Call, Command

    class Settings(FeatureSettings):
        command: CommandName = "echo"

    async def create(settings: Settings, services: Services) -> Feature:
        async def echo(call: Call) -> None:
            await services.delivery.reply_text(call.message, call.text or "?")

        return Feature(commands=(Command(settings.command, echo),))

``Settings`` describes the entry in the configuration and finds the mistakes in it. ``create`` runs once, before the bot
receives updates. If it fails, the bot goes on without the feature.
"""

import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from importlib import import_module
from types import ModuleType
from typing import Any, Literal

import httpx
from pydantic import ConfigDict
from telegram import Bot
from telegram.ext import BaseHandler, JobQueue

from .config import FeatureSettings, Redactor, Settings, SettingsModel, check
from .storage.database import Database
from .tg.access import Administrators
from .tg.commands import Command, CommandRule
from .tg.delivery import Delivery


# The module below ``features`` for an entry of "plugins", which has this name or gives it as ``__module_name__``.
PLUGINS = {
    "chatterbox": "debug.chatterbox",
    "gemini": "ai.gemini",
    "inlineexample": "debug.inlineexample",
    "openai": "ai.openai",
    "openai_compatible": "ai.openai",
    "saucenao": "saucenao",
}
# The module for an entry of "jobs" with this name.
JOBS = {
    "bilivestalker": "bilivestalker",
}
# Former entries of "jobs", with the reason why they are gone. An old configuration may still contain them.
RETIRED_JOBS = {
    "pizzint": "www.pizzint.watch now charges for its data",
}


@dataclass(frozen=True, slots=True, kw_only=True)
class Feature:
    """What a feature provides. At most one command or handler of all features answers an update."""

    commands: tuple[Command, ...] = ()
    handlers: tuple[BaseHandler[Any, Any, Any], ...] = ()  # for anything else that answers, such as inline queries
    observers: tuple[BaseHandler[Any, Any, Any], ...] = ()  # see every update, but never answer
    job: Callable[[], Awaitable[None]] | None = None  # for an entry of "jobs", which sets when it runs
    close: Callable[[], Awaitable[None]] | None = None  # when the bot stops


@dataclass(frozen=True, slots=True, kw_only=True)
class Services:
    """What all features share."""

    bot: Bot  # to ask Telegram for something; messages go through ``delivery``
    delivery: Delivery
    administrators: Administrators
    http: httpx.AsyncClient  # Pass headers and a time limit with each request.
    database: Database  # for State, or for the module of a feature that contains its SQL
    redact: Redactor  # for error texts that go to a chat
    paste_url: str  # the service for very long texts; empty: send a file instead
    job_queue: JobQueue[Any]  # to do something once, later
    commands: CommandRule  # tells which messages are commands that the bot answers
    enabled: list[str]  # what /help lists; complete when the bot receives updates


@dataclass(frozen=True, slots=True, kw_only=True)
class Entry:
    """An enabled feature with its settings."""

    key: str  # in the configuration, for the log
    module: ModuleType
    settings: FeatureSettings
    listed_as: str | None = None  # by /help
    schedule: Schedule | None = None  # for an entry of "jobs"


class Schedule(SettingsModel):
    """An entry of "jobs". What else it contains are arguments for the method ``run_<type>`` of PTB's ``JobQueue``."""

    model_config = ConfigDict(extra="allow")

    type: Literal["once", "repeating", "daily", "monthly", "custom"]
    settings: Any = {}

    @property
    def method(self) -> str:
        return f"run_{self.type}"


def read_entries(settings: Settings) -> tuple[list[Entry], list[str]]:
    """Return the enabled features, in the order in which they may answer, and complaints about the configuration."""
    complaints: list[str] = []
    entries = [
        _built_in("basics"),
        *(_read_plugin(name, values, complaints) for name, values in settings.plugins.items()),
        _built_in("history", listed_as="iwaku", chats=settings.database.group_ids),
        _built_in("megaphone"),
        *(_read_job(name, values, complaints) for name, values in settings.jobs.items()),
    ]
    entries = [entry for entry in entries if entry is not None]

    owners: dict[object, str] = {}
    for entry in entries:
        for command in entry.settings.command_names:
            if (owner := owners.setdefault(command, entry.key)) != entry.key:
                complaints.append(f"{entry.key}.command: {owner} already answers this command")
    return entries, complaints


def _built_in(name: str, *, listed_as: str | None = None, **settings: Any) -> Entry:
    """A feature that is always enabled."""
    module = import_module(f".features.{name}", __package__)
    return Entry(key=name, module=module, settings=module.Settings(**settings), listed_as=listed_as)


def _read_plugin(name: str, values: Any, complaints: list[str]) -> Entry | None:
    key = f"plugins.{name}"
    if isinstance(values, dict) and "__module_name__" in values:
        module = _load(PLUGINS, values["__module_name__"], f"{key}.__module_name__", complaints)
        if module and "command" in module.Settings.model_fields:
            values = {"command": name, **values}
        values = {option: value for option, value in values.items() if option != "__module_name__"}
    else:
        module = _load(PLUGINS, name, key, complaints)
    if module is None:
        return None
    settings, mistakes = check(module.Settings, values, key)
    complaints += mistakes
    return Entry(key=key, module=module, settings=settings, listed_as=name) if settings else None


def _read_job(name: str, values: Any, complaints: list[str]) -> Entry | None:
    key = f"jobs.{name}"
    if name in RETIRED_JOBS:
        complaints.append(f"{key}: this job is gone, because {RETIRED_JOBS[name]}. Remove the entry")
        return None
    if (module := _load(JOBS, name, key, complaints)) is None:
        return None
    schedule, mistakes = check(Schedule, values, key)
    complaints += mistakes
    if schedule is None:
        return None
    try:
        inspect.signature(getattr(JobQueue, schedule.method)).bind(None, callback=None, **schedule.model_extra)
    except TypeError as error:
        complaints.append(f"{key}: {error}")  # names the argument that is missing or unknown
        return None
    settings, mistakes = check(module.Settings, schedule.settings, f"{key}.settings")
    complaints += mistakes
    return Entry(key=key, module=module, settings=settings, schedule=schedule) if settings else None


def _load(registry: dict[str, str], name: object, key: str, complaints: list[str]) -> ModuleType | None:
    """Import a feature. Those that are not enabled are never imported: the libraries for AI services are large."""
    if not isinstance(name, str) or name not in registry:
        complaints.append(f"{key}: there is no such feature, only {", ".join(registry)}")
        return None
    try:
        return import_module(f".features.{registry[name]}", __package__)
    except Exception as error:
        complaints.append(f"{key}: cannot be loaded because of {type(error).__name__}: {error}")
        return None
