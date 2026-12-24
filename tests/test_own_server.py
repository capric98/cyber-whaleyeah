"""Check how the bot uses a Bot API server of the user's own, and how it changes between this and that of Telegram."""

import contextlib
import io
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

import httpx

from fake_ai import JPEG, PHOTO, PICTURE, PNG, AITestCase
from fake_bot import BotTestCase
from fake_server import configured
from fake_telegram import TOKEN, FakeTelegram, message, shown
from test_saucenao import FOUND
from whaleyeah.__main__ import main
from whaleyeah.legacy.history.__main__ import main as main_of_the_move
from whaleyeah.tg import media


TELEGRAM = "https://api.telegram.org"
OWN_SERVER = "http://whaleyeah-bot-api:8081"
ANSWER = "1. Painter: [Pixiv](https://example.com/art)"  # to a picture
LIMIT = 20 * 2**20  # bytes of a file that the server of Telegram lets a bot download
WEBHOOK = {"webhook": "https://bot.example.com/path", "listen": "127.0.0.1:8443", "secret": "webhook-password"}


def server_is(address):
    return patch.dict(os.environ, {"TELEGRAM_API_URL": address})


class ChoiceTests(BotTestCase):
    async def test_all_requests_go_to_one_server(self):
        for address, server in [("", TELEGRAM), (OWN_SERVER, OWN_SERVER), (f"{OWN_SERVER}/", OWN_SERVER)]:
            with self.subTest(address=address), server_is(address):
                self.telegram.servers.clear()
                await self.start_bot()
                self.assertEqual(len(await self.send("/help")), 1)
                await self.stop_bot()
                self.assertEqual(self.telegram.servers, {server})

    async def test_variable_may_be_missing(self):
        with server_is(""):
            del os.environ["TELEGRAM_API_URL"]
            await self.start_bot()
        self.assertEqual(self.telegram.servers, {TELEGRAM})


class SharedFilesTestCase(BotTestCase):
    """The user's own server does not send files. It names where they are in a directory that it shares with the bot."""

    def setUp(self):
        super().setUp()
        self.enterContext(server_is(OWN_SERVER))
        # The server names the directory of a bot after its token.
        self.telegram.folder = Path(self.enterContext(TemporaryDirectory()), TOKEN)
        self.telegram.folder.mkdir()
        del self.websites["api.telegram.org"]
        self.reads = []  # how many bytes were read at once, and whether the event loop had to wait
        read = media._read

        def note(path, size):
            content = read(path, size)
            self.reads.append((len(content), threading.current_thread() is threading.main_thread()))
            return content

        self.enterContext(patch.object(media, "_read", note))

    def share(self, **files):
        for name, content in files.items():
            (self.telegram.folder / name.replace("_", ".")).write_bytes(content)


class SharedAttachmentTests(SharedFilesTestCase, AITestCase):
    def setUp(self):
        super().setUp()
        self.share(photo_jpg=JPEG, picture_png=PNG)

    async def test_attachments_are_read(self):
        await self.start()
        for name, service in self.services.items():
            with self.subTest(name):
                await self.ask(caption=f"/{name} compare", **PHOTO, reply_to_message=message(caption="Original", **PICTURE))
                self.assertEqual(service.turns(), [
                    ("user", "Original", f"image/png {PNG}"), ("user", "compare", f"image/jpeg {JPEG}"),
                ])
        self.assertEqual({waits for _, waits in self.reads}, {False})
        self.assertEqual(self.telegram.timeouts["getFile"]["read_timeout"], 30)  # while the server downloads the file

    async def test_no_more_is_read_of_a_large_attachment_than_shows_its_size(self):
        """Telegram does not always tell the size."""
        await self.start(max_attachment_size="1KiB")
        for size, answer in [(1024, "Hello world"), (1025, "附件超出 1 KiB 大小限制！"), (5000, "附件超出 1 KiB 大小限制！")]:
            self.share(photo_jpg=bytes(size))
            for name in self.services:
                with self.subTest(name, size=size):
                    self.reads.clear()
                    self.assertEqual(await self.ask(caption=f"/{name} describe", **PHOTO), [answer])
                    self.assertEqual(self.reads, [(min(size, 1025), False)])

    async def test_attachment_that_cannot_be_read_is_reported_without_the_token(self):
        # The library takes a path that the bot cannot see for a part of an address.
        self.websites["whaleyeah-bot-api"] = lambda request: httpx.Response(404)
        denied = PermissionError(13, "Permission denied", str(self.telegram.folder / "photo.jpg"))
        await self.start()
        for problem, patcher in [
            ("404", patch.object(self.telegram, "folder", Path("/not/shared", TOKEN))),
            ("Permission denied", patch.object(media, "_read", side_effect=denied)),
        ]:
            for name, service in self.services.items():
                with self.subTest(name, problem=problem), patcher:
                    self.log.truncate(0)
                    [report] = await self.ask(caption=f"/{name} describe", **PHOTO)
                    self.assertTrue(report.startswith("failed to download attachment: "), report)
                    for text in [report, self.log.getvalue()]:
                        self.assertIn(problem, text)
                        self.assertIn("/photo.jpg", text)
                        self.assertNotIn("fake-secret", text)
                    self.assertEqual(service.requests, [])


