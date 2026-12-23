"""Check the independent reading of documents and exports: against what is expected, and against the other tools."""

import io
import json
import math
import random
import re
import unittest

from fake_export import GROUP_ID, START, edited, exported, service
from fake_telegram import BOT, BOT_ID, MEMBER, message
from legacy.fake_mongodb import document_of, examples, recorded
from test_history_messages import marked
from whaleyeah.features.history.messages import LeftOut, from_export
from whaleyeah.features.history.store import Version, clean
from whaleyeah.legacy.history.copying import Old, read_document as copy_document
from whaleyeah.legacy.history.evidence import OLD_IMPORT, Export, Seen, read_document, read_exported
from whaleyeah.tg.commands import NON_ASCII, CommandRule
from whaleyeah.tool import Problem


COMMANDS = ["help", "gemini", NON_ASCII]
RULE = CommandRule(COMMANDS, None)


def seen_as(version):
    """What the evidence should say about a version that another tool has read."""
    if not isinstance(version, Version):
        return None
    return Seen(
        chat=version.chat_id, id=version.message_id, edited=version.edited_at.timestamp() if version.edited_at else -math.inf,
        recorded=version.recorded, revision=version.revision if version.recorded else 0, sent=version.sent_at.timestamp(),
        sender=version.sender_id, name=clean(version.sender_name), kind=version.kind, text=version.text, original=version.original,
    )


class DocumentTests(unittest.TestCase):
    def read(self, document):
        return read_document(document, [GROUP_ID], COMMANDS)

    def test_every_shape_of_the_past(self):
        for example in examples():
            expected = example["expected"]
            with self.subTest(example["what"], commit=example["commit"]):
                seen = self.read(example["document"])
                if isinstance(expected, str):
                    self.assertIsInstance(seen, str)
                    self.assertEqual(seen == OLD_IMPORT, expected == "OLD_IMPORT")
                else:
                    self.assertEqual([seen.kind, seen.text, None if seen.edited == -math.inf else seen.edited], expected)
                    self.assertEqual((seen.sender, seen.name, seen.original), (43, "李雷 Li", example["document"]["json"]))

    def test_messages_that_do_not_belong_into_the_history(self):
        for reason, fields in {
            "in chats that are not configured": {"chat": {"id": 5, "type": "private"}},
            "forwarded": {"forward_origin": {"type": "user", "date": 1, "sender_user": MEMBER}},
            "sent through an inline bot": {"via_bot": BOT}, "not sent by a person": {"sender": BOT},
            "with rich content": {"rich_message": {}}, "a command, or without text": {"text": "/help@any_bot me"},
        }.items():
            with self.subTest(reason):
                self.assertEqual(self.read(recorded(**{"text": "hello", "update_id": 1, **fields})), reason)

    def test_edit_that_leaves_nothing_to_search(self):
        for text in ("/help", "/拍 x", "\0"):
            for kind, fields in (("edited_message", {}), ("message", {"edit_date": 5})):
                seen = self.read(recorded(text, update_id=1, kind=kind, **fields))
                self.assertEqual((seen.text, seen.edited), ("", fields.get("edit_date", -math.inf)))

    def test_documents_that_contradict_themselves(self):
        for field in ("chat", "mid", "from"):
            document = recorded("hello", update_id=1)
            document[field] += 1
            with self.subTest(field), self.assertRaises(ValueError):
                self.read(document)


class ExportedTests(unittest.TestCase):
    def test_messages_that_do_not_belong_into_the_history(self):
        for reason, sent in {
            "no message, or one that Telegram Desktop does not know": service(1),
            "forwarded": exported(1, "x", forwarded_from=None), "sent through an inline bot": exported(1, "x", via_bot="@gif"),
            "not sent by a person": exported(1, "x", from_id="chat5"), "with rich content": exported(1, ..., rich_message={}),
            "a command, or without text": exported(1, marked("/help@any_bot", " me")),
        }.items():
            with self.subTest(reason):
                self.assertEqual(read_exported(sent, GROUP_ID, COMMANDS, [BOT_ID]), reason)
        self.assertEqual(read_exported(exported(1, "x", from_id=f"user{BOT_ID}"), GROUP_ID, COMMANDS, [BOT_ID]), "not sent by a person")

    def test_unexpected_shapes(self):
        for fields in ({"type": "news"}, {"from_id": ...}, {"from_id": "userx"}, {"from_id": "bot7"}, {"from_id": "user5 "}, {"from_id": "channel"}, {"date_unixtime": ...}, {"text": [5]}, {"id": "1"}, {"id": 1.5}, {"id": True}):
            with self.subTest(fields), self.assertRaises((ValueError, KeyError, TypeError)):
                read_exported(exported(1, "x", **fields) if "id" not in fields else exported(1, "x") | fields, GROUP_ID, COMMANDS, [])

    def test_commands_without_ascii(self):
        """They count only if the bot has such commands."""
        for commands, text in ((COMMANDS, None), (["help"], "/拍 x")):
            seen = read_exported(exported(1, "/拍 x"), GROUP_ID, commands, [])
            self.assertEqual(seen.text if isinstance(seen, Seen) else None, text)

    def test_all_fields(self):
        sent = exported(5, ["看 ", {"type": "link", "text": "a\0b"}], photo="x", **{"from": None}, **edited(500))
        self.assertEqual(read_exported(sent, GROUP_ID, COMMANDS, []), Seen(
            chat=GROUP_ID, id=5, edited=START + 500, recorded=False, revision=0, sent=START + 300, sender=43, name="Deleted Account",
            kind="photo", text="看 ab",
        ))


