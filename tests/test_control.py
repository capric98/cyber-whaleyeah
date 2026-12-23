"""Run a copy of control.sh with a fake docker."""

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


SCRIPT = Path(__file__).parents[1] / "control.sh"
# Everything that the script finds in PATH besides docker. A real docker must never be among it.
TOOLS = ["bash", "cat", "date", "dirname", "grep", "id", "mkdir", "mv", "rm"]
FOLLOW_LOG = ["compose", "logs", "--tail", "100", "--follow", "whaleyeah"]
RECORD_CALL = """
import json, os, subprocess, sys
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
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20, umask=0o022,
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

    def test_each_id_comes_from_the_environment_or_the_env_file_or_this_account(self):
        uid, gid = str(os.getuid()), str(os.getgid())
        both = "POSTGRES_PASSWORD=x\nMYUID=12\nMYGID=34\n"
        # Compose takes a value from .env only if the variable is not in the environment at all: None.
        for file, given, expected in [
            (None, {"MYUID": "", "MYGID": ""}, [uid, gid]),
            (None, {"MYUID": "56"}, ["56", gid]),
            (None, {"MYGID": "78"}, [uid, "78"]),
            (both, {}, [None, None]),
            (both, {"MYUID": "", "MYGID": ""}, [None, None]),
            (both, {"MYUID": "56"}, ["56", None]),
            (both, {"MYGID": "78"}, [None, "78"]),
            (both, {"MYUID": "56", "MYGID": "78"}, ["56", "78"]),
            ("MYUID=0\nMYGID=0\n", {}, [None, None]),
            ("MYUID=12\n", {}, [None, gid]),
            ("MYGID=34\n", {}, [uid, None]),
            ("MYUID=\nMYGID=\n", {}, [uid, gid]),
            ("# MYUID=12\nOTHER_MYGID=34\n", {}, [uid, gid]),
        ]:
            with self.subTest(file=file, given=given):
                env_file = self.project / ".env"
                env_file.unlink(missing_ok=True)
                if file is not None:
                    env_file.write_text(file)
                done = self.control("build", "--no-logs", **given)
                self.assertEqual((done.returncode, done.stdout, done.stderr), (0, "", ""))
                self.assertEqual([call["ids"] for call in self.calls()], [expected])

    def test_wrong_arguments_do_nothing(self):
        for arguments in [
            ["stop"], ["restart", "--force"], ["logs", "--no-logs"], ["status", "--no-logs"], ["backup", "--no-logs"],
        ]:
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
                for command in ["restart", "build", "logs", "status", "backup"]:
                    self.assertRegex(done.stdout, rf"(?m)^  {command} ")
        done = self.control("status")
        self.assertEqual(done.returncode, 1)
        self.assertIn("Docker is required", done.stderr)


class BackupTests(ControlTestCase):
    def setUp(self):
        super().setUp()
        self.backups = self.project / "data/backup"

    def saved(self):
        """Return the content of every file in the directory, also of unfinished ones."""
        return {path.name: path.read_text() for path in self.backups.iterdir()}

    def stop_the_clock(self):
        date = self.programs / "date"
        date.unlink()
        date.write_text("#!/bin/sh\necho 20261223-040000\n")
        date.chmod(0o755)

    def test_the_dump_is_saved_only_for_this_account(self):
        self.set_docker("sys.stdout.buffer.write(bytes(range(256)) * 1000)")
        zone = timezone(timedelta(hours=5))
        started = datetime.now(zone).replace(microsecond=0)
        done = self.control("backup", TZ="LOCAL-5")
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        self.assertEqual(self.commands(), [[
            "compose", "exec", "-T", "whaleyeah-postgres", "pg_dump", "-Fc", "-U", "whaleyeah", "-d", "whaleyeah",
        ]])
        [dump] = self.backups.iterdir()
        self.assertEqual(dump.read_bytes(), bytes(range(256)) * 1000)
        named = datetime.strptime(dump.name, "whaleyeah-%Y%m%d-%H%M%S.dump").replace(tzinfo=zone)
        self.assertTrue(started <= named <= datetime.now(zone))
        self.assertEqual(done.stdout, f"Saved {dump}\n")
        modes = [oct(path.stat().st_mode & 0o777) for path in [self.project / "data", self.backups, dump]]
        self.assertEqual(modes, ["0o700", "0o700", "0o600"])

    def test_an_unfinished_dump_does_not_look_like_a_dump(self):
        self.set_docker("""
print("half", flush=True)
for file in os.scandir("data/backup"):
    print(file.name, file.stat().st_ino, file=sys.stderr)
""")
        done = self.control("backup")
        self.assertEqual(done.returncode, 0)
        name, inode = done.stderr.split()
        self.assertFalse(name.endswith(".dump"), name)
        # The dump is that same file under a new name. A copy could be seen, or left behind, half written.
        [dump] = self.backups.iterdir()
        self.assertEqual(dump.stat().st_ino, int(inode))

    def test_a_failed_dump_leaves_nothing_behind(self):
        self.backups.mkdir(parents=True)
        (self.backups / "whaleyeah-20261222-040000.dump").write_text("yesterday")
        self.set_docker('print("half", flush=True); sys.exit(3)')
        done = self.control("backup")
        self.assertEqual((done.returncode, done.stdout), (1, ""))
        self.assertIn("The backup failed", done.stderr)
        self.assertEqual(self.saved(), {"whaleyeah-20261222-040000.dump": "yesterday"})

    def test_an_interrupted_backup_leaves_nothing_behind(self):
        for number in [signal.SIGINT, signal.SIGTERM, signal.SIGHUP]:
            with self.subTest(signal=number.name):
                # Tests that run in the background may ignore the signal, and the script would inherit that.
                self.addCleanup(signal.signal, number, signal.signal(number, signal.SIG_DFL))
                # Docker itself reports success, as a program may that handles Ctrl+C.
                self.set_docker(f'print("half", flush=True); os.kill(os.getppid(), {int(number)})')
                self.assertNotEqual(self.control("backup").returncode, 0)
                self.assertEqual(self.saved(), {})

    def test_a_second_backup_does_not_replace_one_from_the_same_second(self):
        self.stop_the_clock()
        self.set_docker('print("first")')
        self.assertEqual(self.control("backup").returncode, 0)
        self.set_docker('print("second")')
        done = self.control("backup")
        self.assertEqual(done.returncode, 1)
        self.assertIn("already exists", done.stderr)
        self.assertEqual(self.saved(), {"whaleyeah-20261223-040000.dump": "first\n"})

    def test_a_second_backup_does_not_disturb_a_running_one_from_the_same_second(self):
        self.stop_the_clock()
        self.set_docker("""
if "SECOND" in os.environ:
    print("second")
else:
    print("first,", flush=True)
    second = subprocess.run(["./control.sh", "backup"], env={**os.environ, "SECOND": "1"}, stdout=subprocess.PIPE)
    print("still first; the second ended with", second.returncode)
""")
        self.assertEqual(self.control("backup").returncode, 0)
        self.assertEqual(self.saved(), {
            "whaleyeah-20261223-040000.dump": "first,\nstill first; the second ended with 1\n",
        })

    def test_nothing_happens_without_docker(self):
        (self.programs / "docker").unlink()
        done = self.control("backup")
        self.assertEqual(done.returncode, 1)
        self.assertIn("Docker is required", done.stderr)
        self.assertFalse((self.project / "data").exists())


if __name__ == "__main__":
    unittest.main()
