"""Check which configurations are accepted, and what is said about the others."""

import contextlib
import io
import json
import logging
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, Any
import unittest
from unittest.mock import patch

from pydantic import BeforeValidator, SecretStr

from whaleyeah.config import (
    ChatId, ChatIds, FeatureSettings, Redactor, SettingsModel, Size, check, load_settings, set_up_log,
)


SAMPLE = Path(__file__).parent.parent / "config.sample.json"
DATABASE = {"uri": "postgresql://127.0.0.1/whaleyeah", "IWAKU_GROUP_ID": -1001145141919}
WEBHOOK = {"webhook": "https://bot.example.com/path", "listen": "127.0.0.1:8443", "secret": "webhook-password"}


class ConfigTestCase(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name, "config.json")

    def load(self, *left_out, **settings):
        """Load a small configuration, changed by the arguments."""
        config = {"token": "123456:fake-secret", "database": DATABASE, **settings}
        for key in left_out:
            del config[key]
        self.path.write_text(json.dumps(config), encoding="utf-8")
        return load_settings(self.path)

    def mistakes(self, *left_out, **settings):
        """Return what the program says when it refuses to start."""
        with self.assertRaises(SystemExit) as stopped:
            self.load(*left_out, **settings)
        self.assertIsInstance(stopped.exception.code, str)  # which Python prints before it exits with status 1
        first_line, *mistakes = stopped.exception.code.split("\n- ")
        self.assertEqual(first_line, "The configuration has mistakes:")
        return mistakes


class AcceptedTests(ConfigTestCase):
    def test_sample_needs_only_another_secret(self):
        with self.assertRaises(SystemExit) as stopped:
            load_settings(SAMPLE)
        self.assertRegex(stopped.exception.code, r'^The configuration has mistakes:\n- secret: [^\n]*openssl rand -hex 32')

        sample = json.loads(SAMPLE.read_text(encoding="utf-8"))
        self.path.write_text(json.dumps(sample | {"secret": "0123456789abcdef" * 4}), encoding="utf-8")
        settings, complaints = load_settings(self.path)
        self.assertEqual(complaints, [])
        self.assertEqual(settings.token.get_secret_value(), "114514:YYYKYY")
        self.assertEqual(settings.webhook, "https://bot.domain.io/path")
        self.assertEqual(settings.listen, ("0.0.0.0", 10000))
        self.assertEqual(settings.database.group_ids, (-1001145141919810,))
        self.assertEqual((list(settings.plugins), list(settings.jobs)), (["saucenao", "openai"], ["bilivestalker"]))

    def test_only_token_and_database_are_needed(self):
        settings, complaints = self.load()
        self.assertEqual(complaints, [])
        self.assertEqual((settings.log_level, settings.plugins, settings.jobs), (logging.INFO, {}, {}))
        self.assertEqual(settings.database.uri.get_secret_value(), "postgresql://127.0.0.1/whaleyeah")

    def test_log_level_may_have_any_name_that_logging_knows_in_any_case(self):
        for name, level in {
            "debug": 10, "Info": 20, "WARNING": 30, "warn": 30, "error": 40, "critical": 50, "fatal": 50, "notset": 0,
        }.items():
            with self.subTest(name):
                self.assertEqual(self.load(log_level=name)[0].log_level, level)

    def test_numbers_may_be_strings(self):
        settings, complaints = self.load(
            **WEBHOOK | {"listen": "0.0.0.0: 10000 "}, database=DATABASE | {"IWAKU_GROUP_ID": "-1001145141919"},
        )
        self.assertEqual(complaints, [])
        self.assertEqual(settings.listen.port, 10000)
        self.assertEqual(settings.database.group_ids, (-1001145141919,))

    def test_history_can_have_several_chats(self):
        for group_ids, chats in [([-1001], (-1001,)), ([-1001, "-1002", -1001], (-1001, -1002))]:
            with self.subTest(group_ids):
                settings, complaints = self.load(database=DATABASE | {"IWAKU_GROUP_ID": group_ids})
                self.assertEqual((settings.database.group_ids, complaints), (chats, []))

    def test_paste_service(self):
        for options, address in [
            ({}, "https://shz.al/"), ({"paste_url": "http://localhost:8080"}, "http://localhost:8080"),
            ({"paste_url": "https://me:password@example.com/sub/"}, "https://me:password@example.com/sub/"),
            ({"paste_url": ""}, ""), ({"paste_url": None}, ""),
        ]:
            with self.subTest(options):
                self.assertEqual(self.load(**options)[0].paste_url, address)

    def test_options_without_effect_are_accepted(self):
        for value in [True, "anything", {"heading_level_1": "📌"}, None]:
            with self.subTest(value=value):
                _, complaints = self.load(markdown_customize=value, database=DATABASE | {"use_text_search": value})
                self.assertEqual(complaints, [])

    def test_name_of_the_old_database_is_optional(self):
        for name, settings in [("whaleyeah", {}), ("old", {"db_name": "old"})]:
            with self.subTest(name):
                self.assertEqual(self.load(database=DATABASE | settings)[0].database.db_name, name)

    def test_secret_and_address_do_not_matter_without_a_webhook(self):
        for value in [None, "", 7, "two words", ["list"], {"a": 1}]:
            with self.subTest(value=value):
                settings, complaints = self.load(secret=value, listen=value)
                self.assertEqual(complaints, [])
                self.assertNotIn("two words", repr(settings))

    def test_notes_are_no_settings(self):
        settings, complaints = self.load(**{
            "↓token": "the token from @BotFather", "database": {**DATABASE, "↓uri": ""},
            "plugins": {"↓openai": "a note", "openai": {"↓": 1, "create_params": {"↓": 2, "temperature": 3}}},
        })
        self.assertEqual(complaints, [])
        self.assertEqual(settings.plugins, {"openai": {"create_params": {"temperature": 3}}})

    def test_settings_hide_what_is_secret(self):
        settings, _ = self.load(**WEBHOOK, database=DATABASE | {"uri": "postgresql://user:password@host/name"})
        for secret in ["fake-secret", "webhook-password", "user:password"]:
            self.assertNotIn(secret, repr(settings))


