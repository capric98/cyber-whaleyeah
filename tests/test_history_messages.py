"""Check which messages the history keeps, and what it stores of them."""

from datetime import UTC, datetime
import unittest

from telegram import Update

from fake_export import GROUP_ID, START, edited, exported, service
from fake_telegram import BOT, BOT_ID, GROUP, MEMBER, PRIVATE_CHAT, message
from whaleyeah.features.history.messages import LeftOut, from_export, from_telegram
from whaleyeah.features.history.store import Version
from whaleyeah.tg.commands import NON_ASCII, CommandRule


COMMANDS = CommandRule(["help", "gemini", NON_ASCII], "whale_bot")
ANY_BOT = CommandRule(["help", "gemini", NON_ASCII], None)
OTHER_BOT = 99
CHANNEL = {"id": -1001999, "type": "channel", "title": "News"}
PHOTO = {"photo": [{"file_id": "f", "file_unique_id": "u", "width": 1, "height": 1}]}
FILE = {"file_id": "f", "file_unique_id": "u"}
VIDEO = {**FILE, "width": 1, "height": 1, "duration": 1}
SOUND = {**FILE, "duration": 1}
EDIT = START + 500


def marked(command, rest=""):
    """A text of an export that starts with a command."""
    return [{"type": "bot_command", "text": command}, rest]


def seconds(value):
    return datetime.fromtimestamp(value, UTC)


class TelegramTests(unittest.TestCase):
    def read(self, text=None, *, kind="message", commands=COMMANDS, sender=MEMBER, **fields):
        update = Update.de_json({"update_id": 7, kind: message(text, sender=sender, **fields)}, None)
        return from_telegram(update, [GROUP_ID, -1002], commands, "{...}")

    def test_all_fields(self):
        sender = {**MEMBER, "last_name": "Last"}
        self.assertEqual(
            self.read("hello", message_id=5, sender=sender),
            Version(
                chat_id=GROUP_ID, message_id=5, sender_id=43, sender_name="Member Last", sent_at=seconds(START + 300),
                edited_at=None, recorded=True, revision=7, kind="text", text="hello", original="{...}",
            ),
        )
        edit = self.read("hello!", kind="edited_message", edit_date=EDIT)
        self.assertEqual((edit.edited_at, edit.text), (seconds(EDIT), "hello!"))

    def test_account_without_a_name(self):
        for names, expected in (({"first_name": ""}, "Deleted Account"), ({"first_name": "", "last_name": "Li"}, "Li")):
            self.assertEqual(self.read("hello", sender={**MEMBER, **names}).sender_name, expected)

    def test_kinds(self):
        for content, kind in [
            (PHOTO, "photo"),
            ({"video": VIDEO}, "video"),
            ({"animation": VIDEO, "document": FILE}, "animation"),
            ({"audio": SOUND}, "audio"),
            ({"voice": SOUND}, "voice"),
            ({"document": FILE}, "document"),
            ({"paid_media": {"star_count": 1, "paid_media": []}}, "other"),
        ]:
            with self.subTest(kind):
                version = self.read(caption="看图", **content)
                self.assertEqual((version.kind, version.text), (kind, "看图"))

    def test_left_out(self):
        forward = {"type": "user", "date": START, "sender_user": MEMBER}
        for reason, fields in {
            LeftOut.OTHER_CHAT: {"chat": PRIVATE_CHAT},
            LeftOut.FORWARDED: {"forward_origin": forward},
            LeftOut.INLINE_BOT: {"via_bot": BOT},
            LeftOut.NOT_A_PERSON: {"sender": BOT},
        }.items():
            for edit in ({}, {"kind": "edited_message", "edit_date": EDIT}):
                with self.subTest(reason, edit=edit):
                    self.assertIs(self.read("hello", **fields, **edit), reason)
        self.assertIs(self.read("hello", sender_chat=CHANNEL), LeftOut.NOT_A_PERSON)
        self.assertIs(self.read("hello", sender=None, chat={**CHANNEL, "id": -1002}, kind="channel_post"), LeftOut.NOT_A_PERSON)
        self.assertIs(self.read(**PHOTO), LeftOut.NO_TEXT)
        self.assertIs(self.read("\0\ud83d"), LeftOut.NO_TEXT)

    def test_rich_message_does_not_replace_a_text(self):
        rich = {"rich_message": {"blocks": []}}
        self.assertIs(self.read(**rich), LeftOut.RICH)
        self.assertIs(self.read(kind="edited_message", edit_date=EDIT, **rich), LeftOut.RICH)

    def test_commands(self):
        for text in ("/help", "/Gemini@Whale_bot 你好", "/拍 一下"):
            with self.subTest(text):
                self.assertIs(self.read(text), LeftOut.COMMAND)
        self.assertIs(self.read(caption="/gemini", **PHOTO), LeftOut.COMMAND)
        for text in ("/other", "/help@other_bot", "say /help"):
            with self.subTest(text):
                self.assertEqual(self.read(text).text, text)
        self.assertIs(self.read("/help@other_bot", commands=ANY_BOT), LeftOut.COMMAND)

    def test_edit_that_leaves_nothing_to_search(self):
        for fields in ({"text": "/help"}, {"caption": "/help", **PHOTO}, PHOTO, {"text": "\0"}):
            for mark in ({"kind": "edited_message", "edit_date": EDIT}, {"kind": "edited_message"}, {"edit_date": EDIT}):
                with self.subTest(fields=fields, mark=mark):
                    version = self.read(**fields, **mark)
                    self.assertEqual((version.text, version.original), ("", "{...}"))
                    self.assertEqual(version.kind, "photo" if "photo" in fields else "text")
                    self.assertEqual(version.edited_at, seconds(EDIT) if "edit_date" in mark else None)

    def test_group_can_be_one_of_several(self):
        self.assertEqual(self.read("hello", chat={**GROUP, "id": -1002}).chat_id, -1002)


