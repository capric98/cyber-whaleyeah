"""Check how the bot starts and stops, and what a feature may rely on."""

import asyncio
import signal
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from telegram import Update
from telegram.ext import Application, JobQueue, TypeHandler, Updater
from telegram.request import HTTPXRequest

from fake_bot import BotTestCase
from fake_features import EchoSettings, create_echo, known_feature
from fake_server import FakeDatabase, configured
from fake_telegram import GROUP, flood, message, shown
from whaleyeah import app
from whaleyeah.__main__ import main, prepare
from whaleyeah.config import FeatureSettings
from whaleyeah.feature import JOBS, Feature
from whaleyeah.tg.access import Administrators
from whaleyeah.tg.commands import NON_ASCII, Command


WEBHOOK = {"webhook": "https://bot.example.com/path", "listen": "127.0.0.1:8443", "secret": "webhook-password"}
# What closes when the bot stops, after the updater and the handlers.
RESOURCES = ["second", "first", "administrators", "application", "connection", "connection", "HTTP client", "database"]


def stop_the_bot():
    signal.raise_signal(signal.SIGTERM)


class StartAndStopTests(BotTestCase):
    """Run the whole program. These tests are no coroutines, because the program starts an event loop itself."""

    def setUp(self):
        super().setUp()
        self.closed = []
        for owner, method, name in [
            (Updater, "stop", "updater"),
            (Application, "stop", "handlers"),
            (Administrators, "__aexit__", "administrators"),
            (Application, "shutdown", "application"),
            (HTTPXRequest, "shutdown", "connection"),
            (httpx.AsyncClient, "__aexit__", "HTTP client"),
            (FakeDatabase, "__aexit__", "database"),
        ]:
            self.enterContext(patch.object(owner, method, self.recorded(name, getattr(owner, method))))
        for name in ["first", "second"]:
            self.enterContext(known_feature(name, self.feature_that_records(name), settings=FeatureSettings))
        self.plugins = {"first": {}, "second": {}}

    def recorded(self, name, method):
        async def close(*args):
            self.closed.append(name)
            return await method(*args)
        return close

    def feature_that_records(self, name):
        async def create(settings, services):
            async def close():
                self.closed.append(name)
            return Feature(close=close)
        return create

    def run_program(self, **settings):
        self.closed.clear()
        with configured(self.telegram, self.log, **settings) as path:
            main(["run", "-c", str(path)])

    def fail_program(self, **settings):
        """Run the program, which has to fail, and return what it logged."""
        self.telegram.on_poll = stop_the_bot  # If it does not fail, do not wait for it forever.
        with self.assertRaises(SystemExit) as stopped:
            self.run_program(**settings)
        self.assertEqual(stopped.exception.code, 1)
        log = self.log.getvalue()
        self.log.seek(0)
        self.log.truncate()  # An error in the log would fail the test.
        self.assertRegex(log, r"\[CRITICAL\].*The bot stopped because of an error\nTraceback")
        self.assertNotIn("fake-secret", log)
        return log

    def test_signal_closes_everything_in_reverse_order(self):
        for signum in [signal.SIGTERM, signal.SIGINT]:
            with self.subTest(signal=signum.name):
                self.telegram.on_poll = lambda: signal.raise_signal(signum)
                self.run_program(plugins=self.plugins)
                self.assertEqual(self.closed, ["updater", "handlers", *RESOURCES])

    def test_signal_during_the_start(self):
        """Then the bot does not ask Telegram for anything more, and does not use the history."""
        async def stop_here(*_):
            stop_the_bot()
            await asyncio.sleep(0.1)  # The event loop notices the signal in its next round.
            return Feature()

        for step, patcher, closed, calls in [
            ("database", patch.object(app, "check_status", stop_here), ["database"], []),
            ("features", known_feature("third", stop_here, settings=FeatureSettings), RESOURCES, ["getMe"]),
        ]:
            with self.subTest(step), patcher, patch.object(app, "begin_use") as begin_use:
                self.telegram.calls.clear()
                self.run_program(plugins=self.plugins | ({"third": {}} if step == "features" else {}))
                self.assertEqual(self.closed, closed)
                self.assertEqual([method for method, _ in self.telegram.calls], calls)
                begin_use.assert_not_called()

    def test_failed_start_closes_what_was_opened(self):
        broken = {"side_effect": RuntimeError("out of order")}
        for name, patcher, closed in [
            ("database", patch.object(app, "check_status", **broken), ["database"]),
            ("bot", patch.object(app, "build_application", **broken), ["HTTP client", "database"]),
            ("jobs", patch.object(JobQueue, "start", **broken), RESOURCES),
        ]:
            with self.subTest(name), patcher:
                log = self.fail_program(plugins=self.plugins)
                self.assertTrue(log.endswith("\nRuntimeError: out of order\n"), log)  # and no other error behind it
                self.assertEqual(self.closed, closed)

    def test_bot_stops_if_telegram_rejects_it(self):
        for method, error, settings, logged, closed in [
            ("getMe", "Unauthorized", {}, r"The token `123456:\*{11}` was rejected", RESOURCES[3:]),
            ("deleteWebhook", "Bad Request: no polling", {}, "No polling", ["handlers", *RESOURCES]),
            ("getUpdates", "Unauthorized", {}, "InvalidToken", ["updater", "handlers", *RESOURCES]),
            ("setWebhook", "Bad Request: bad webhook", WEBHOOK, "Bad webhook", ["handlers", *RESOURCES]),
        ]:
            with self.subTest(method):
                self.telegram.errors = {method: error}
                self.assertRegex(self.fail_program(plugins=self.plugins, **settings), logged)
                self.assertEqual(self.closed, closed)

    def test_failed_close_does_not_keep_the_others_open(self):
        async def create(settings, services):
            return Feature(close=AsyncMock(side_effect=RuntimeError("still busy")))

        self.telegram.on_poll = stop_the_bot
        with known_feature("busy", create, settings=FeatureSettings):
            self.run_program(plugins={**self.plugins, "busy": {}})
        self.assertEqual(self.closed, ["updater", "handlers", *RESOURCES])
        self.assertRegex(self.log.getvalue(), r"(?s)\[WARNING\][^\n]*plugins\.busy.*still busy")

    def test_complaints_are_logged_before_telegram_is_asked(self):
        self.telegram.errors = {"getMe": "Unauthorized"}
        log = self.fail_program(plugins={"first": {"colour": "fake-secret"}, "none": {}}, tokens="fake-secret")
        self.assertRegex(log, (
            r"^\[WARNING\] [^\n]* tokens: unknown key\n"
            r"\[WARNING\] [^\n]* plugins\.first\.colour: unknown key\n"
            r"\[WARNING\] [^\n]* plugins\.none: there is no such feature[^\n]*\n"
            r"(?s:.*)\[CRITICAL\]"
        ))

    def test_configuration_is_expected_at_the_root(self):
        with self.assertRaisesRegex(SystemExit, r"cannot be read.*'/config\.json'"):
            main(["run"])

    def test_command_is_mandatory(self):
        with patch("sys.stderr", self.log), self.assertRaises(SystemExit) as stopped:
            main([])
        self.assertEqual(stopped.exception.code, 2)