class RefusedTests(ConfigTestCase):
    def test_all_mistakes_are_named_at_once(self):
        mistakes = self.mistakes("token", log_level="loud", database={"uri": 5, "Uri": "x"}, plugins=[], jobs="x", tokne="1:2")
        self.assertEqual([mistake.split(":")[0] for mistake in mistakes], [
            "token", "log_level", "database.uri", "database.IWAKU_GROUP_ID", "database.Uri",
            "plugins", "jobs", "tokne",
        ])
        self.assertIn("log_level: must be one of critical, fatal, error, warn, warning, info, debug, notset", mistakes)
        self.assertIn("tokne: unknown key", mistakes)

        mistakes = self.mistakes("token", webhook="", listen="0.0.0.0")
        self.assertEqual(sorted(mistake.split(":")[0] for mistake in mistakes), ["listen", "secret", "token", "webhook"])

    def test_single_mistakes(self):
        for key, value in {
            "token": ["", 5, None], "log_level": [10, None, "", "verbose"], "webhook": ["", None, 5],
            "listen": ["0.0.0.0", ":", "0.0.0.0:http", 10000, None, ""],
            "database": [None, "postgresql://127.0.0.1/whaleyeah", []], "plugins": [None, ["openai"]], "jobs": [None, 5],
            "paste_url": ["shz.al", "ftp://shz.al/", "https://", "https://shz.al/ /", 5, True, ["https://shz.al/"]],
        }.items():
            for wrong in value:
                with self.subTest(key=key, value=wrong):
                    [mistake] = self.mistakes(**WEBHOOK | {key: wrong})
                    self.assertRegex(mistake, rf"^{key}: \S")

    def test_group_has_to_be_a_number(self):
        for wrong in ["@my_group", "", "-1001145141919.0", -1001145141919.5, True, None, {}, [-1001]]:
            for group_id in [[wrong], [-1001, wrong], *([] if wrong == [-1001] else [wrong])]:
                with self.subTest(group_id=group_id):
                    [mistake] = self.mistakes(database=DATABASE | {"IWAKU_GROUP_ID": group_id})
                    self.assertEqual(mistake, "database.IWAKU_GROUP_ID: must be a numeric chat id such as -1001145141919")
        for private_chat in [1145141810, "1145141810", 0, [-1001, 1145141810]]:
            with self.subTest(private_chat):
                [mistake] = self.mistakes(database=DATABASE | {"IWAKU_GROUP_ID": private_chat})
                self.assertIn("database.IWAKU_GROUP_ID: must be negative, because a group has an id such as -100", mistake)
        [mistake] = self.mistakes(database=DATABASE | {"IWAKU_GROUP_ID": []})
        self.assertEqual(mistake, "database.IWAKU_GROUP_ID: must name at least one chat, such as -1001145141919")

    def test_unreadable_file(self):
        self.path.write_text('{"token": "123456:fake-secret",}', encoding="utf-8")
        for path, reason in [(self.path, "line 1 column"), (self.path.with_name("missing.json"), "missing.json")]:
            with self.subTest(reason), self.assertRaises(SystemExit) as stopped:
                load_settings(path)
            self.assertRegex(stopped.exception.code, rf"^The configuration cannot be read: .*{reason}")
            self.assertNotIn("fake-secret", stopped.exception.code)

    def test_file_with_something_else_than_settings(self):
        for content in ['["webhook"]', "5"]:
            self.path.write_text(content, encoding="utf-8")
            with self.subTest(content), self.assertRaises(SystemExit) as stopped:
                load_settings(self.path)
            self.assertRegex(stopped.exception.code, r"\n- the whole file: \S")


