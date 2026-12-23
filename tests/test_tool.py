"""Check how the command line tools end, and what they show of errors."""

import contextlib
import io
import unittest
from unittest.mock import patch

import psycopg

from whaleyeah import tool
from whaleyeah.storage.status import NotReady
from whaleyeah.tool import Ids, Problem, Progress, duration, run_tool


def hide(text):
    return text.replace("hunter2", "*******")


class ToolTests(unittest.TestCase):
    def run_tool(self, work):
        """Return the exit code and the output."""
        output = io.StringIO()
        with contextlib.redirect_stdout(output), self.assertRaises(SystemExit) as end:
            run_tool(work, hide)
        return end.exception.code, output.getvalue()

    def run_failing(self, error):
        async def work():
            raise error
        return self.run_tool(work())

    def test_exit_code(self):
        async def work(result):
            return result

        self.assertEqual(self.run_tool(work(True)), (0, "Finished after 0 s.\n"))
        for result in (False, None):
            self.assertEqual(self.run_tool(work(result)), (1, "Failed after 0 s.\n"))

    def test_expected_errors_are_explained(self):
        for error in (Problem("do this, hunter2"), NotReady("do this, hunter2")):
            self.assertEqual(self.run_failing(error), (1, "do this, *******\nFailed after 0 s.\n"))
        for error, text in (
            (psycopg.OperationalError("connection to hunter2 refused"), "PostgreSQL failed: connection to ******* refused"),
            (TimeoutError("locked for a minute"), "too long: locked for a minute"),
            (TimeoutError(), "too long: the database did not answer in time"),
        ):
            with self.subTest(text):
                code, output = self.run_failing(error)
                self.assertEqual(code, 1)
                self.assertIn(text, output)
                self.assertNotIn("Error", output)

    def test_unexpected_errors_do_not_show_their_text(self):
        async def work():
            try:
                raise ValueError("chat text 1")
            except ValueError:
                raise psycopg.errors.CheckViolation("chat text 2")

        code, output = self.run_tool(work())
        self.assertEqual(code, 1)
        self.assertNotRegex(output, "chat text [12]$|: chat text")
        for shown in ("test_tool.py", "in work", "\nCheckViolation 23514\n", "\nValueError\n"):
            self.assertIn(shown, output)

    def test_interruption(self):
        async def work():
            raise KeyboardInterrupt

        self.assertEqual(self.run_tool(work()), (1, "Interrupted.\nFailed after 0 s.\n"))


class WordingTests(unittest.TestCase):
    def test_duration(self):
        for seconds, text in ((0.4, "0 s"), (59.4, "59 s"), (59.6, "1 min 0 s"), (3725, "62 min 5 s")):
            self.assertEqual(duration(seconds), text)

    def test_id_list(self):
        ids = Ids()
        self.assertEqual((len(ids), bool(ids)), (0, False))
        for number in range(1051):
            ids.add(number)
            if number == 1:
                self.assertEqual(str(ids), "0, 1")
            if number == 49:
                self.assertRegex(str(ids), r"^0, .*, 49$")
        self.assertRegex(str(ids), r"^0, .*, 49 and 1,001 more$")
        self.assertEqual(len(ids), 1051)

    def test_progress_is_shown_now_and_then(self):
        output, clock = io.StringIO(), [100]
        with contextlib.redirect_stdout(output), patch.object(tool.time, "monotonic", lambda: clock[0]):
            for arguments in (("messages",), ("documents", 5000)):
                progress = Progress(*arguments)
                for number in (1000, 2000, 3000, 4000):
                    clock[0] += 6
                    progress.at(number)
        self.assertEqual(output.getvalue().splitlines(), [
            "  2,000 messages", "  4,000 messages", "  2,000 of 5,000 documents", "  4,000 of 5,000 documents",
        ])
