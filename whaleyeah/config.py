"""The settings in etc/config.json, checked when the program starts, and a log that hides the secrets among them."""

import json
import logging
import re
from collections.abc import Iterable, Iterator
from os import PathLike, environ
from typing import Annotated, Any, NamedTuple
from urllib.parse import quote, quote_plus, unquote, unquote_plus, urlsplit

from humanfriendly import InvalidSize, parse_size
from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PlainValidator,
    SecretStr,
    ValidationError,
)
from pydantic_core import ErrorDetails

from .tg.commands import NON_ASCII


# Validators raise ValueError with a text that completes "<key>: ...". It must not contain the value, which may be a
# password in the wrong place.

def numeric_chat_id(value: object) -> int:
    if isinstance(value, str):
        try:
            value = int(value)
        except ValueError:
            pass
    if type(value) is not int:  # A JSON true would pass isinstance() as 1.
        raise ValueError("must be a numeric chat id such as -1001145141919")
    return value


def _group_id(value: object) -> int:
    number = numeric_chat_id(value)
    if number >= 0:  # This would be a private chat, whose messages the bot must not keep.
        raise ValueError(
            "must be negative, because a group has an id such as -1001145141919. Telegram Desktop shows this one as 1145141919"
        )
    return number


def _history_chats(value: object) -> tuple[int, ...]:
    """One group or a list of groups, each of them once."""
    if value == []:
        raise ValueError("must name at least one chat, such as -1001145141919")
    return tuple(dict.fromkeys(map(_group_id, value if isinstance(value, list) else [value])))


def _chat_id(value: object) -> int | str:
    if isinstance(value, str) and re.fullmatch(r"@\w+", value):
        return value
    try:
        return numeric_chat_id(value)
    except ValueError:
        raise ValueError("must be a chat id such as -1001145141919 or the @name of a chat") from None


def _command_name(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_]{1,32}", value):
        raise ValueError("must consist of 1 to 32 letters from a to z, digits and underscores")
    return value.lower()


def _size(value: object) -> int:
    try:
        return parse_size(str(value))
    except InvalidSize:
        raise ValueError("must be a size such as 10MiB") from None


def _log_level(value: object) -> int:
    levels = logging.getLevelNamesMapping()
    if not isinstance(value, str) or value.upper() not in levels:
        raise ValueError(f"must be one of {", ".join(levels).lower()}")
    return levels[value.upper()]


def _web_address(value: object) -> str:
    if value and (not isinstance(value, str) or not re.fullmatch(r"https?://[^/\s]+(/\S*)?", value)):
        raise ValueError("must be an address such as https://shz.al/, or empty")
    return value or ""


class Address(NamedTuple):
    host: str
    port: int


def _address(value: object) -> Address:
    try:
        host, port, *_ = value.split(":")
        return Address(host, int(port))
    except (AttributeError, ValueError):
        raise ValueError("must be an address and a port such as 0.0.0.0:10000") from None


def _webhook_secret(value: object) -> SecretStr:
    """Refuse a webhook that would accept forged updates."""
    if (
        not isinstance(value, str)
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", value)
        or value == "optional-for-webhook-security"  # published in earlier versions of config.sample.json
    ):
        raise ValueError(
            'without a usable secret for the webhook, anybody could send forged updates. '
            'Set it to the output of "openssl rand -hex 32". Telegram allows 1 to 256 characters '
            'out of A-Z, a-z, 0-9, "_" and "-"; values from config.sample.json are refused'
        )
    return SecretStr(value)


# Types for the settings of features.
type ChatId = Annotated[int | str, PlainValidator(_chat_id)]
type CommandName = Annotated[str, PlainValidator(_command_name)]
# One chat or a list of chats, each of them once.
type ChatIds = Annotated[
    tuple[ChatId, ...],
    BeforeValidator(lambda value: value if isinstance(value, list | tuple) else [value]),
    AfterValidator(lambda ids: tuple(dict.fromkeys(ids))),
]
# A number of bytes, written as 10MiB, "10 MB" or 10485760.
type Size = Annotated[int, PlainValidator(_size)]


