"""Run a copy of control.sh with a fake docker."""

import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


SCRIPT = Path(__file__).parents[1] / "control.sh"
# Everything that the script finds in PATH besides docker. A real docker must never be among it.
TOOLS = ["bash", "cat", "dirname", "id"]
FOLLOW_LOG = ["compose", "logs", "--tail", "100", "--follow", "whaleyeah"]
RECORD_CALL = """
import json, os, sys
with open({calls!r}, "a") as file:
    ids = [os.environ.get("MYUID"), os.environ.get("MYGID")]
    file.write(json.dumps({{"arguments": sys.argv[1:], "folder": os.getcwd(), "ids": ids}}) + "\\n")
"""


class ControlTestCase(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name).resolve()
        self.project = self.folder / "the project"
        self.project.mkdir()
        shutil.copy(SCRIPT, self.project)
        self.programs = self.folder / "programs"
        self.programs.mkdir()
        for tool in TOOLS:
            (self.programs / tool).symlink_to(shutil.which(tool, path=os.defpath))
        self.set_docker("")

    def set_docker(self, behavior):
        """Let docker record its call and then run this Python code."""
        code = self.folder / "docker.py"
        code.write_text(RECORD_CALL.format(calls=str(self.folder / "calls")) + behavior)
        docker = self.programs / "docker"
        docker.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -IS {shlex.quote(str(code))} "$@"\n')
        docker.chmod(0o755)

    def calls(self):
        """Return what docker was called with since the last look."""
        file = self.folder / "calls"
        if not file.exists():
            return []
        calls = [json.loads(line) for line in file.read_text().splitlines()]
        file.unlink()
        return calls

    def commands(self):
        return [call["arguments"] for call in self.calls()]

    def control(self, *arguments, **environment):
        """Call the script as cron does: from another directory, with a short PATH and without a terminal."""
        return subprocess.run(
            [self.project / "control.sh", *arguments], cwd=self.folder, env={"PATH": str(self.programs), **environment},
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20,
        )


class CommandTests(ControlTestCase):
    def test_restart_and_build_touch_only_the_bot_and_follow_its_log(self):
        restart = ["compose", "restart", "--no-deps", "whaleyeah"]
        build = ["compose", "up", "-d", "--build", "--no-deps", "whaleyeah"]
        for arguments, expected in [
            ([], [restart, FOLLOW_LOG]),
            (["restart"], [restart, FOLLOW_LOG]),
            (["--no-logs"], [restart]),
            (["restart", "--no-logs"], [restart]),
            (["build"], [build, FOLLOW_LOG]),
            (["build", "--no-logs"], [build]),
        ]:
            with self.subTest(arguments=arguments):
                self.assertEqual(self.control(*arguments).returncode, 0)
                self.assertEqual(self.commands(), expected)

    def test_logs_and_status(self):
        self.assertEqual(self.control("logs").returncode, 0)
        self.assertEqual(self.commands(), [FOLLOW_LOG])
        self.assertEqual(self.control("status").returncode, 0)
        self.assertEqual(self.commands(), [["compose", "ps", "--all"]])

    def test_a_failure_ends_the_script_with_its_exit_code(self):
        self.set_docker("sys.exit(5)")
        for command in ["restart", "build", "logs", "status"]:
            with self.subTest(command=command):
                self.assertEqual(self.control(command).returncode, 5)
                self.assertEqual(len(self.calls()), 1)

    def test_a_failure_of_the_log_is_not_hidden_by_the_success_before_it(self):
        self.set_docker('sys.exit(6 if "logs" in sys.argv else 0)')
        for command in ["restart", "build"]:
            with self.subTest(command=command):
                self.assertEqual(self.control(command).returncode, 6)
                self.assertEqual(len(self.calls()), 2)

    def test_compose_always_runs_in_the_project_with_the_ids_of_this_account(self):
        own = [str(os.getuid()), str(os.getgid())]
        for command in ["restart", "build", "logs", "status"]:
            for given, expected in [({}, own), ({"MYUID": "12", "MYGID": "34"}, ["12", "34"])]:
                with self.subTest(command=command, given=given):
                    self.control(command, **given)
                    seen = {(call["folder"], *call["ids"]) for call in self.calls()}
                    self.assertEqual(seen, {(str(self.project), *expected)})

    def test_wrong_arguments_do_nothing(self):
        for arguments in [["stop"], ["restart", "--force"], ["logs", "--no-logs"], ["status", "--no-logs"]]:
            with self.subTest(arguments=arguments):
                done = self.control(*arguments)
                self.assertEqual(done.returncode, 2)
                self.assertNotEqual(done.stderr, "")
                self.assertEqual(self.calls(), [])

    def test_only_the_help_works_without_docker(self):
        (self.programs / "docker").unlink()
        for arguments in [["--help"], ["help"], ["build", "-h"]]:
            with self.subTest(arguments=arguments):
                done = self.control(*arguments)
                self.assertEqual(done.returncode, 0)
                for command in ["restart", "build", "logs", "status"]:
                    self.assertRegex(done.stdout, rf"(?m)^  {command} ")
        done = self.control("status")
        self.assertEqual(done.returncode, 1)
        self.assertIn("Docker is required", done.stderr)


if __name__ == "__main__":
    unittest.main()
