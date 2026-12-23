"""Check what /saucenao sends to saucenao.com."""

from datetime import UTC, datetime
from functools import partial
import unittest
from unittest.mock import patch

import httpx
from telegram import Chat, Document, Message, PhotoSize, Update, User

from fake_bot import BotTestCase
from fake_telegram import FakeTelegram, message, shown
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
        await saucenao.get_handler({"api_key": "sauce-key"}, None).callback(update, None)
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


def photo(*sizes):
    return {"photo": [
        {"file_id": f"photos/{width}.jpg", "file_unique_id": str(width), "width": width, "height": 90} for width in sizes
    ]}


class SauceNaoAnswerTests(BotTestCase):
    async def asyncSetUp(self):
        self.requests = []
        self.answer = httpx.Response(200, json=FOUND)
        self.websites["saucenao.com"] = self.serve
        for name in ["photos/90.jpg", "photos/320.jpg", "photos/1280.jpg", "documents/1.png"]:
            self.telegram.files[name] = f"content of {name}".encode()
        await self.start_bot(plugins={"saucenao": {"api_key": "sauce-key"}})

    def serve(self, request):
        self.requests.append(request)
        return self.answer

    async def test_picture_may_come_with_the_command(self):
        document = {"file_id": "documents/1.png", "file_unique_id": "1", "file_name": "picture.png"}
        for picture, file in [(photo(90, 1280, 320), b"photos/1280.jpg"), ({"document": document}, b"documents/1.png")]:
            with self.subTest(file=file):
                self.requests.clear()
                [answer] = await self.send(caption="/saucenao", message_id=7, **picture)
                self.assertEqual(shown(answer), "1. Painter: [Pixiv](https://example.com/art)\n")
                self.assertEqual(answer["reply_parameters"]["message_id"], 7)
                self.assertEqual(self.telegram.sent("deleteMessage"), [])
                [request] = self.requests
                self.assertIn(b"content of " + file, request.content)

    async def test_picture_may_be_the_message_replied_to(self):
        [answer] = await self.send("/saucenao", message_id=8, reply_to_message=message(message_id=7, **photo(90)))
        self.assertEqual(shown(answer), "1. Painter: [Pixiv](https://example.com/art)\n")
        self.assertEqual(answer["reply_parameters"]["message_id"], 7)
        self.assertEqual([deleted["message_id"] for deleted in self.telegram.sent("deleteMessage")], [8])

    async def test_all_databases_are_asked_for_json(self):
        await self.send(caption="/saucenao", **photo(90))
        [request] = self.requests
        self.assertEqual((request.method, request.url.path), ("POST", "/search.php"))
        self.assertEqual(dict(request.url.params), {
            "api_key": "sauce-key", "db": "999", "output_type": "2", "numres": "6",
            "testmode": "0", "hide": "0", "frame": "1", "bgcolor": "none",
        })

    async def test_answer_lists_the_three_best_matches(self):
        def match(similarity, name, **data):
            return {"header": {"similarity": similarity, "thumbnail": "", "index_id": 5, "index_name": name}, "data": data}

        self.answer = httpx.Response(200, json={"header": FOUND["header"], "results": [
            match("60.5", "Third", creator=["A_b", "C"], ext_urls=["https://example.com/3"]),
            match("9.5", "Fourth", author_name="D"),
            match("100.0", "H-Magazines", member_name="E", ext_urls=["https://example.com/a_b?c=1&d=2", "https://x.y"]),
            match("90.1", "Without an address", author_name="F"),
        ]})
        [answer] = await self.send(caption="/saucenao", **photo(90))
        self.assertEqual(shown(answer).splitlines(), [
            "1. E: [H-Magazines](https://example.com/a_b?c=1&d=2)",
            "2. F: Without an address",
            "3. A_b: [Third](https://example.com/3)",
        ])
        self.assertEqual(answer["link_preview_options"], {"is_disabled": True})

    async def test_nothing_found(self):
        for results in [[], None]:
            with self.subTest(results=results):
                self.answer = httpx.Response(200, json={"header": FOUND["header"], "results": results})
                [answer] = await self.send(caption="/saucenao", **photo(90))
                self.assertEqual(answer["text"], "没有找到相似的图片哦😢")

    async def test_command_without_a_picture(self):
        for reply in [{}, {"reply_to_message": message("你好")}]:
            with self.subTest(reply=reply):
                [answer] = await self.send("/saucenao", **reply)
                self.assertEqual(answer["text"], "没有发现图片文件哦🤨")
                self.assertEqual(self.telegram.sent("deleteMessage"), [])
        self.assertEqual(self.requests, [])

    async def test_failure_is_reported_and_its_reason_logged(self):
        def refuse(**header):
            return httpx.Response(200, json={"header": FOUND["header"] | header, "results": []})

        for answer, reason in [
            (refuse(user_id="0"), "Invalid API key"),
            (refuse(short_remaining=-1), "30 seconds limit reached"),
            (refuse(long_remaining=-1), "24 hours limit reached"),
            (refuse(status=1), "status > 0"),
            (refuse(status=-1), "status < 0"),
            (httpx.Response(403), "Invalid API key"),
            (httpx.Response(413), "File is too large"),
            (httpx.Response(429, json={"header": {"message": "Daily Search Limit Exceeded"}}), "24 hours limit reached"),
            (httpx.Response(429, json={"header": {"message": "Search Rate Too High"}}), "30 seconds limit reached"),
            (httpx.Response(502), "status code 502"),
        ]:
            with self.subTest(reason, status=answer.status_code):
                logged_before = len(self.log.getvalue())
                self.answer = answer
                [reply] = await self.send(caption="/saucenao", **photo(90))
                self.assertEqual(reply["text"], "服务器返回错误，请稍后再试")
                self.assertRegex(self.log.getvalue()[logged_before:], rf"\[WARNING\].*{reason}")


if __name__ == "__main__":
    unittest.main()
