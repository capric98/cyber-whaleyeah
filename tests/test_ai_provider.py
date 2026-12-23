"""Check how the stored conversations name the service with which they may go on."""

import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fake_ai import KEY, AITestCase
from whaleyeah.features.ai import chat
from whaleyeah.features.ai.provider import service_of


class ServiceTests(unittest.TestCase):
    def name(self, address, format="chat"):
        return service_of(SimpleNamespace(format=format, address=address))

    def test_what_does_not_count_in_an_address(self):
        for address, same in [
            ("https://ai.example/v1/", "https://ai.example/v1"), ("https://AI.example:443/v1", "https://ai.example/v1"),
            ("https://me:old-password@ai.example/v1", "https://ai.example/v1"),
            ("https://ai.example/v1#part", "https://ai.example/v1"),
            ("https://me:old-password@ai.example/v1?tenant=alpha#part", "https://ai.example/v1?tenant=alpha"),
        ]:
            with self.subTest(address):
                self.assertEqual(self.name(address), self.name(same))

    def test_different_services_have_different_names(self):
        names = [
            self.name("https://ai.example/v1"), self.name("https://ai.example/v1", "responses"),
            *(self.name(address) for address in [
                "https://ai.example/v2", "https://ai.example", "https://other.example/v1", "https://ai.example:8443/v1",
                "http://ai.example/v1", "https://ai.example/v1?tenant=alpha", "https://ai.example/v1?tenant=beta",
            ]),
        ]
        self.assertEqual(len(set(names)), len(names))

    def test_name_does_not_show_the_address(self):
        self.assertRegex(self.name("https://me:password@ai.example/secret-path?key=secret"), "^chat [0-9a-f]{64}$")


class AddressTests(AITestCase):
    def setUp(self):
        super().setUp()
        self.providers = []

        def remember(settings, services, provider, close):
            self.providers.append(provider)
            return create(settings, services, provider, close)

        create = chat.chat_feature
        for module in ["openai", "gemini"]:
            self.enterContext(patch(f"whaleyeah.features.ai.{module}.chat_feature", remember))

    async def test_address_is_where_the_requests_go(self):
        environment = {
            "OPENAI_BASE_URL": "https://openai-proxy.example/sub/v1", "GOOGLE_GEMINI_BASE_URL": "https://gemini-proxy.example/sub",
        }
        for variables in [{}, environment]:
            with patch.dict(os.environ, variables):
                for name, options in [
                    ("openai", {}), ("openai", {"endpoint": "https://chat.example/v1", "api_type": "chat"}), ("gemini", {}),
                    ("openai", {"create_params": {"extra_query": {"deep": {"on": True}, "list": ["b/", "a"], "text": "天 气&"}}}),
                ]:
                    with self.subTest(name, variables=variables, options=options):
                        is_chat = "api_type" in options
                        service = self.services["chat" if is_chat else "gemini" if name == "gemini" else "responses"]
                        self.websites |= dict.fromkeys(
                            ["api.openai.com", "openai-proxy.example", "gemini-proxy.example"], service,
                        )
                        await self.start_bot(plugins={name: {"api_key": KEY, "model": "m", "whitelist_chat": [42], **options}})
                        await self.ask(f"/{name} hi", chat={"id": 42, "type": "private"})
                        await self.stop_bot()
                        path = {"openai": "/chat/completions" if is_chat else "/responses", "gemini": "/v1beta/interactions"}[name]
                        address, *query = self.providers[-1].address.split("?")
                        self.assertEqual(str(service.requests[-1].url), "?".join([address.rstrip("/") + path, *query]))


if __name__ == "__main__":
    unittest.main()