class CommandNameTests(BotTestCase):
    def test_all_commands_are_known_without_a_running_bot(self):
        plugins = {
            "openai": {"api_key": "key", "model": "gpt"}, "gemini": {"api_key": "key", "command": "Ask"},
            "claude": {"__module_name__": "openai_compatible", "api_key": "key", "model": "sonnet"},
            "saucenao": {"api_key": "key"}, "echo": {},
        }
        with known_feature("echo"), configured(self.telegram, self.log, plugins=plugins) as path:
            _, entries, _ = prepare(path)
        self.assertEqual(
            app.answered_commands(entries),
            {"start", "help", "openai", "ask", "claude", "saucenao", "echo", NON_ASCII},
        )


class RunningTests(BotTestCase):
    async def test_accepted_update_is_finished_before_the_bot_stops(self):
        await self.start_bot()
        storing, finish = asyncio.Event(), asyncio.Event()
        save = self.history.save

        async def save_slowly(versions):
            storing.set()
            await finish.wait()
            await save(versions)

        with patch.object(self.history, "save", save_slowly):
            async with asyncio.timeout(5):
                self.queue("message", message("hello"))
                await storing.wait()
                stop_the_bot()
                while self.application.updater.running:
                    await asyncio.sleep(0.01)
            await asyncio.sleep(0.05)
            self.assertFalse(self.running.done())
            finish.set()
            async with asyncio.timeout(5):
                await self.running
        self.assertEqual([version.text for version in self.stored()], ["hello"])
        self.assertEqual(self.telegram.updates, [])  # Telegram would send them again.

    async def test_no_job_begins_while_the_bot_stops(self):
        runs, stalled, busy, finish = [], asyncio.Event(), asyncio.Event(), asyncio.Event()

        def stall():
            if not stalled.is_set():
                stalled.set()
                raise flood(0)  # PTB waits for half a second more than it has to, and the updater does not stop before.

        async def create(settings, services):
            async def work():
                if stalled.is_set():
                    runs.append(None)
                    stop_the_bot()  # The next run is due while the bot stops.
            return Feature(job=work)

        async def save_slowly(versions):
            busy.set()
            await finish.wait()

        with known_feature("clock", create, settings=FeatureSettings, registry=JOBS):
            await self.start_bot(jobs={"clock": {"type": "repeating", "interval": 0.05, "first": 0.01}})
        self.telegram.on_poll = stall
        with patch.object(self.history, "save", save_slowly):
            async with asyncio.timeout(5):
                self.queue("message", message("hello"))
                await busy.wait()
                while self.application.running:
                    await asyncio.sleep(0.01)
            await asyncio.sleep(0.1)
            finish.set()
            async with asyncio.timeout(5):
                await self.running
        self.assertEqual(len(runs), 1)

    async def test_network_error_while_polling_is_one_line_in_the_log(self):
        await self.start_bot()
        self.telegram.errors["getUpdates"] = "Bad Request: try again"
        self.queue("message", message("hello"))  # The bot takes this, and asks again.
        async with asyncio.timeout(5):
            while "Try again" not in self.log.getvalue():
                await asyncio.sleep(0.01)
        self.assertRegex(self.log.getvalue(), r"\[WARNING\].*Could not ask Telegram for updates: BadRequest: Try again\n")
        self.assertNotIn("Traceback", self.log.getvalue())
        del self.telegram.errors["getUpdates"]
        self.assertEqual(len(await self.send("/help")), 1)


