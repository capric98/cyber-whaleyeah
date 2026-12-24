"""Check which features a configuration enables, and what is said about its mistakes."""

import unittest
from unittest.mock import patch

from pydantic import SecretStr

from fake_features import known_feature
from whaleyeah import feature
from whaleyeah.config import FeatureSettings, Settings
from whaleyeah.feature import JOBS, read_entries


SECRET = "hunter2-hunter2"


class JobSettings(FeatureSettings):
    room: int
    password: SecretStr = SecretStr("")


class EntryTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(known_feature("echo"))
        self.enterContext(known_feature("other"))
        self.enterContext(known_feature("clock", settings=JobSettings, registry=JOBS))

    def read(self, **settings):
        database = {"uri": "postgresql://127.0.0.1/whaleyeah", "IWAKU_GROUP_ID": -1001145141919}
        return read_entries(Settings.model_validate({"token": "1:a", "database": database, **settings}))

    def complaints(self, **settings):
        """Return what is said about a configuration, and check that only what is always enabled is left of it."""
        entries, complaints = self.read(**settings)
        self.assertEqual([entry.key for entry in entries], ["basics", "history", "megaphone"])
        self.assertNotIn(SECRET, "\n".join(complaints))
        return complaints

    def test_entries_keep_their_order(self):
        entries, complaints = self.read(
            jobs={"clock": {"type": "repeating", "interval": 60, "settings": {"room": 5}}},
            plugins={"other": {"command": "other"}, "second": {"__module_name__": "echo"}, "echo": {"api_key": SECRET}},
        )
        self.assertEqual(complaints, [])
        self.assertEqual(
            [(entry.key, entry.listed_as) for entry in entries],
            [("basics", None), ("plugins.other", "other"), ("plugins.second", "second"), ("plugins.echo", "echo"),
             ("history", "iwaku"), ("megaphone", None), ("jobs.clock", None)],
        )
        echo, *_, clock = entries[3:]
        self.assertEqual(echo.settings.api_key.get_secret_value(), SECRET)
        self.assertEqual(clock.settings.room, 5)
        self.assertEqual((clock.schedule.method, clock.schedule.model_extra), ("run_repeating", {"interval": 60}))

    def test_command_is_the_configured_one_or_that_of_the_entry_or_the_default(self):
        for name, values, command in [
            ("echo", {}, "echo"),
            ("echo", {"command": "Say_2"}, "say_2"),
            ("Parrot", {"__module_name__": "echo"}, "parrot"),
            ("parrot", {"__module_name__": "echo", "command": "say"}, "say"),
        ]:
            with self.subTest(name=name, values=values):
                entries, complaints = self.read(plugins={name: values})
                self.assertEqual(complaints, [])
                self.assertEqual(entries[1].settings.command_names, (command,))

    def test_command_has_to_be_possible_in_telegram(self):
        for command in ["", "/say", "say-it", "说", "say\n", "x" * 33, 7, None]:
            with self.subTest(command=command):
                [complaint] = self.complaints(plugins={"echo": {"command": command}})
                self.assertRegex(complaint, r"^plugins\.echo\.command: must consist of 1 to 32 letters")
        self.assertEqual(self.read(plugins={"echo": {"command": "x" * 32}})[1], [])

    def test_feature_without_a_command_gets_none(self):
        with known_feature("silent", settings=FeatureSettings):
            entries, complaints = self.read(plugins={"quiet": {"__module_name__": "silent"}})
            self.assertEqual((entries[1].settings.command_names, complaints), ((), []))

    def test_name_that_no_feature_has(self):
        self.assertRegex("\n".join(self.complaints(
            plugins={"ecko": {"api_key": SECRET}, "mine": {"__module_name__": SECRET}, "yours": {"__module_name__": ["echo"]}},
            jobs={"echo": {"type": "once"}},
        )), (
            r"^plugins\.ecko: there is no such feature, only [^\n]*\becho\b[^\n]*\n"
            r"plugins\.mine\.__module_name__: there is no such feature, only [^\n]*\n"
            r"plugins\.yours\.__module_name__: there is no such feature, only [^\n]*\n"
            r"jobs\.echo: there is no such feature, only [^\n]*\bclock\b[^\n]*$"
        ))

    def test_job_that_is_gone_is_explained(self):
        """Its entry in an old configuration is no typo, whatever it contains."""
        for values in [{"type": "repeating", "interval": 600, "settings": {"chat_id": [SECRET]}}, None]:
            with self.subTest(values=values):
                [complaint] = self.complaints(jobs={"pizzint": values})
                self.assertRegex(complaint, r"^jobs\.pizzint: this job is gone, because www\.pizzint\.watch .*Remove the entry$")

    def test_mistake_disables_only_its_entry(self):
        entries, complaints = self.read(
            plugins={"echo": {"command": SECRET}, "other": {}},
            jobs={"clock": {"type": "once", "when": 5, "settings": {"room": SECRET}}},
        )
        self.assertEqual([entry.key for entry in entries], ["basics", "plugins.other", "history", "megaphone"])
        self.assertEqual([complaint.partition(": ")[0] for complaint in complaints], [
            "plugins.echo.command", "jobs.clock.settings.room",
        ])
        self.assertNotIn(SECRET, "\n".join(complaints))

    def test_entry_has_to_be_an_object(self):
        for values in [None, SECRET, [SECRET], 7]:
            with self.subTest(values=values):
                plugin, job = self.complaints(plugins={"echo": values}, jobs={"clock": values})
                self.assertRegex(plugin, r"^plugins\.echo: ")
                self.assertRegex(job, r"^jobs\.clock: ")

    def test_unknown_key_disables_nothing(self):
        entries, complaints = self.read(
            plugins={"echo": {"apikey": SECRET}},
            jobs={"clock": {"type": "once", "when": 5, "settings": {"room": 5, "rooms": [SECRET]}}},
        )
        self.assertEqual([entry.key for entry in entries], ["basics", "plugins.echo", "history", "megaphone", "jobs.clock"])
        self.assertEqual(complaints, ["plugins.echo.apikey: unknown key", "jobs.clock.settings.rooms: unknown key"])

    def test_schedule_has_to_suit_its_type(self):
        for schedule, complaint in [
            ({}, r"^jobs\.clock\.type: "),
            ({"type": SECRET}, r"^jobs\.clock\.type: "),
            ({"type": "repeating"}, r"^jobs\.clock: .*'interval'"),
            ({"type": "once", "when": 5, "interval": SECRET}, r"^jobs\.clock: .*'interval'"),
            ({"type": "once", "when": 5, "callback": SECRET}, r"^jobs\.clock: .*'callback'"),
        ]:
            with self.subTest(schedule=schedule):
                [line] = self.complaints(jobs={"clock": {**schedule, "settings": {"room": 5}}})
                self.assertRegex(line, complaint)

    def test_second_entry_for_a_command_is_named(self):
        entries, complaints = self.read(plugins={
            "echo": {}, "other": {"command": "ECHO"}, "mine": {"__module_name__": "echo", "command": "help"},
        })
        self.assertEqual(  # The first one answers.
            [entry.key for entry in entries],
            ["basics", "plugins.echo", "plugins.other", "plugins.mine", "history", "megaphone"],
        )
        self.assertEqual(complaints, [
            "plugins.other.command: plugins.echo already answers this command",
            "plugins.mine.command: basics already answers this command",
        ])

    def test_only_what_is_enabled_is_imported(self):
        with patch.object(feature, "import_module", wraps=feature.import_module) as load:
            self.read(plugins={"echo": {}})
        self.assertEqual(
            [call.args[0] for call in load.call_args_list],
            [".features.basics", ".features.fake_echo", ".features.history", ".features.megaphone"],
        )

    def test_feature_that_cannot_be_imported_is_disabled(self):
        with patch.dict(feature.PLUGINS, {"broken": "no_such_module"}):
            entries, [complaint] = self.read(plugins={"broken": {}, "echo": {}})
        self.assertEqual([entry.key for entry in entries], ["basics", "plugins.echo", "history", "megaphone"])
        self.assertRegex(complaint, r"^plugins\.broken: cannot be loaded because of ModuleNotFoundError: .*no_such_module")


if __name__ == "__main__":
    unittest.main()
