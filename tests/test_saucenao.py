"""Check what /saucenao sends to saucenao.com."""

from datetime import UTC, datetime
from functools import partial
import unittest
from unittest.mock import patch

import httpx
from telegram import Chat, Document, Message, PhotoSize, Update, User

from fake_telegram import FakeTelegram
from whaleyeah.plugins.saucenao import saucenao


FOUND = {
    "header": {
        "user_id": "1", "account_type": "1", "short_limit": "4", "long_limit": "100",
        "long_remaining": 99, "short_remaining": 3, "status": 0, "results_requested": 1,
        "search_depth": "128", "minimum_similarity": 50.0, "results_returned": 1,
    },
    "results": [{
        "header": {"similarity": "95.0", "thumbnail": "", "index_id": 5, "index_name": "Pixiv"},
        "data": {"ext_urls": ["https://example.com/art"], "title": "Art", "author_name": "Painter"},
    }],
}


class SauceNaoTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.telegram = FakeTelegram()
        self.bot = await self.telegram.make_bot()
        self.requests = []

        def serve(request):
            self.requests.append(request)
            return httpx.Response(200, json=FOUND)

        for patcher in [
            patch("httpx.AsyncClient", partial(httpx.AsyncClient, transport=httpx.MockTransport(serve))),
            patch.object(saucenao, "sauce", None),
        ]:
            patcher.start()
            self.addCleanup(patcher.stop)

    async def search(self, **attachment):
        chat = Chat(-1001145141919, Chat.SUPERGROUP)
        user = User(42, "User", False)
        now = datetime.now(UTC)
        picture = Message(1, now, chat, from_user=user, **attachment)
        update = Update(1, Message(2, now, chat, from_user=user, text="/saucenao", reply_to_message=picture))
        for message in [update.message, picture, *picture.photo, picture.document]:
            if message:
                message.set_bot(self.bot)
        await saucenao.get_handler({"api_key": "sauce-key"}).callback(update, None)
        self.assertEqual(len(self.requests), 1)
        return self.requests[0]

    async def test_picture_is_uploaded_without_the_bot_token_or_the_file_name(self):
        content = b"\x89PNG picture"
        for path, attachment, name, content_type in [
            ("photos/file_1.jpg", {"photo": [PhotoSize("photos/file_1.jpg", "1", 10, 10)]}, b"image.jpg", b"image/jpeg"),
            (
                "documents/file_2.png",
                {"document": Document("documents/file_2.png", "2", file_name="my-holiday.png")},
                b"image.png", b"image/png",
            ),
        ]:
            with self.subTest(path=path):
                self.requests.clear()
                self.telegram.calls.clear()
                self.telegram.files[path] = content
                request = await self.search(**attachment)

                self.assertEqual(request.url.host, "saucenao.com")
                self.assertEqual(request.url.params["api_key"], "sauce-key")
                self.assertIn(content, request.content)
                self.assertIn(b'name="file"; filename="%s"\r\nContent-Type: %s\r\n' % (name, content_type), request.content)
                sent = f"{request.url} {request.headers}".encode() + request.content
                for private in [b"fake-secret", b"api.telegram.org", b"holiday"]:
                    self.assertNotIn(private, sent)

                [reply] = self.telegram.sent("sendMessage")
                self.assertIn("https://example.com/art", reply["text"])


if __name__ == "__main__":
    unittest.main()