class FeatureTests(BotTestCase):
    async def test_first_entry_answers_and_help_lists_all(self):
        with known_feature("echo"), known_feature("other"):
            await self.start_bot(plugins={"echo": {}, "a<b": {"__module_name__": "other", "command": "echo"}})
        [reply] = await self.send("/Echo@whale_bot  one\ntwo ")
        self.assertEqual((reply["chat_id"], reply["text"]), (GROUP["id"], "echo: one\ntwo"))
        [reply] = await self.send("/help")
        self.assertEqual(shown(reply), "Enabled Plugins:\n⦁ echo\n⦁ a<b\n⦁ iwaku")

    async def test_edited_start_is_answered(self):
        await self.start_bot()
        [reply] = await self.send("/start", kind="edited_message")
        self.assertEqual(shown(reply), "Hello World!")

    async def test_handler_answers_and_observer_sees_everything(self):
        handled, observed, observed_too = [], [], []

        def collector(updates):
            async def collect(update, context):
                updates.append(update.effective_message.text)
            return TypeHandler(Update, collect)

        async def create(settings, services):
            echo = await create_echo(settings, services)
            observers = collector(observed), collector(observed_too)
            return Feature(commands=echo.commands, handlers=(collector(handled),), observers=observers)

        with known_feature("echo", create):
            await self.start_bot(plugins={"echo": {}})
        for text in ["/start", "/echo", "hello"]:
            await self.send(text)
        self.assertEqual(handled, ["hello"])
        self.assertEqual(observed, ["/start", "/echo", "hello"])
        self.assertEqual(observed_too, observed)
        self.assertEqual([version.text for version in self.stored()], ["hello"])  # another observer

    async def test_feature_that_fails_is_disabled(self):
        closed = AsyncMock()

        async def fail(settings, services):
            raise RuntimeError(f"no access with {settings.api_key.get_secret_value()}")

        async def answer_another_command(settings, services):
            return Feature(commands=(Command("else", AsyncMock()),), close=closed)

        with known_feature("broken", fail), known_feature("wrong", answer_another_command), known_feature("echo"):
            await self.start_bot(plugins={
                "broken": {"command": "broken", "api_key": "hunter2"}, "wrong": {"command": "wrong"}, "echo": {},
            })
        self.assertRegex(self.log.getvalue(), (
            r"\[WARNING\].*plugins\.broken: disabled because of RuntimeError: no access with \*{7}\n"
        ))
        self.assertRegex(self.log.getvalue(), r"\[WARNING\].*plugins\.wrong: disabled because of ValueError: ")
        self.assertEqual(await self.send("/else"), [])
        self.assertEqual(len(await self.send("/echo")), 1)
        [reply] = await self.send("/help")
        self.assertEqual(shown(reply), "Enabled Plugins:\n⦁ echo\n⦁ iwaku")
        await self.stop_bot()
        closed.assert_awaited_once_with()

    async def test_job_runs_as_the_configuration_says(self):
        ran = asyncio.Event()

        async def create(settings, services):
            async def work():
                ran.set()
            return Feature(job=work)

        with known_feature("clock", create, settings=FeatureSettings, registry=JOBS):
            # On a busy computer, the start may take longer than until the first run, which is then left out.
            await self.start_bot(jobs={"clock": {"type": "repeating", "interval": 0.5, "first": 0.01}})
        async with asyncio.timeout(5):
            await ran.wait()
        [job] = self.application.job_queue.jobs()
        self.assertEqual((job.name, job.trigger.interval.total_seconds()), ("jobs.clock", 0.5))
        self.assertNotIn("clock", shown((await self.send("/help"))[0]))

    async def test_services_know_the_bot_and_its_commands(self):
        async def create(settings, services):
            self.services = services
            return await create_echo(settings, services)

        self.websites["example.com"] = lambda request: httpx.Response(200, text="hi")
        with known_feature("echo", create, settings=EchoSettings):
            await self.start_bot(plugins={
                "echo": {},
                "openai": {"api_key": "key", "model": "model", "whitelist_chat": [GROUP["id"]]},
                "gpt": {"__module_name__": "openai_compatible", "api_key": "key", "model": "model", "whitelist_chat": []},
            })
        services = self.services
        self.assertEqual((services.bot, services.job_queue), (self.application.bot, self.application.job_queue))
        self.assertEqual((await services.http.get("https://example.com")).text, "hi")
        self.assertEqual(services.redact(RuntimeError("fake-secret")), "***********")
        for text, known in [
            ("/start", True), ("/echo@whale_bot", True), ("/openai", True), ("/gpt", True),
            ("/echo@other_bot", False), ("/openai_compatible", False), ("hello", False),
        ]:
            with self.subTest(text=text):
                update = Update.de_json({"update_id": 1, "message": message(text)}, self.application.bot)
                self.assertEqual(services.commands.find(update) is not None, known)


if __name__ == "__main__":
    unittest.main()
