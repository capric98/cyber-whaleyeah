"""Check what /saucenao sends to saucenao.com, and what it answers."""

import unittest

import httpx

from fake_bot import BotTestCase
from fake_telegram import message, shown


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


def photo(*sizes):
    return {"photo": [
        {"file_id": f"photos/{width}.jpg", "file_unique_id": str(width), "width": width, "height": 90} for width in sizes
    ]}


DOCUMENT = {"document": {"file_id": "documents/1.png", "file_unique_id": "1", "file_name": "my-holiday.png"}}


def match(similarity, name, **data):
    return {"header": {"similarity": similarity, "thumbnail": "", "index_id": 5, "index_name": name}, "data": data}


class SauceNaoTests(BotTestCase):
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
        for picture, file in [(photo(90, 1280, 320), b"photos/1280.jpg"), (DOCUMENT, b"documents/1.png")]:
            with self.subTest(file=file):
                self.requests.clear()
                [answer] = await self.send(caption="/saucenao", message_id=7, **picture)
                self.assertEqual(shown(answer), "1. Painter: [Pixiv](https://example.com/art)")
                self.assertEqual(answer["reply_parameters"]["message_id"], 7)
                self.assertEqual(self.telegram.sent("deleteMessage"), [])
                [request] = self.requests
                self.assertIn(b"content of " + file, request.content)

    async def test_picture_may_be_the_message_replied_to(self):
        for picture, file in [(photo(90, 1280, 320), b"photos/1280.jpg"), (DOCUMENT, b"documents/1.png")]:
            with self.subTest(file=file):
                self.requests.clear()
                [answer] = await self.send("/saucenao", message_id=8, reply_to_message=message(message_id=7, **picture))
                self.assertEqual(shown(answer), "1. Painter: [Pixiv](https://example.com/art)")
                self.assertEqual(answer["reply_parameters"]["message_id"], 7)
                self.assertEqual([deleted["message_id"] for deleted in self.telegram.sent("deleteMessage")], [8])
                [request] = self.requests
                self.assertIn(b"content of " + file, request.content)

    async def test_picture_is_uploaded_without_the_bot_token_or_the_file_name(self):
        for picture, name, content_type in [
            (photo(90), b"image.jpg", b"image/jpeg"), (DOCUMENT, b"image.png", b"image/png"),
        ]:
            with self.subTest(name=name):
                self.requests.clear()
                await self.send("/saucenao", reply_to_message=message(**picture))
                [request] = self.requests
                self.assertEqual(request.url.host, "saucenao.com")
                self.assertIn(b'name="file"; filename="%s"\r\nContent-Type: %s\r\n' % (name, content_type), request.content)
                sent = f"{request.url} {request.headers}".encode() + request.content
                for private in [b"fake-secret", b"api.telegram.org", b"holiday"]:
                    self.assertNotIn(private, sent)

    async def test_name_of_the_file_may_contain_any_character(self):
        for name in ["documents/1.jp%67", "documents/1.jpg#2", "documents/1.jpg?2", "documents/1 图.png"]:
            with self.subTest(name=name):
                self.requests.clear()
                self.telegram.files[name] = b"content"
                [answer] = await self.send(caption="/saucenao", document=DOCUMENT["document"] | {"file_id": name})
                self.assertEqual(shown(answer), "1. Painter: [Pixiv](https://example.com/art)")
                self.assertEqual(len(self.requests), 1)

    async def test_file_is_refused_if_the_server_of_telegram_would_refuse_it(self):
        """One of the user's own takes any size, so that anybody could fill the disk and the memory."""
        for size, is_accepted in [(20 * 2**20, True), (20 * 2**20 + 1, False)]:
            with self.subTest(size=size):
                self.requests.clear()
                [answer] = await self.send(caption="/saucenao", document=DOCUMENT["document"] | {"file_size": size})
                self.assertEqual(
                    shown(answer), "1. Painter: [Pixiv](https://example.com/art)" if is_accepted else "服务器返回错误，请稍后再试",
                )
                self.assertEqual((len(self.telegram.sent("getFile")), len(self.requests)), (is_accepted, is_accepted))
        self.assertRegex(self.log.getvalue(), r"\[WARNING\].*the file is too big")

    async def test_command_that_cannot_be_deleted_is_answered_all_the_same(self):
        self.telegram.errors["deleteMessage"] = "Bad Request: message can't be deleted"
        [answer] = await self.send("/saucenao", reply_to_message=message(message_id=7, **photo(90)))
        self.assertEqual(shown(answer), "1. Painter: [Pixiv](https://example.com/art)")
        self.assertEqual(answer["reply_parameters"]["message_id"], 7)
        self.assertRegex(self.log.getvalue(), r"\[WARNING\].*Message can't be deleted")

    async def test_all_databases_are_asked_for_json(self):
        await self.send(caption="/saucenao", **photo(90))
        [request] = self.requests
        self.assertEqual((request.method, request.url.path), ("POST", "/search.php"))
        self.assertEqual(dict(request.url.params), {
            "api_key": "sauce-key", "db": "999", "output_type": "2", "numres": "6",
            "testmode": "0", "hide": "0", "frame": "1", "bgcolor": "none",
        })
        self.assertEqual(set(request.extensions["timeout"].values()), {5})

    async def test_answer_lists_the_three_best_matches(self):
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

    async def test_what_the_website_does_not_know_is_left_out(self):
        for data, line in [
            ({}, "1. Pixiv"),
            ({"title": "Art", "author_name": None, "ext_urls": []}, "1. Pixiv"),
            ({"creator": [], "ext_urls": ["https://example.com/art"]}, "1. [Pixiv](https://example.com/art)"),
            ({"author_name": "", "member_name": "Painter"}, "1. Painter: Pixiv"),
            ({"ext_urls": ["http://example.com"]}, "1. [Pixiv](http://example.com)"),
            ({"ext_urls": ["tg://user?id=1"]}, "1. Pixiv"),  # Telegram would show a link to a user.
            ({"ext_urls": ["httpsomething"]}, "1. Pixiv"),
            ({"company": "Studio", "getchu_id": "7"}, "1. Studio: [Pixiv](http://www.getchu.com/soft.phtml?id=7)"),
        ]:
            with self.subTest(data=data):
                self.answer = httpx.Response(200, json={"header": FOUND["header"], "results": [match("90", "Pixiv", **data)]})
                [answer] = await self.send(caption="/saucenao", **photo(90))
                self.assertEqual(shown(answer), line)

    async def test_names_and_addresses_cannot_change_the_formatting(self):
        self.answer = httpx.Response(200, json={"header": FOUND["header"], "results": [
            match("90", "<b>Pixiv</b> & Co", author="</a>", ext_urls=['https://example.com/">?a=1&b=2']),
        ]})
        [answer] = await self.send(caption="/saucenao", **photo(90))
        self.assertEqual(shown(answer), '1. </a>: [<b>Pixiv</b> & Co](https://example.com/">?a=1&b=2)')

    async def test_nothing_found(self):
        for results in [[], None]:
            with self.subTest(results=results):
                self.answer = httpx.Response(200, json={"header": FOUND["header"], "results": results})
                [answer] = await self.send(caption="/saucenao", **photo(90))
                self.assertEqual(answer["text"], "没有找到相似的图片哦😢")

    async def test_command_without_a_picture(self):
        for reply in [{}, {"reply_to_message": message("你好")}]:
            with self.subTest(reply=reply):
                [answer] = await self.send("/saucenao", message_id=8, **reply)
                self.assertEqual(answer["text"], "没有发现图片文件哦🤨")
                self.assertEqual(answer["reply_parameters"]["message_id"], 8)
                self.assertEqual(self.telegram.sent("deleteMessage"), [])
        self.assertEqual(self.requests, [])

    async def test_failure_is_reported_and_its_reason_logged(self):
        def refuse(**header):
            return httpx.Response(200, json={"header": FOUND["header"] | header, "results": []})

        for answer, reason in [
            (refuse(user_id="0"), "Invalid API key"),
            (refuse(user_id="-1"), "user_id < 0"),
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
                picture = message(message_id=7, **photo(90))
                [reply] = await self.send("/saucenao", message_id=8, reply_to_message=picture)
                self.assertEqual(reply["text"], "服务器返回错误，请稍后再试")
                self.assertEqual(reply["reply_parameters"]["message_id"], 7)  # The command is already deleted.
                self.assertRegex(self.log.getvalue()[logged_before:], rf"\[WARNING\].*{reason}")

    async def test_result_that_cannot_be_shown_is_reported(self):
        for result, reason in [
            (match("90", None), "AttributeError"),
            (match("90", "Pixiv", author_name="Painter" * 999), "BadRequest: Message is too long"),
        ]:
            with self.subTest(reason):
                self.answer = httpx.Response(200, json={"header": FOUND["header"], "results": [result]})
                *_, reply = await self.send("/saucenao", reply_to_message=message(message_id=7, **photo(90)))
                self.assertEqual(reply["text"], "服务器返回错误，请稍后再试")
                self.assertEqual(reply["reply_parameters"]["message_id"], 7)
                self.assertRegex(self.log.getvalue(), rf"\[WARNING\].*{reason}")

    async def test_unreachable_website_is_reported_and_logged_without_the_key(self):
        def fail(request):
            raise httpx.ConnectError(f"no route to {request.url}")

        self.websites["saucenao.com"] = fail
        [reply] = await self.send(caption="/saucenao", **photo(90))
        self.assertEqual(reply["text"], "服务器返回错误，请稍后再试")
        self.assertRegex(self.log.getvalue(), r"\[WARNING\].*ConnectError: no route to https://saucenao\.com/")
        self.assertNotIn("sauce-key", self.log.getvalue())


class AccountTests(BotTestCase):
    async def test_search_without_an_account(self):
        def serve(request):
            self.assertNotIn("api_key", request.url.params)
            return httpx.Response(200, json=FOUND | {"header": FOUND["header"] | {"user_id": "0"}})

        self.websites["saucenao.com"] = serve
        self.telegram.files["photos/90.jpg"] = b"content"
        await self.start_bot(plugins={"saucenao": {"api_key": None}})
        [answer] = await self.send(caption="/saucenao", **photo(90))
        self.assertEqual(shown(answer), "1. Painter: [Pixiv](https://example.com/art)")

    async def test_missing_key_is_a_mistake(self):
        await self.start_bot(plugins={"saucenao": {}})
        self.assertRegex(self.log.getvalue(), r"\[WARNING\].*plugins\.saucenao\.api_key: Field required")
        self.assertEqual(await self.send(caption="/saucenao", **photo(90)), [])


if __name__ == "__main__":
    unittest.main()
