"""Check what is special about Gemini."""

import base64
import unittest

from fake_ai import JPEG, KEY, AITestCase
from fake_telegram import message


PHOTO = [{"file_id": "photo.jpg", "file_unique_id": "1", "width": 800, "height": 800}]


class RequestTests(AITestCase):
    async def test_text_and_conversation(self):
        await self.start_bot(plugins={"gemini": self.services["gemini"].options})
        await self.ask("/gemini hi")
        await self.ask("/gemini more", reply_to_message=self.delivered[-1])
        for request in self.services["gemini"].requests:
            self.assertEqual(
                (request.method, str(request.url)),
                ("POST", "https://generativelanguage.googleapis.com/v1beta/interactions"),
            )
            self.assertEqual(request.headers["x-goog-api-key"], KEY)
            self.assertEqual(request.headers["accept"], "text/event-stream")
        first, second = self.services["gemini"].bodies
        question = {"type": "user_input", "content": [{"type": "text", "text": "hi"}]}
        self.assertEqual(first, {
            "model": "gemini-3.5-flash-lite", "input": [question], "tools": [], "generation_config": {},
            "stream": True, "store": False,
        })
        self.assertEqual(second, first | {"input": [
            question,
            {"type": "thought", "signature": "YWJj"},
            {"type": "model_output", "content": [{"type": "text", "text": "Hello world"}]},
            {"type": "user_input", "content": [{"type": "text", "text": "more"}]},
        ]})

    async def test_files_are_sent_as_what_they_are(self):
        await self.start_bot(plugins={"gemini": self.services["gemini"].options})
        self.telegram.files |= {"a.mp3": b"music", "a.pdf": b"a document", "a.csv": b"a,b", "a.mp4": b"a clip"}
        for fields, kind, mime_type, content in [
            ({"photo": PHOTO}, "image", "image/jpeg", JPEG),
            ({"audio": {"file_id": "a.mp3", "file_unique_id": "2", "duration": 3, "mime_type": "audio/mpeg"}},
             "audio", "audio/mpeg", b"music"),
            ({"document": {"file_id": "a.pdf", "file_unique_id": "3", "mime_type": "application/pdf"}},
             "document", "application/pdf", b"a document"),
            ({"document": {"file_id": "a.csv", "file_unique_id": "4", "file_name": "a.csv"}}, "document", "text/csv", b"a,b"),
            ({"document": {"file_id": "a.mp4", "file_unique_id": "5", "mime_type": "video/mp4"}},
             "video", "video/mp4", b"a clip"),
        ]:
            with self.subTest(mime_type):
                await self.ask("/gemini describe", reply_to_message=message(caption="A caption", **fields))
                self.assertEqual(self.services["gemini"].bodies[-1]["input"], [
                    {"type": "user_input", "content": [
                        {"type": "text", "text": "A caption"},
                        {"type": kind, "mime_type": mime_type, "data": base64.b64encode(content).decode()},
                    ]},
                    {"type": "user_input", "content": [{"type": "text", "text": "describe"}]},
                ])

    async def test_options_reach_every_request(self):
        await self.start_bot(plugins={"gemini": self.services["gemini"].options | {
            "model": "gemini-4-hydrogen", "generation_config": {"thinking_level": "high", "temperature": 1},
            "tools": ["google_search", " Tool_Code_Execution ", "URL_CONTEXT", "tool_google_maps", "nonsense"],
        }})
        await self.ask("/gemini hi")
        await self.ask("/gemini more", reply_to_message=self.delivered[-1])
        self.assertEqual(len(self.services["gemini"].bodies), 2)
        for body in self.services["gemini"].bodies:
            self.assertEqual(body["model"], "gemini-4-hydrogen")
            self.assertEqual(body["generation_config"], {"thinking_level": "high", "temperature": 1})
            self.assertEqual(body["tools"], [
                {"type": name} for name in ["google_search", "code_execution", "url_context", "google_maps"]
            ])
        self.assertRegex(self.log.getvalue(), r"\[WARNING\][^\n]*nonsense")


if __name__ == "__main__":
    unittest.main()
