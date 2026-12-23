"""Check what is special about OpenAI and the services that imitate it."""

import base64
import itertools
import unittest
from unittest.mock import patch

import httpx2
from openai import _base_client

from fake_ai import JPEG, KEY, PHOTO, PICTURE, PNG, AITestCase, Reply
from fake_telegram import GROUP, MEMBER, message


def data_url(mime_type, content):
    return f"data:{mime_type};base64,{base64.b64encode(content).decode()}"


class OpenAITestCase(AITestCase):
    def only_openai(self):
        return {name: service for name, service in self.services.items() if name != "gemini"}


class RequestTests(OpenAITestCase):
    """Services that imitate OpenAI are picky, so these requests must not change by accident."""

    def sent(self, service):
        """Return the last request without the conversation, and the conversation."""
        body = dict(service.bodies[-1])
        return body, body.pop("input" if "input" in body else "messages")

    async def test_addresses_and_headers(self):
        await self.start()
        for name, service in self.only_openai().items():
            with self.subTest(name):
                await self.ask(f"/{name} hi")
                [request] = service.requests
                path = "/v1/chat/completions" if "chat" in name else "/v1/responses"
                self.assertEqual((request.method, str(request.url)), ("POST", f"https://{service.host}{path}"))
                self.assertEqual(request.headers["authorization"], f"Bearer {KEY}")
                self.assertEqual(request.headers["accept"], "application/json")

    async def test_text_and_conversation(self):
        await self.start()
        for name, service in self.only_openai().items():
            with self.subTest(name):
                stream = {} if "whole" in name else {"stream": True}
                if "chat" in name:
                    first, second = {"role": "user", "content": "hi"}, {"role": "user", "content": "more"}
                else:
                    first, second = [
                        {"role": "user", "content": [{"type": "input_text", "text": text}]} for text in ["hi", "more"]
                    ]
                await self.ask(f"/{name} hi")
                self.assertEqual(self.sent(service), ({"model": "test-model", **stream}, [first]))
                await self.ask(f"/{name} more", reply_to_message=self.delivered[-1])
                self.assertEqual(self.sent(service), (
                    {"model": "test-model", **stream}, [first, {"role": "assistant", "content": "Hello world"}, second],
                ))

    async def test_pictures(self):
        await self.start()
        for name, service in self.only_openai().items():
            with self.subTest(name):
                await self.ask(
                    caption=f"/{name} compare", **PHOTO,
                    reply_to_message=message(caption="A caption", sender=MEMBER, **PICTURE),
                )
                picture, photo = data_url("image/png", PNG), data_url("image/jpeg", JPEG)
                if "chat" in name:
                    expected = [
                        [{"type": "text", "text": "A caption"}, {"type": "image_url", "image_url": {"url": picture}}],
                        [{"type": "text", "text": "compare"}, {"type": "image_url", "image_url": {"url": photo}}],
                    ]
                else:
                    expected = [
                        [{"type": "input_text", "text": "A caption"}, {"type": "input_image", "image_url": picture}],
                        [{"type": "input_text", "text": "compare"}, {"type": "input_image", "image_url": photo}],
                    ]
                self.assertEqual(self.sent(service)[1], [{"role": "user", "content": content} for content in expected])

    async def test_picture_without_a_text(self):
        await self.start()
        for name, service in self.only_openai().items():
            with self.subTest(name):
                await self.ask(f"/{name} describe", reply_to_message=message(**PHOTO))
                photo = data_url("image/jpeg", JPEG)
                self.assertEqual(self.sent(service)[1][0], {"role": "user", "content": [
                    {"type": "image_url", "image_url": {"url": photo}} if "chat" in name
                    else {"type": "input_image", "image_url": photo},
                ]})

    async def test_parameters_are_passed_on(self):
        await self.start_bot(plugins={name: service.options | {"create_params": {
            "temperature": 0.5, "stream": "whole" in name, "tools": [{"type": "web_search"}],
            "extra_body": {"custom_option": {"on": True}}, "extra_headers": {"X-Title": "whale"},
        }} for name, service in self.only_openai().items()})
        for name, service in self.only_openai().items():
            with self.subTest(name):
                await self.ask(f"/{name} hi")
                self.assertEqual(self.sent(service)[0], {  # "stream" has an option of its own
                    "model": "test-model", "temperature": 0.5, "tools": [{"type": "web_search"}],
                    "custom_option": {"on": True}, **({} if "whole" in name else {"stream": True}),
                })
                self.assertEqual(service.requests[-1].headers["x-title"], "whale")


