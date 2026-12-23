"""Check what is special about OpenAI and the services that imitate it."""

import base64
import unittest

from fake_ai import JPEG, KEY, PNG, AITestCase
from fake_telegram import GROUP, MEMBER, message


PHOTO = [
    {"file_id": "small.jpg", "file_unique_id": "1", "width": 90, "height": 90},
    {"file_id": "photo.jpg", "file_unique_id": "2", "width": 800, "height": 800},
]
PICTURE = {"file_id": "picture.png", "file_unique_id": "3", "file_name": "picture.png", "mime_type": "image/png"}


def data_url(mime_type, content):
    return f"data:{mime_type};base64,{base64.b64encode(content).decode()}"


class RequestTests(AITestCase):
    """Services that imitate OpenAI are picky, so these requests must not change by accident."""

    def only_openai(self):
        return {name: service for name, service in self.services.items() if name != "gemini"}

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
                    caption=f"/{name} compare", photo=PHOTO,
                    reply_to_message=message(caption="A caption", sender=MEMBER, document=PICTURE),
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
                await self.ask(f"/{name} describe", reply_to_message=message(photo=PHOTO))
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


class OptionTests(AITestCase):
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


if __name__ == "__main__":
    unittest.main()