class Options(SettingsModel):
    depth: int = 1


class Settings(FeatureSettings):
    api_key: SecretStr
    chat: ChatId = 0
    chats: ChatIds = ()
    size: Size = 5
    options: Options = Options()
    count: Annotated[int, BeforeValidator(int)] = 0  # int() quotes what it does not accept


class FeatureSettingsTests(unittest.TestCase):
    def check(self, **values):
        settings, complaints = check(Settings, {"api_key": "sk-secret", **values}, "plugins.test")
        return settings, complaints

    def test_chats_have_a_number_or_a_name(self):
        for value, chats in [
            (-1001145141919, (-1001145141919,)),
            ("@channel", ("@channel",)),
            ([], ()),
            ([42, "-1001145141919", "@channel", -1001145141919], (42, -1001145141919, "@channel")),
        ]:
            with self.subTest(value=value):
                settings, complaints = self.check(chats=value)
                self.assertEqual((settings.chats, complaints), (chats, []))
        self.assertEqual(self.check(chat="42")[0].chat, 42)

        for value in [None, True, 1.5, "channel", "@", "@a b", {}, ""]:
            with self.subTest(value=value):
                text = "must be a chat id such as -1001145141919 or the @name of a chat"
                self.assertEqual(self.check(chat=value), (None, [f"plugins.test.chat: {text}"]))
                self.assertEqual(self.check(chats=[1, value]), (None, [f"plugins.test.chats.1: {text}"]))

    def test_sizes(self):
        for value, size in {
            "10MiB": 10485760, "10 mb": 10000000, "10485760": 10485760, 10485760: 10485760, "1.5 GiB": 1610612736, "5k": 5000,
        }.items():
            with self.subTest(value=value):
                self.assertEqual(self.check(size=value)[0].size, size)
        for value in ["", "much", "10 XB", "-5MB", None, [], True]:
            with self.subTest(value=value):
                self.assertEqual(self.check(size=value), (None, ["plugins.test.size: must be a size such as 10MiB"]))

    def test_unknown_keys_are_named_but_do_no_harm(self):
        settings, complaints = self.check(api_kye=1, options={"depth": 2, "deep": 3})
        self.assertEqual(complaints, ["plugins.test.options.deep: unknown key", "plugins.test.api_kye: unknown key"])
        self.assertEqual(settings.options.depth, 2)
        self.assertNotIn("api_kye", repr(settings))

    def test_complaints_never_show_a_value(self):
        text, items = "sk-secret-1", ["sk-secret-1"]
        for key, value in [
            ("api_key", items), ("api_key", {"key": text}), ("api_key", 987654321), ("chat", text), ("chat", items),
            ("chats", text), ("chats", items), ("size", text), ("size", items), ("options", text), ("options", items),
            ("options", {"depth": text}), ("count", text),
        ]:
            with self.subTest(key=key, value=value):
                settings, [complaint] = self.check(**{key: value})
                self.assertIsNone(settings)
                self.assertRegex(complaint, rf"^plugins\.test\.{key}\b.*: \S")
                self.assertNotRegex(complaint, "secret|987654321")

    def test_errors_hide_values_too(self):
        with self.assertRaises(ValueError) as raised:
            Settings(api_key="x", options="sk-secret-1", unknown="sk-secret-2")
        self.assertIn("options", str(raised.exception))
        self.assertNotIn("sk-secret", str(raised.exception))