class OptionTests(OpenAITestCase):
    async def test_format_and_address_have_several_names(self):
        for options, address in [
            ({}, "https://api.openai.com/v1/responses"),
            ({"endpoint": ""}, "https://api.openai.com/v1/responses"),
            ({"base_url": "https://chat.example/v2/"}, "https://chat.example/v2/responses"),
            ({"endpoint": "https://chat.example"}, "https://chat.example/responses"),
            *(({"api_type": name}, "https://api.openai.com/v1/chat/completions")
              for name in ["chat", "Chat_Completion", "chat_completions", "chat-completions"]),
            *(({"message_format": name, "use_responses_api": False}, "https://api.openai.com/v1/responses")
              for name in ["responses", "Response", "new"]),
            ({"message_format": "chat"}, "https://api.openai.com/v1/chat/completions"),
            ({"use_responses_api": False}, "https://api.openai.com/v1/chat/completions"),
            ({"use_responses_api": True}, "https://api.openai.com/v1/responses"),
            ({"api_type": None, "use_responses_api": False}, "https://api.openai.com/v1/chat/completions"),
            ({"api_type": "unknown"}, "https://api.openai.com/v1/responses"),
        ]:
            with self.subTest(options=options):
                addresses = []

                async def serve(request):
                    addresses.append(str(request.url))
                    return await self.services["chat" if request.url.path.endswith("completions") else "responses"](request)

                self.websites |= dict.fromkeys(["api.openai.com", "chat.example"], serve)
                await self.start_bot(plugins={
                    "openai": {"api_key": KEY, "model": "m", "whitelist_chat": [GROUP["id"]], **options},
                })
                await self.ask("/openai hi")
                await self.stop_bot()
                self.assertEqual(addresses, [address])

    async def test_null_as_an_option(self):
        for option, expected in [
            ("model", {"model": None, "stream": True}), ("stream", {"model": "test-model"}),
            *((option, {"model": "test-model", "stream": True})
              for option in ["base_url", "message_format", "use_responses_api"]),
        ]:
            with self.subTest(option):
                service = self.services["responses" if option != "stream" else "responses_whole"]
                self.websites["api.openai.com"] = service
                await self.start_bot(plugins={"openai": {
                    "api_key": KEY, "model": "test-model", "whitelist_chat": [GROUP["id"]], option: None,
                }})
                self.assertEqual(await self.ask("/openai hi"), ["Hello world"])
                body = service.bodies[-1]
                del body["input"]
                self.assertEqual(body, expected)
                await self.stop_bot()

    async def test_unknown_format_is_named(self):
        await self.start_bot(plugins={"chat": self.services["chat"].options | {"api_type": "chatty"}})
        self.assertRegex(self.log.getvalue(), r"\[WARNING\][^\n]*/chat: [^\n]*chatty")

    async def test_mistake_in_the_parameters_shows_at_the_start(self):
        await self.start_bot(plugins={"chat": self.services["chat"].options | {"create_params": {"temprature": 1}}})
        self.assertRegex(self.log.getvalue(), r"\[WARNING\][^\n]*plugins\.chat: disabled because of TypeError: [^\n]*temprature")

    async def test_pictures_can_be_switched_off(self):
        for option, off in itertools.product(["enable_vision", "multimodal", "support_vision"], [False, None]):
            await self.start_bot(plugins={
                name: service.options | {option: off} for name, service in self.only_openai().items()
            })
            for name, service in self.only_openai().items():
                with self.subTest(name, option=option, off=off):
                    service.requests.clear()
                    document = {"file_id": "a.pdf", "file_unique_id": "4", "mime_type": "application/pdf"}
                    for fields, refusal in [
                        (PHOTO, "当前模型未启用图片输入，请改用文字提问。"), (PICTURE, "当前模型未启用图片输入，请改用文字提问。"),
                        ({"document": document}, "尚不支持图片以外的文件哦😭"),
                    ]:
                        self.assertEqual(await self.ask(caption=f"/{name} describe", **fields), [refusal])
                        self.assertEqual(
                            await self.ask(f"/{name} describe", reply_to_message=message(caption="Look", **fields)), [refusal],
                        )
                        self.assertEqual(self.telegram.sent("getFile"), [])
                    self.assertEqual(service.requests, [])
                    self.assertEqual(await self.ask(f"/{name} hi"), ["Hello world"])
            await self.stop_bot()