class SettingsModel(BaseModel):
    """Finds unknown keys. Errors do not show the values, which may be secret."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class FeatureSettings(SettingsModel):
    """The base class for the settings of a feature.

    Declare what is secret as ``SecretStr``, and the command of the feature, if it has one, as
    ``command: CommandName = "its default"``.
    """

    @property
    def command_names(self) -> tuple[str | NON_ASCII, ...]:
        """The commands that the feature answers. Override this if they are not just ``command``."""
        return (self.command,) if "command" in type(self).model_fields else ()


class DatabaseSettings(SettingsModel):
    uri: SecretStr  # may contain a password
    db_name: str = "whaleyeah"  # of the old database in MongoDB; the address of PostgreSQL contains the name
    group_ids: Annotated[tuple[int, ...], PlainValidator(_history_chats), Field(alias="IWAKU_GROUP_ID")]
    use_text_search: Any = None  # a former option without effect


class Settings(SettingsModel):
    """The configuration of a bot that asks Telegram for updates."""

    token: Annotated[SecretStr, Field(min_length=1)]
    log_level: Annotated[int, PlainValidator(_log_level)] = logging.INFO
    database: DatabaseSettings
    # A service that shows texts which are too long for Telegram. Without one, they are sent as files.
    paste_url: Annotated[str, PlainValidator(_web_address), Field(repr=False)] = "https://shz.al/"  # may have a password
    # By the name of the entry. The module that serves an entry checks its content.
    plugins: dict[str, Any] = {}
    jobs: dict[str, Any] = {}
    # Without a webhook, these two may contain anything.
    listen: Any = Field(None, repr=False)
    secret: Any = Field(None, repr=False)
    markdown_customize: Any = None  # a former option without effect


class WebhookSettings(Settings):
    """The configuration of a bot to which Telegram sends the updates."""

    webhook: Annotated[str, Field(min_length=1)]
    listen: Annotated[Address, PlainValidator(_address)]
    secret: Annotated[SecretStr, PlainValidator(_webhook_secret), Field(validate_default=True)] = None


def load_settings(path: str | PathLike[str]) -> tuple[Settings, list[str]]:
    """Read the configuration. Return it with complaints that do not keep the bot from starting.

    After a mistake outside of ``plugins`` and ``jobs``, stop the program and name all such mistakes.
    """
    try:
        with open(path, encoding="utf-8") as file:
            values = json.load(file, object_pairs_hook=_without_notes)
    except (OSError, ValueError) as error:
        raise SystemExit(f"The configuration cannot be read: {error}") from None

    has_webhook = isinstance(values, dict) and "webhook" in values
    settings, complaints = check(WebhookSettings if has_webhook else Settings, values)
    if settings is None:
        raise SystemExit("\n- ".join(["The configuration has mistakes:", *complaints]))
    return settings, complaints


def _without_notes(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    # config.sample.json explains some keys in this way.
    return {key: value for key, value in pairs if not key.startswith("↓")}


def check[T: SettingsModel](model: type[T], values: object, entry: str = "") -> tuple[T | None, list[str]]:
    """Return the settings, or None if there is a mistake, and complaints that name the entry and the key.

    Unknown keys are only complained about, not refused.
    """
    try:
        return model.model_validate(values), []
    except ValidationError as error:
        problems = error.errors(include_url=False)
    complaints = [_complaint(problem, entry) for problem in problems]
    if any(problem["type"] != "extra_forbidden" for problem in problems):
        return None, complaints
    return model.model_validate(values, extra="ignore"), complaints


def _complaint(problem: ErrorDetails, entry: str) -> str:
    key = ".".join([*filter(None, [entry]), *map(str, problem["loc"])]) or "the whole file"
    if problem["type"] == "extra_forbidden":
        return f"{key}: unknown key"
    text, value = problem["msg"].removeprefix("Value error, "), problem["input"]
    if isinstance(value, str) and len(value) > 3 and value in text:
        # Some functions, such as int(), quote what they do not accept.
        text = "is not accepted"
    return f"{key}: {text}"


def remove_credentials(content: str, credentials: Iterable[str]) -> str:
    for credential in credentials:
        content = content.replace(credential, "*" * len(credential))
    return content


class Redactor:
    """Replaces secrets with stars. Every error text that goes to a chat has to pass through it; the log does so itself.

    It knows what is declared as ``SecretStr``, passwords in addresses, the one in the environment variable PGPASSWORD, and
    options with a name such as "Authorization", which a feature may pass on without a look at them.
    """

    def __init__(
        self, settings: Settings, features: Iterable[SettingsModel] = (), addresses: Iterable[str] = (),
    ) -> None:
        """``addresses`` are those of databases that are not in the configuration."""
        token = settings.token.get_secret_value()
        secrets = [
            # The number of the bot before the colon is public. If nothing follows a colon, the whole text is secret.
            token.partition(":")[2] or token,
            environ.get("PGPASSWORD", ""),
            *[
                *_passwords(address)
                for address in (settings.database.uri.get_secret_value(), settings.paste_url, *addresses)
            ],
            *_secrets(list(features)),
        ]
        if isinstance(settings, WebhookSettings):
            secrets.append(settings.secret.get_secret_value())
        # Addresses contain a secret in one of the quoted forms.
        forms = {form for text in secrets for form in [text, quote(text), quote(text, safe=""), quote_plus(text)]}
        # One secret may be a part of another, whose rest would stay.
        self._secrets = sorted(forms, key=len, reverse=True)

    def __call__(self, text: object) -> str:
        """Return the text, or that of an exception, without secrets."""
        return remove_credentials(str(text), self._secrets)


_SECRET_OPTION = re.compile(r"authorization|^key$|api.?key|token|secret|password|cookie|credential", re.IGNORECASE)


def _passwords(address: str) -> list[str]:
    try:
        password = urlsplit(address).password or ""
    except ValueError:
        return [address]
    return [password, unquote(password), unquote_plus(password)]  # PyMongo uses the last form.


def _secrets(value: object) -> Iterator[str]:
    match value:
        case SecretStr():
            yield value.get_secret_value()
        case str() if "://" in value:
            yield from _passwords(value)
        case BaseModel():
            yield from _secrets(dict(value))
        case dict():
            for option, item in value.items():
                if isinstance(item, str) and _SECRET_OPTION.search(option):
                    # Shorter words, such as "Bearer", are no secrets and occur elsewhere.
                    yield from (word for word in item.split() if len(word) > 6)
                yield from _secrets(item)
        case list() | tuple():
            for item in value:
                yield from _secrets(item)


class _RedactingFormatter(logging.Formatter):
    """Removes secrets from the finished text, tracebacks included."""

    def __init__(self, redact: Redactor) -> None:
        super().__init__("[%(levelname)s] %(asctime)s - %(name)s - %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
        self._redact = redact

    def format(self, record: logging.LogRecord) -> str:
        return self._redact(super().format(record))


def _hide_updates(record: logging.LogRecord) -> bool:
    """PTB quotes updates that it cannot read, together with the messages in them."""
    if record.name.startswith("telegram.") and "Received data was" in str(record.msg) and record.args:
        record.args = ("not logged",)
    return True


def set_up_log(level: int, redact: Redactor) -> None:
    """Log to stderr. The level is that of the program itself, because at debug level libraries log messages and prompts."""
    handler = logging.StreamHandler()
    handler.setFormatter(_RedactingFormatter(redact))
    handler.addFilter(_hide_updates)
    # Another handler, set up by a library, would log secrets.
    logging.basicConfig(level=max(level, logging.INFO), handlers=[handler], force=True)
    for library in ("httpx", "httpx2", "psycopg.pool"):  # They log every request.
        logging.getLogger(library).setLevel(max(level, logging.WARNING))
    # The level "notset" would mean that of the libraries.
    logging.getLogger("whaleyeah").setLevel(max(level, logging.DEBUG))
