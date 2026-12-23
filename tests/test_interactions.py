"""Check how the events of Gemini's Interactions API become an answer and the items for the next request."""

import base64
import unittest

from google.genai import interactions

from whaleyeah.features.ai.interactions import InteractionStream


def start(index, step):
    return {"event_type": "step.start", "index": index, "step": step}


def delta(index, content):
    return {"event_type": "step.delta", "index": index, "delta": content}


def stop(index):
    return {"event_type": "step.stop", "index": index}


def completed(status="completed"):
    return {"event_type": "interaction.completed", "interaction": {"id": "test-id", "status": status}}


def text_events(text="Hello"):
    return [
        start(0, {"type": "thought"}),
        delta(0, {"type": "thought_signature", "signature": "YWJj"}),
        stop(0),
        start(1, {"type": "model_output"}),
        delta(1, {"type": "text", "text": text}),
        stop(1),
        completed(),
    ]


class StreamTests(unittest.TestCase):
    def test_sdk_events_preserve_signature_citations_and_media(self):
        annotation = {"type": "url_citation", "url": "https://example.com", "start_index": 0, "end_index": 5}
        image = {"type": "image", "mime_type": "image/png", "data": base64.b64encode(b"image").decode()}
        events = text_events("Hello")
        events[5:5] = [
            delta(1, {"type": "text_annotation_delta", "annotations": [annotation]}),
            delta(1, image),
            delta(1, {"type": "text", "text": " world"}),
        ]
        stream = InteractionStream()
        for event in events:
            event_class = {
                "step.start": interactions.StepStart,
                "step.delta": interactions.StepDelta,
                "step.stop": interactions.StepStop,
                "interaction.completed": interactions.InteractionCompletedEvent,
            }[event["event_type"]]
            stream.consume(event_class.model_validate(event))
        self.assertEqual(stream.text, "Hello world")
        self.assertEqual(stream.image_bytes, b"image")
        self.assertEqual(stream.finish(), [
            {"type": "thought", "signature": "YWJj"},
            {"type": "model_output", "content": [
                {"type": "text", "text": "Hello", "annotations": [annotation]},
                image,
                {"type": "text", "text": " world"},
            ]},
        ])

    def test_tools_retain_call_ids_signatures_and_raw_results(self):
        steps = [
            {"type": "google_search_call", "id": "search1", "arguments": {}},
            {"type": "google_search_result", "call_id": "search1", "result": []},
            {"type": "url_context_call", "id": "url1", "arguments": {}},
            {"type": "url_context_result", "call_id": "url1", "result": []},
            {"type": "code_execution_call", "id": "code1", "arguments": {"code": None}},
            {"type": "code_execution_result", "call_id": "code1", "result": None},
        ]
        deltas = [
            {"type": "google_search_call", "arguments": {"queries": ["test"]}, "signature": "YWJj"},
            {"type": "google_search_result", "result": [{"url": "https://example.com", "title": "Test"}]},
            {"type": "url_context_call", "arguments": {"urls": ["https://example.com"]}},
            {"type": "url_context_result", "result": [{"url": "https://example.com", "status": "success"}]},
            {"type": "code_execution_call", "arguments": {"code": "print(1)", "language": "python"}},
            {"type": "code_execution_result", "result": "1", "is_error": False, "signature": "ZGVm"},
        ]
        stream = InteractionStream()
        for index, (step, content) in enumerate(zip(steps, deltas)):
            for event in [start(index, step), delta(index, content), stop(index)]:
                stream.consume(event)
        stream.consume(completed())
        result = stream.finish()
        self.assertEqual(result[0]["signature"], "YWJj")
        self.assertEqual(result[1]["call_id"], "search1")
        self.assertEqual(result[3]["result"], deltas[3]["result"])
        self.assertEqual(result[5], {"call_id": "code1", **deltas[5]})
        self.assertIn("print(1)", stream.text)
        self.assertIn("执行结果", stream.text)
        self.assertNotIn("https://example.com", stream.text)

    def test_thought_summaries_and_incremental_function_arguments(self):
        stream = InteractionStream()
        for event in [
            start(0, {"type": "thought"}),
            delta(0, {"type": "thought_summary", "content": {"type": "text", "text": "Thinking"}}),
            delta(0, {"type": "thought_signature", "signature": "YWJj"}),
            stop(0),
            start(1, {"type": "function_call", "id": "f1", "name": "weather", "arguments": {}}),
            delta(1, {"type": "arguments_delta", "arguments": '{"city":'}),
            delta(1, {"type": "arguments_delta", "arguments": '"Paris"}'}),
            stop(1),
        ]:
            stream.consume(event)
        self.assertEqual(stream.steps[1]["arguments"], {"city": "Paris"})
        self.assertEqual(stream.steps[0]["summary"], [{"type": "text", "text": "Thinking"}])
        self.assertEqual(stream.text, "")
        with self.assertRaisesRegex(RuntimeError, "requires_action"):
            stream.consume(completed("requires_action"))

    def test_sdk_multimodal_tool_results_preserve_content_and_unknown_fields(self):
        contents = [
            {"type": "text", "text": "541\n"},
            {"type": "image", "mime_type": "image/png", "data": base64.b64encode(b"plot").decode()},
        ]
        for streamed in [False, True]:
            with self.subTest(streamed=streamed):
                stream = InteractionStream()
                step = {"type": "code_execution_result", "call_id": "code1",
                        "result": [] if streamed else contents, "signature": "YWJj",
                        "future_metadata": {"retained": True}}
                stream.consume(interactions.StepStart.model_validate(start(0, step)))
                if streamed:
                    stream.consume(delta(0, {
                        "type": "code_execution_result", "result": contents,
                    }))
                stream.consume(interactions.StepStop.model_validate(stop(0)))
                stream.consume(completed())
                result = stream.finish()[0]
                self.assertEqual(result["result"], contents)
                self.assertEqual(result["signature"], "YWJj")
                self.assertEqual(result["future_metadata"], {"retained": True})
                self.assertIn("541\n", stream.text)
                self.assertNotIn(contents[1]["data"], stream.text)
                self.assertEqual(stream.image_bytes, b"plot")

    def test_missing_completion_and_unfinished_steps_are_rejected(self):
        stream = InteractionStream()
        for event in text_events()[:-1]:
            stream.consume(event)
        with self.assertRaisesRegex(RuntimeError, "before interaction.completed"):
            stream.finish()
        stream.consume(start(2, {"type": "model_output"}))
        with self.assertRaisesRegex(RuntimeError, "unfinished steps"):
            stream.consume(completed())

    def test_error_and_incomplete_status_are_rejected(self):
        for status in ["failed", "cancelled", "incomplete"]:
            with self.subTest(status=status), self.assertRaisesRegex(RuntimeError, status):
                InteractionStream().consume(completed(status))
        with self.assertRaisesRegex(RuntimeError, "deadline"):
            InteractionStream().consume({"event_type": "error", "error": {"message": "deadline"}})

    def test_unknown_sdk_wrapper_is_unwrapped_and_returned_history_is_isolated(self):
        stream = InteractionStream()
        for event in text_events():
            stream.consume({"type": "UNKNOWN", "is_unknown": True, "raw": event})
        result = stream.finish()
        result[1]["content"][0]["text"] = "changed"
        self.assertEqual(stream.text, "Hello")


if __name__ == "__main__":
    unittest.main()