class AnswerTests(OpenAITestCase):
    async def test_failed_response(self):
        await self.start()
        streamed, whole = self.services["responses"], self.services["responses_whole"]
        failed = whole.whole(Reply(parts=())) | {"status": "failed", "error": {"code": "server_error", "message": "too busy"}}
        streamed.replies = [
            streamed.stream(streamed.events(Reply())[1], end=[{"type": "response.failed", "response": failed}]),
            streamed.stream([{"type": "response.failed", "response": failed | {"error": None}}]),
        ]
        whole.replies = [httpx2.Response(200, json=answer) for answer in [failed, failed | {"error": None}]]
        self.assertEqual(await self.ask("/responses hi"), ["Hello world\n\n❌ 生成内容时出错:\ntoo busy"])
        self.assertEqual(await self.ask("/responses hi"), ["❌ 生成内容时出错:\nOpenAI streaming error"])
        self.assertEqual(await self.ask("/responses_whole hi"), ["❌ 生成内容时出错:\ntoo busy"])
        self.assertEqual(await self.ask("/responses_whole hi"), ["❌ 生成内容时出错:\nOpenAI streaming error"])

    async def test_stream_may_end_without_a_final_event(self):
        await self.start()
        for name, done in itertools.product(["chat", "responses"], [True, False]):
            with self.subTest(name, done=done):
                service = self.services[name]
                service.replies = [service.stream(service.events(Reply())[1], done=done)]
                self.assertEqual(await self.ask(f"/{name} hi"), ["Hello world"])
                await self.ask(f"/{name} more", reply_to_message=self.delivered[-1])
                self.assertEqual(service.turns(), [("user", "hi"), ("assistant", "Hello world"), ("user", "more")])

    async def test_other_tasks_run_while_many_thoughts_arrive_at_once(self):
        await self.start()
        place = {"item_id": "1", "output_index": 0, "summary_index": 0, "sequence_number": 1}
        for name, thought in [
            ("chat", {"choices": [{"index": 0, "delta": {"content": None, "reasoning_content": "hm"}}]}),
            ("responses", {"type": "response.reasoning_summary_text.delta", "delta": "hm", **place}),
        ]:
            with self.subTest(name):
                service = self.services[name]
                async with self.turns_of_another_task() as turns:
                    service.replies = [service.stream([], [thought] * 100, service.events(Reply())[1], pause=turns.note)]
                    self.assertEqual(await self.ask(f"/{name} hi"), ["Hello world"])
                self.assertEqual(len(set(turns.noted)), 100)

    async def test_blank_space_around_an_answer_is_not_remembered(self):
        await self.start()
        for name, service in self.only_openai().items():
            with self.subTest(name):
                service.replies = [Reply(parts=["\n Hello", " world \n"])]
                self.assertEqual(await self.ask(f"/{name} hi"), ["Hello world"])
                await self.ask(f"/{name} more", reply_to_message=self.delivered[-1])
                self.assertEqual(service.turns(), [("user", "hi"), ("assistant", "Hello world"), ("user", "more")])

    async def test_other_content_than_text_is_an_error(self):
        await self.start()
        service = self.services["chat"]
        service.replies = [service.stream(service.events(Reply(parts=["Hello", [{"type": "text", "text": "structured"}]]))[1])]
        self.assertEqual(
            await self.ask("/chat hi"), ["Hello\n\n❌ 生成内容时出错:\nunexpected response content: list"],
        )
        self.assertEqual(service.open_streams, 0)

    async def test_error_with_the_status_of_a_success(self):
        await self.start()
        for name, service in self.only_openai().items():
            for error, reason in [
                ({"message": f"busy, says {KEY}", "code": 502}, f"busy, says {"*" * len(KEY)}"), ("busy", "busy"),
            ]:
                with self.subTest(name, error=error):
                    if service.streams:  # The SDK finds the error, but reads only the usual form.
                        service.replies = [service.stream([{"type": "", "error": error}])]
                        reason = reason if isinstance(error, dict) else "An error occurred during streaming"
                    else:
                        service.replies = [httpx2.Response(200, json={"error": error})]
                    self.assertEqual(await self.ask(f"/{name} hi"), [f"❌ 生成内容时出错:\n{reason}"])

    async def test_answer_without_choices_is_empty(self):
        await self.start()
        self.services["chat_whole"].replies = [httpx2.Response(200, json={"error": None})]
        self.assertEqual(await self.ask("/chat_whole hi"), ["API未返回错误信息，但回复为空。"])

    async def test_connection_that_fails(self):
        await self.start()
        self.enterContext(patch.object(_base_client, "INITIAL_RETRY_DELAY", 0))
        for name, service in self.only_openai().items():
            with self.subTest(name):
                service.replies = [httpx2.ConnectError("no route")] * 3
                self.assertEqual(await self.ask(f"/{name} hi"), ["❌ 生成内容时出错:\nConnection error."])
                self.assertEqual(len(service.requests), 3)

    async def test_secret_headers_stay_secret(self):
        """They are among the options that the bot only passes on."""
        await self.start(create_params={"extra_headers": {"Authorization": "Bearer tenant-token-123"}})
        for name, service in self.only_openai().items():
            with self.subTest(name):
                service.replies = [Reply(status=400, error="no access with tenant-token-123")]
                [answer] = await self.ask(f"/{name} hi")
                self.assertEqual(service.requests[-1].headers["authorization"], "Bearer tenant-token-123")
                self.assertIn("no access with ****************", answer)
                self.assertNotIn("tenant-token", answer + self.log.getvalue())


if __name__ == "__main__":
    unittest.main()