class SharedPictureTests(SharedFilesTestCase):
    async def asyncSetUp(self):
        self.requests = []
        self.websites["saucenao.com"] = self.serve
        self.share(photo_jpg=JPEG)
        await self.start_bot(plugins={"saucenao": {"api_key": "sauce-key"}})

    def serve(self, request):
        self.requests.append(request)
        return httpx.Response(200, json=FOUND)

    async def test_picture_is_read_and_uploaded_without_the_token(self):
        [answer] = await self.send(caption="/saucenao", **PHOTO)
        self.assertEqual(shown(answer), ANSWER)
        [request] = self.requests
        self.assertIn(b'filename="image.jpg"', request.content)
        self.assertIn(JPEG, request.content)
        self.assertNotIn(b"fake-secret", request.content)
        self.assertEqual(self.reads, [(len(JPEG), False)])
        self.assertEqual(self.telegram.timeouts["getFile"]["read_timeout"], 30)

    async def test_large_file_without_a_size_is_not_uploaded(self):
        """The server has downloaded it already, but nothing else has to suffer from it."""
        document = {"document": {"file_id": "photo.jpg", "file_unique_id": "1"}}
        for size, is_accepted in [(LIMIT, True), (LIMIT + 1, False), (LIMIT + 1000, False)]:
            with self.subTest(size=size):
                self.requests.clear()
                self.reads.clear()
                with open(self.telegram.folder / "photo.jpg", "wb") as file:
                    file.truncate(size)
                [answer] = await self.send(caption="/saucenao", **document)
                self.assertEqual(shown(answer), ANSWER if is_accepted else "服务器返回错误，请稍后再试")
                self.assertEqual(len(self.requests), is_accepted)
                self.assertEqual(self.reads, [(min(size, LIMIT + 1), False)])


class ToolTests(unittest.TestCase):
    def setUp(self):
        self.telegram = FakeTelegram()
        self.telegram.results["getWebhookInfo"] = {"url": "", "has_custom_certificate": False, "pending_update_count": 7}

    def run_tool(self, program, command, **settings):
        output = io.StringIO()
        with configured(self.telegram, output, **settings) as config, contextlib.redirect_stdout(output):
            with self.assertRaises(SystemExit) as end:
                program([command, "-c", str(config)])
        self.assertNotIn("fake-secret", output.getvalue())
        return end.exception.code, output.getvalue()

    def test_bot_is_logged_out_of_the_server_that_it_uses(self):
        for address, server, answer in [
            ("", TELEGRAM, "logged out of the Bot API server of Telegram, which refuses it for the next 10 minutes"),
            (OWN_SERVER, OWN_SERVER, "logged out of your own Bot API server"),
        ]:
            with self.subTest(server), server_is(address):
                self.telegram.calls.clear()
                self.telegram.servers.clear()
                code, output = self.run_tool(main, "log-out")
                self.assertEqual(code, 0)
                self.assertIn(answer, output)
                self.assertEqual([method for method, _ in self.telegram.calls], ["getMe", "logOut"])
                self.assertEqual(self.telegram.servers, {server})

    def test_failed_logout(self):
        for method, error, reason in [
            ("getMe", "Unauthorized", r"The token `123456:\*{11}` was rejected"),
            ("getMe", "Bad Request: logged out", "Logged out"),
            ("logOut", "Too Many Requests: retry after 5", "Flood control"),
        ]:
            with self.subTest(method, error=error), server_is(""):
                self.telegram.errors = {method: error}
                code, output = self.run_tool(main, "log-out")
                self.assertEqual(code, 1)
                self.assertRegex(output, f"The bot could not be logged out: .*{reason}")

    def test_webhook_is_removed_from_the_server_that_has_it(self):
        with server_is(OWN_SERVER):
            code, _ = self.run_tool(main_of_the_move, "pause", **WEBHOOK)
        self.assertEqual((code, self.telegram.servers), (0, {OWN_SERVER}))


if __name__ == "__main__":
    unittest.main()
