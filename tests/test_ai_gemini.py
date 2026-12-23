"""Check what is special about Gemini."""

import asyncio
import base64
import unittest

from fake_ai import JPEG, KEY, PHOTO, AITestCase, Reply
from fake_telegram import message
from test_interactions import completed, delta, start, stop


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
            (PHOTO, "image", "image/jpeg", JPEG),
            ({"audio": {"file_id": "a.mp3", "file_unique_id": "2", "duration": 3, "mime_type": "audio/mpeg"}},
             "audio", "audio/mpeg", b"music"),
            ({"document": {"file_id": "a.pdf", "file_unique_id": "3", "mime_type": "application/pdf"}},
             "document", "application/pdf", b"a document"),
            ({"document": {"file_id": "a.csv", "file_unique_id": "4", "file_name": "a.csv"}}, "document", "text/csv", b"a,b"),
            ({"document": {"file_id": "a.mp4", "file_unique_id": "5", "mime_type": "video/mp4"}},
             "video", "video/mp4", b"a clip"),
        ]:
            with self.subTest(mime_type):
                file = {"type": kind, "mime_type": mime_type, "data": base64.b64encode(content).decode()}
                for caption, quoted in [("A caption", [{"type": "text", "text": "A caption"}, file]), ("", [file])]:
                    await self.ask("/gemini describe", reply_to_message=message(caption=caption, **fields))
                    self.assertEqual(self.services["gemini"].bodies[-1]["input"], [
                        {"type": "user_input", "content": quoted},
                        {"type": "user_input", "content": [{"type": "text", "text": "describe"}]},
                    ])

    async def test_generation_config_may_be_null(self):
        await self.start_bot(plugins={"gemini": self.services["gemini"].options | {"generation_config": None}})
        self.assertEqual(await self.ask("/gemini hi"), ["Hello world"])
        self.assertNotIn("generation_config", self.services["gemini"].bodies[-1])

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


class AnswerTests(AITestCase):
    async def asyncSetUp(self):
        self.gemini = self.services["gemini"]
        await self.start_bot(plugins={"gemini": self.gemini.options})

    async def test_items_of_the_answer_come_back_untouched(self):
        plot = {"type": "image", "mime_type": "image/png", "data": base64.b64encode(b"plot").decode()}
        items = [
            {"type": "google_search_call", "id": "s1", "arguments": {"queries": ["test"]}, "signature": "YWJj"},
            {"type": "google_search_result", "call_id": "s1", "result": [{"url": "https://example.com", "title": "Test"}]},
            {"type": "code_execution_call", "id": "c1", "arguments": {"code": "print(1)", "language": "python"}},
            {"type": "code_execution_result", "call_id": "c1", "result": "1\n", "is_error": False},
            {"type": "code_execution_call", "id": "c2", "arguments": {"code": "plot()", "language": "python"}},
            {"type": "code_execution_result", "call_id": "c2", "result": [{"type": "text", "text": "541\n"}, plot]},
            {"type": "model_output", "content": [{"type": "text", "text": "Answer"}]},
        ]
        self.gemini.replies = [self.gemini.stream([
            start(0, items[0] | {"arguments": {"queries": []}}), delta(0, items[0]), stop(0),
            start(1, items[1] | {"result": []}), delta(1, items[1]), stop(1),
            start(2, items[2] | {"arguments": {"code": "", "language": "python"}}), delta(2, items[2]), stop(2),
            start(3, items[3] | {"result": None}), delta(3, {"type": "code_execution_result", "result": "1"}),
            delta(3, {"type": "code_execution_result", "result": "\n", "is_error": False}), stop(3),
            start(4, items[4]), stop(4), start(5, items[5]), stop(5),
            start(6, {"type": "model_output"}), delta(6, items[6]["content"][0]), stop(6),
            completed(),
        ])]
        text, (_, picture, _) = await self.ask("/gemini hi")
        self.assertEqual(text, "\n".join([
            "🛠️代码执行：", "```", "print(1)", "```", "", "💻执行结果：", "1", "", "",
            "🛠️代码执行：", "```", "plot()", "```", "", "💻执行结果：", "541", "", "Answer",
        ]))
        self.assertEqual(picture, b"plot")
        text_message, picture_message = self.delivered
        await self.ask("/gemini continue", reply_to_message=text_message)
        self.assertEqual(self.gemini.bodies[-1]["input"][1:-1], items)
        await self.ask("/gemini continue", reply_to_message=picture_message)
        self.assertEqual(self.gemini.turns(), [("user", "continue")])

    async def test_picture_follows_the_text(self):
        """A reply to the text continues the conversation, even while the picture is still on its way."""
        async def reply_in_the_meantime(parameters):
            self.queue("message", message("/gemini more", reply_to_message=self.delivered[-1]))
            await asyncio.sleep(0.05)  # The bot looks the conversation up. Its answer has to wait for the picture.
            return "Bad Request: wrong picture"

        self.telegram.errors["sendPhoto"] = reply_in_the_meantime
        self.gemini.replies = [Reply(parts=["A plot"], picture=b"plot")]
        answers = await self.ask("/gemini hi")
        self.expect_error("could not deliver")
        self.assertEqual(answers[0], "A plot")
        self.assertEqual(answers[1][1], b"plot")
        self.assertCountEqual(answers[2:], ["Hello world", "Wrong picture"])
        self.assertEqual(self.gemini.turns(), [
            ("user", "hi"), ("assistant", "A plot", f"image/png {b"plot"}"), ("user", "more"),
        ])

    async def test_picture_without_a_text(self):
        pictures = [
            {"type": "image", "mime_type": "image/png", "data": base64.b64encode(content).decode()}
            for content in [b"first", b"last"]
        ]
        self.gemini.replies = [self.gemini.stream([
            start(0, {"type": "model_output"}), *(delta(0, picture) for picture in pictures), stop(0), completed(),
        ])]
        [(_, content, _)] = await self.ask("/gemini hi")
        self.assertEqual(content, b"last")
        await self.ask("/gemini more", reply_to_message=self.delivered[-1])
        self.assertEqual(self.gemini.bodies[-1]["input"][1], {"type": "model_output", "content": pictures})

    async def test_incomplete_answer_is_a_failure(self):
        beginning = [start(0, {"type": "model_output"}), delta(0, {"type": "text", "text": "Hello"})]
        for end, problem in [
            ([stop(0)], "ended before"), ([completed()], "unfinished steps"),
            ([stop(0), completed("incomplete")], "incomplete"),
        ]:
            with self.subTest(problem):
                self.gemini.replies = [self.gemini.stream([*beginning, *end])]
                [answer] = await self.ask("/gemini hi")
                self.assertRegex(answer, rf"^Hello\n\n❌ 生成内容时出错:\n.*{problem}")
                await self.ask("/gemini more", reply_to_message=self.delivered[-1])
                self.assertEqual(self.gemini.turns(), [("user", answer), ("user", "more")])

    async def test_waiting_has_an_end(self):
        await self.ask("/gemini hi")
        self.assertEqual(set(self.gemini.requests[0].extensions["timeout"].values()), {600})


if __name__ == "__main__":
    unittest.main()