class AgreementTests(unittest.TestCase):
    """Two independent ways to read the same must agree on whatever is thrown at them."""

    TEXTS = ["hello", "", "/help", "/Help@x_bot me", "/other", "/拍 x", " /拍", "\n/拍\n1", "say /help", "/a\n拍 b", "a\0", "\ud83d", "[图片] x", "/", "/拍",
             "\N{NO-BREAK SPACE}/拍 x", "é", "/help，你好", " "]
    MEDIA = ["photo", "video", "animation", "document", "audio", "voice", "sticker", None, None, None]

    def setUp(self):
        self.random = random.Random(7)

    def sometimes(self, **fields):
        return {name: self.random.choice(value) if isinstance(value, list) else value
                for name, value in fields.items() if self.random.random() < 0.15}

    def test_documents(self):
        kept = 0
        file = {"file_id": "f", "file_unique_id": "u", "width": 1, "height": 1, "duration": 1, "is_animated": False, "is_video": False}
        for number in range(3000):
            text, media = self.random.choice(self.TEXTS), self.random.choice(self.MEDIA)
            content = {"text": text}
            if media:
                sticker = {"type": "regular"} if media == "sticker" else {}
                content = {media: [file] if media == "photo" else file | sticker, **({"caption": text} if text else {})}
                if media == "animation":
                    content["document"] = file
            sent = message(**content, message_id=number + 1, **{"sender": MEMBER | self.sometimes(first_name=["", "\0"], last_name=["Last", "\0", ""]), **self.sometimes(
                edit_date=[1600000000, 1600000001], via_bot=BOT, sender_chat={"id": GROUP_ID, "type": "supergroup", "title": "x"},
                forward_origin={"type": "hidden_user", "date": 1, "sender_user_name": "x"}, sender=BOT, rich_message={},
                chat=[{"id": 43, "type": "private"}],
            )})
            update = {"update_id": number, self.random.choice(["message", "edited_message"]): sent}
            document = document_of(self.random.choice([update, sent]), sent)
            version = copy_document(document, [GROUP_ID], RULE)
            seen = read_document(document, [GROUP_ID], COMMANDS)
            with self.subTest(document["json"]):
                self.assertNotIsInstance(version, Old)
                self.assertEqual(seen if isinstance(seen, Seen) else None, seen_as(version))
            kept += isinstance(seen, Seen)
        self.assertGreater(kept, 500)

    def test_exported_messages(self):
        kept = 0
        kinds = ["video_file", "animation", "audio_file", "voice_message", "sticker", "video_message"]
        for number in range(3000):
            text = self.random.choice(self.TEXTS)
            if command := re.match(r"/\w+(@\w+)?", text, re.ASCII):  # Telegram marks it.
                text = marked(command[0], text[command.end():])
            elif self.random.random() < 0.3:
                text = [{"type": "bold", "text": text}, self.random.choice(["", " x"])]
            sent = exported(number, text, **self.sometimes(
                photo="x", file="x", media_type=kinds, poll={}, forwarded_from=None, via_bot="x", edited_unixtime=["1600000000"],
                rich_message={}, from_id=["user5", "channel5", "chat5", f"user{BOT_ID}"], type=["service", "unsupported"],
                location_information={}, paid_stars_amount=5,
            ) | {"from": self.random.choice(["Name", None, "a\0", "\0"])})
            version = from_export(sent, GROUP_ID, 9, RULE, [BOT_ID])
            seen = read_exported(sent, GROUP_ID, COMMANDS, [BOT_ID])
            with self.subTest(sent):
                self.assertEqual(seen if isinstance(seen, Seen) else None, seen_as(version))
                self.assertEqual(isinstance(seen, str), isinstance(version, LeftOut))
            kept += isinstance(seen, Seen)
        self.assertGreater(kept, 500)


class ExportFileTests(unittest.TestCase):
    MESSAGES = [exported(1, '"messages": [ {}]'), exported(-2, "😀看"), {"id": 3, "nested": [[{}]], "text": "}]"}, 512345, "text", exported(4, "é" * 50)]

    def content(self, **options):
        header = {"name": '"messages": [', "type": "public_supergroup", "id": 1145141919}
        return json.dumps(header | {"messages": self.MESSAGES}, **options).encode()

    def test_any_size_of_a_step(self):
        for content in (self.content(), self.content(ensure_ascii=False, indent=1), self.content(separators=(",", ":"))):
            for size in (1, 2, 3, 7, 100, 10**6):
                export = Export(io.BytesIO(content), size)
                self.assertEqual((export.chat, list(export.messages())), (GROUP_ID, self.MESSAGES))

    def test_damaged_files(self):
        whole = self.content(ensure_ascii=False)
        start = whole.index(b"[", whole.index(b'"id"'))
        for cut in range(start + 1, len(whole)):
            for size in (50, 10**6):
                with self.subTest(cut=cut), self.assertRaisesRegex(Problem, "damaged"):
                    list(Export(io.BytesIO(whole[:cut]), size).messages())
        for content in (whole + b"x", whole[:-1] + b', "more": 1}', whole.replace(b"nested", b'nes"ted'), whole.replace("é".encode(), b"\xff", 1)):
            with self.assertRaisesRegex(Problem, "damaged"):
                list(Export(io.BytesIO(content)).messages())

    def test_other_files(self):
        for content in (b"", b"{}", b"<html>", b'{"messages": 5}', b'{"id": 5, "type": "private_supergroup"}'):
            with self.subTest(content), self.assertRaisesRegex(Problem, "no messages"):
                Export(io.BytesIO(content))
        with self.assertRaisesRegex(Problem, "not the export of a supergroup"):
            Export(io.BytesIO(b'{"id": 5, "type": "private_group", "messages": []}')).chat