class Login(SettingsModel):
    name: str
    password: SecretStr


class SecretSettings(FeatureSettings):
    api_key: SecretStr = SecretStr("")
    endpoint: str = "https://example.com"
    logins: list[Login] = []
    headers: dict[str, SecretStr] = {}


class PassingSettings(FeatureSettings):
    address: str
    options: dict[str, Any]


class RedactorTests(ConfigTestCase):
    def test_token_behind_the_colon(self):
        self.assertEqual(Redactor(self.load()[0])("bot123456:fake-secret/x"), "bot123456:***********/x")
        for token, redacted in [  # not copied well
            ("fake-secret", "bot***********/x"),
            ("fake-secret:", "bot************/x"),
            ("123456:fake-secret:", "bot123456:************/x"),
        ]:
            with self.subTest(token=token):
                self.assertEqual(Redactor(self.load(token=token)[0])(f"bot{token}/x"), redacted)

    def test_secret_of_a_webhook_only(self):
        self.assertEqual(Redactor(self.load(**WEBHOOK)[0])("webhook-password"), "*" * 16)
        self.assertEqual(Redactor(self.load(secret="webhook-password")[0])("webhook-password"), "webhook-password")

    def test_password_of_the_database(self):
        for address, text, redacted in [
            ("mongodb://me:pass%40word@host,other/?a=b", "me pass%40word pass@word host", "me *********** ********* host"),
            ("mongodb://me:pass+word%21@host/", "pass+word%21 pass+word! pass word!", "************ ********** **********"),
            ("mongodb://me@host/", "me host", "me host"),
            ("mongodb://[me:password@host", "mongodb://[me:password@host", "*" * 27),  # is no address
        ]:
            with self.subTest(address):
                redact = Redactor(self.load(database=DATABASE | {"uri": address})[0])
                self.assertEqual(redact(text), redacted)

    def test_password_of_the_database_in_the_environment(self):
        with patch.dict(os.environ, PGPASSWORD="pass/word"):
            redact = Redactor(self.load()[0])
        self.assertEqual(redact("pass/word pass%2Fword fake-secret"), "********* *********** ***********")

    def test_password_of_the_paste_service(self):
        redact = Redactor(self.load(paste_url="https://me:password@example.com/")[0])
        self.assertEqual(redact("me:password@example.com"), "me:********@example.com")

    def test_secrets_of_features(self):
        features = [
            SecretSettings(api_key="sk-1", logins=[{"name": "me", "password": "word"}]),
            SecretSettings(headers={"Authorization": "sk-1-long"}),
            SecretSettings(),
        ]
        redact = Redactor(self.load()[0], features)
        self.assertEqual(redact("me word https://example.com Authorization"), "me **** https://example.com Authorization")
        self.assertEqual(redact("sk-1 sk-1-long"), "**** *********")  # not "****-long"

    def test_secret_in_an_address(self):
        redact = Redactor(self.load()[0], [SecretSettings(api_key="a/b+c= d")])
        for address in [
            "https://x.y/?key=a%2Fb%2Bc%3D+d", "https://x.y/?key=a%2Fb%2Bc%3D%20d", "https://x.y/a/b%2Bc%3D%20d",
        ]:
            with self.subTest(address):
                self.assertRegex(redact(f"no answer from {address} yet"), r"^no answer from https://x\.y/(\?key=)?\*+ yet$")

    def test_secrets_in_options_that_are_passed_on(self):
        redact = Redactor(self.load()[0], [PassingSettings(address="https://me:swordfish@host/", options={
            "extra_headers": {"Authorization": "Bearer abc-123", "X-Api-Key": "def-456", "X-Title": "whale-bot"},
            "extra_query": {"key": "jkl-012", "keyboard": "qwertyuiop"},
            "tools": [{"server": "https://host/", "access_token": "ghi-789"}],
            "max_tokens": 1000, "api_key": "short",
        })])
        self.assertEqual(
            redact("Bearer abc-123, def-456, whale-bot, jkl-012, qwertyuiop, host, me:swordfish, ghi-789, 1000, short"),
            "Bearer *******, *******, whale-bot, *******, qwertyuiop, host, me:*********, *******, 1000, short",
        )

    def test_text_of_an_exception(self):
        self.assertEqual(Redactor(self.load()[0])(ValueError("fake-secret 7")), "*********** 7")

    def test_passwords_in_other_addresses_are_hidden(self):
        redact = Redactor(self.load()[0], addresses=["postgresql://bot:hunter2@db/x", "mongodb://bot:p%40ss@db"])
        self.assertEqual(redact("hunter2 p%40ss p@ss fake-secret"), "******* ****** **** ***********")