class ExportTests(unittest.TestCase):
    def read(self, text="", **fields):
        return from_export(exported(5, text, **fields), GROUP_ID, 3, ANY_BOT, [BOT_ID, OTHER_BOT])

    def test_all_fields(self):
        self.assertEqual(
            self.read("hello"),
            Version(
                chat_id=GROUP_ID, message_id=5, sender_id=43, sender_name="Member", sent_at=seconds(START + 300),
                edited_at=None, recorded=False, revision=3, kind="text", text="hello",
            ),
        )
        edit = self.read("hello!", **edited(500))
        self.assertEqual((edit.edited_at, edit.text), (seconds(EDIT), "hello!"))

    def test_text_with_formatted_parts(self):
        link = {"type": "link", "text": "https://example.com"}
        self.assertEqual(self.read(["看 ", link, " 和 ", link]).text, "看 https://example.com 和 https://example.com")

    def test_sender_without_a_name(self):
        self.assertEqual(self.read("hello", **{"from": None}).sender_name, "Deleted Account")
        self.assertEqual(self.read("hello", **{"from": ...}).sender_name, "Deleted Account")

    def test_kinds(self):
        file = {"file": "(File not included.)", "file_name": "a"}
        for content, kind in [
            ({"photo": "photos/1.jpg"}, "photo"),
            ({**file, "media_type": "video_file"}, "video"),
            ({**file, "media_type": "animation"}, "animation"),
            ({**file, "media_type": "audio_file"}, "audio"),
            ({**file, "media_type": "voice_message"}, "voice"),
            (file, "document"),
            ({**file, "media_type": "sticker"}, "other"),
            ({"poll": {"question": "?"}}, "other"),
            ({"paid_stars_amount": 5}, "other"),
            ({"reply_to_message_id": 4, "reactions": []}, "text"),
        ]:
            with self.subTest(content=content):
                version = self.read("看图", **content)
                self.assertEqual((version.kind, version.text), (kind, "看图"))

    def test_left_out(self):
        for reason, fields in {
            LeftOut.UNSUPPORTED: {"type": "unsupported"},
            LeftOut.FORWARDED: {"forwarded_from": None},
            LeftOut.INLINE_BOT: {"via_bot": "@gif"},
            LeftOut.NOT_A_PERSON: {"from_id": "channel1145141919"},
        }.items():
            for edit in ({}, edited(500)):
                with self.subTest(reason, edit=edit):
                    self.assertIs(self.read("hello", **fields, **edit), reason)
        for bot in (BOT_ID, OTHER_BOT):
            self.assertIs(self.read("hello", from_id=f"user{bot}"), LeftOut.NOT_A_PERSON)
        self.assertIs(self.read("", photo="photos/1.jpg"), LeftOut.NO_TEXT)
        self.assertIs(from_export(service(5), GROUP_ID, 3, ANY_BOT, []), LeftOut.SERVICE)
        self.assertIs(from_export({"id": 5, "type": "unsupported"}, GROUP_ID, 3, ANY_BOT, []), LeftOut.UNSUPPORTED)

    def test_rich_message_does_not_replace_a_text(self):
        for edit in ({}, edited(500)):
            self.assertIs(self.read(..., rich_message={"blocks": []}, **edit), LeftOut.RICH)

    def test_commands(self):
        for text in (marked("/help"), marked("/Gemini", " 你好"), marked("/help@other_bot"), "/拍 一下"):
            with self.subTest(text=text):
                self.assertIs(self.read(text), LeftOut.COMMAND)
        self.assertIs(self.read(marked("/gemini", " 看图"), photo="photos/1.jpg"), LeftOut.COMMAND)
        for text, stored in (
            (marked("/other"), "/other"), (["say ", *marked("/help")], "say /help"), ("/help", "/help"),
            ([{"type": "bold", "text": "/help"}], "/help"),
        ):
            with self.subTest(text=text):
                self.assertEqual(self.read(text).text, stored)
        self.assertEqual(self.read("/拍 一下", photo="photos/1.jpg").text, "/拍 一下")

    def test_edit_that_leaves_nothing_to_search(self):
        for fields, kind in (({"text": marked("/help")}, "text"), ({"photo": "photos/1.jpg"}, "photo")):
            with self.subTest(fields=fields):
                version = self.read(**fields, **edited(500))
                self.assertEqual((version.text, version.kind, version.edited_at), ("", kind, seconds(EDIT)))

    def test_unexpected_forms(self):
        for fields in (
            {"type": "story"}, {"type": ...}, {"from_id": ...}, {"from_id": 43}, {"from_id": "userx"}, {"text": ...},
            {"text": None}, {"text": {"type": "bold", "text": "x"}}, {"text": [{"type": "bold"}]}, {"text": [["x"]]},
            {"date_unixtime": ...}, {"date_unixtime": ""}, {"edited_unixtime": None}, {"id": "5"}, {"id": True},
        ):
            with self.subTest(fields=fields), self.assertRaises((AttributeError, KeyError, TypeError, ValueError)):
                self.read(**{"text": "hello", **fields})
