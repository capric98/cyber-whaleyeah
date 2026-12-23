"""Check the link to an answer that is too long for a message."""

import unittest

import httpx

from fake_ai_plugins import AIPluginTestCase
from whaleyeah.rich_message import RICH_MESSAGE_MAX_LENGTH


class PastebinTests(AIPluginTestCase):
    async def test_link_opens_the_answer_but_cannot_edit_it(self):
        def respond(request):
            self.assertEqual(str(request.url), "https://shz.al/")
            self.assertIn(answer.encode(), request.content)
            return httpx.Response(200, json={
                "url": "https://shz.al/paste-name", "manageUrl": "https://shz.al/paste-name:edit-password",
            })

        self.respond = respond
        answer = "长" * (RICH_MESSAGE_MAX_LENGTH + 1)
        for command in ["openai", "gemini"]:
            with self.subTest(command=command), self.assertLogs("whaleyeah.plugins", "DEBUG") as logs:
                self.assertEqual(await self.ask(command, answer), ["https://shz.al/a/paste-name"])
                # Whoever can read the log must not be able to open the answer.
                messages = [record.getMessage() for record in logs.records if record.levelname != "DEBUG"]
                self.assertTrue(any("uploaded to pastebin" in message for message in messages))
                self.assertNotIn("paste-name", "\n".join(logs.output))


if __name__ == "__main__":
    unittest.main()
