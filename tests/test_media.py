"""Check what is known about an attachment that Telegram hardly describes."""

import unittest
from unittest.mock import AsyncMock, patch

from telegram import Message

from fake_telegram import FakeTelegram, message
from whaleyeah.tg import media


class AttachmentTests(unittest.IsolatedAsyncioTestCase):
    async def test_attachment_without_a_name_and_a_type(self):
        bot = await FakeTelegram().make_bot()
        for kind in ["document", "audio"]:
            with self.subTest(kind), patch.object(media, "get_url_bytes", AsyncMock(return_value=b"content")):
                described = message(**{kind: {"file_id": "1", "file_unique_id": "1", "duration": 3}})
                extracted = await media.extract_media(Message.de_json(described, bot), 9, {kind})
                [attachment] = extracted.attachments
                self.assertEqual(
                    (attachment.file_name, attachment.mime_type, attachment.bytes),
                    (kind, "application/octet-stream", b"content"),
                )


if __name__ == "__main__":
    unittest.main()