class LogTests(ConfigTestCase):
    @contextlib.contextmanager
    def log(self, level, *handlers):
        """Set the log up, although it has these handlers already, and give what goes to stderr."""
        loggers = [logging.getLogger(name) for name in [None, "whaleyeah", "httpx", "httpx2", "psycopg.pool"]]
        before = [logger.level for logger in loggers]
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), patch.object(logging.getLogger(), "handlers", list(handlers)):
            try:
                set_up_log(level, Redactor(self.load()[0]))
                yield stderr
            finally:
                for logger, level_before in zip(loggers, before, strict=True):
                    logger.setLevel(level_before)

    def test_the_level_is_that_of_the_program(self):
        for level, program, library, talkative in [
            ("NOTSET", "DEBUG", "INFO", "WARNING"), ("DEBUG", "DEBUG", "INFO", "WARNING"), ("INFO", "INFO", "INFO", "WARNING"),
            ("WARNING", "WARNING", "WARNING", "WARNING"), ("ERROR", "ERROR", "ERROR", "ERROR"),
        ]:
            with self.subTest(level), self.log(logging.getLevelNamesMapping()[level]):
                for name, expected in {
                    "whaleyeah.app": program, "telegram.Bot": library, "openai": library,
                    "httpx": talkative, "httpx2": talkative, "psycopg.pool": talkative,
                }.items():
                    self.assertEqual(logging.getLevelName(logging.getLogger(name).getEffectiveLevel()), expected, name)

    def test_line_and_traceback_hide_secrets(self):
        with self.log(logging.INFO) as stderr:
            try:
                raise RuntimeError("GET /bot123456:fake-secret/x")
            except RuntimeError:
                logging.getLogger("a.library").warning("no %s", "fake-secret", exc_info=True)
        line, *traceback = stderr.getvalue().splitlines()
        self.assertRegex(line, r"^\[WARNING\] \d{4}-\d\d-\d\d \d\d:\d\d:\d\d - a\.library - no \*{11}$")
        self.assertEqual(traceback[0], "Traceback (most recent call last):")
        self.assertEqual(traceback[-1], "RuntimeError: GET /bot123456:***********/x")
        self.assertNotIn("fake-secret", stderr.getvalue())

    def test_other_handlers_are_removed(self):
        other = io.StringIO()
        with self.log(logging.INFO, logging.StreamHandler(other)) as stderr:
            logging.getLogger("a.library").warning("fake-secret")
        self.assertRegex(stderr.getvalue(), r" - a\.library - \*{11}\n$")
        self.assertEqual(other.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
