"""Check the conversation with AI services, which is the same for all of them, with each service and format."""

import asyncio
from datetime import UTC, datetime
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

import httpx
import httpx2

from fake_ai import JPEG, KEY, PHOTO, PICTURE, PNG, AITestCase, Reply
from fake_telegram import GROUP, MEMBER, PRIVATE_CHAT, message


JPEG_TURN, PNG_TURN = f"image/jpeg {JPEG}", f"image/png {PNG}"
ANSWER = ("assistant", "Hello world")
FLOOD = "Too Many Requests: retry after 100"
BLOCKED = "Forbidden: bot was blocked by the user"


class AnswerTests(AITestCase):
    async def test_answer_streams_into_drafts_of_a_private_chat(self):
        await self.start()
        for name, service in self.services.items():
            with self.subTest(name):
                async def until_shown():
                    """Wait until the draft has all that the service has sent."""
                    sent.append(parts[len(sent)])
                    async with asyncio.timeout(5):
                        while self.telegram.sent("sendRichMessageDraft")[-1:] != [{
                            "chat_id": 42, "draft_id": unittest.mock.ANY, "message_thread_id": 7,
                            "rich_message": {"markdown": "".join(sent)},
                        }]:
                            await asyncio.sleep(0.001)

                parts, sent = ["One", " two", " three"], []
                service.replies = [Reply(parts=parts, pause=until_shown)] if service.streams else [Reply(parts=parts)]
                answers = await self.ask(f"/{name} hi", chat=PRIVATE_CHAT, message_thread_id=7)
                self.assertEqual(answers, ["One two three"])
                self.assertRegex(" ".join(name for name, _ in self.telegram.calls), "^(getChatAdministrators )?sendChatAction ")
                [final] = self.telegram.sent("sendRichMessage")
                self.assertEqual((final["chat_id"], final["message_thread_id"]), (42, 7))
                drafts = [draft["rich_message"]["markdown"] for draft in self.telegram.sent("sendRichMessageDraft")]
                for draft in drafts:
                    self.assertTrue(draft and "One two three".startswith(draft), draft)
                self.assertEqual(service.open_streams, 0)

    async def test_answer_replies_to_the_command_or_to_what_that_replies_to(self):
        await self.start()
        for name, service in self.services.items():
            with self.subTest(name):
                for fields, target in [({}, 501), ({"reply_to_message": message("Look", message_id=502)}, 502)]:
                    self.assertEqual(await self.ask(f"/{name} hi", message_id=501, **fields), ["Hello world"])
                    [answer] = self.telegram.sent("sendRichMessage")
                    self.assertEqual((answer["chat_id"], answer["reply_parameters"]["message_id"]), (GROUP["id"], target))
                self.assertEqual(self.telegram.sent("sendRichMessageDraft"), [])  # Groups have none.

    async def test_preview_appears_in_the_topic_of_the_command(self):
        await self.start()
        for name, service in self.services.items():
            with self.subTest(name):
                async def until_shown():
                    async with asyncio.timeout(5):
                        while service.streams and not self.telegram.sent("sendRichMessageDraft"):
                            await asyncio.sleep(0.001)

                service.replies = [Reply(parts=["Hello"], pause=until_shown)]
                await self.ask(
                    f"/{name} hi", chat=PRIVATE_CHAT, message_thread_id=7, is_topic_message=True,
                    reply_to_message=message("Look", chat=PRIVATE_CHAT),  # does not name the topic
                )
                previews = self.telegram.sent("sendChatAction") + self.telegram.sent("sendRichMessageDraft")
                self.assertEqual({preview.get("message_thread_id") for preview in previews}, {7})

    async def test_simultaneous_answers_have_drafts_of_their_own(self):
        """Also if they come from different commands."""
        await self.start()
        names = [name for name in self.services if "whole" not in name] * 2
        meeting = asyncio.Barrier(len(names))

        async def until_all_are_shown():
            async with asyncio.timeout(5):
                while len({draft["draft_id"] for draft in self.telegram.sent("sendRichMessageDraft")}) < len(names):
                    await asyncio.sleep(0.001)
                await meeting.wait()

        for name in names:
            self.services[name].replies.append(Reply(parts=["Hello"], pause=until_all_are_shown))
            self.queue("message", message(f"/{name} hi", chat=PRIVATE_CHAT))
        await self.handled()
        self.assertEqual(self.answers(), ["Hello"] * len(names))
        self.assertNotIn(0, [draft["draft_id"] for draft in self.telegram.sent("sendRichMessageDraft")])

    async def test_other_tasks_run_while_many_pieces_arrive_at_once(self):
        """For example if a proxy holds them back."""
        await self.start()
        for name, service in self.services.items():
            if service.streams:
                with self.subTest(name):
                    async with self.turns_of_another_task() as turns:
                        service.replies = [Reply(parts=["a"] * 100, pause=turns.note)]
                        self.assertEqual(await self.ask(f"/{name} hi"), ["a" * 100])
                    self.assertEqual(len(set(turns.noted)), 100)

    async def test_plain_text_replaces_what_telegram_rejects(self):
        await self.start()
        self.telegram.errors |= {
            "sendRichMessage": "Bad Request: can't parse the message", "sendRichMessageDraft": "Bad Request: Textdraft_peer_invalid",
        }
        for name, service in self.services.items():
            with self.subTest(name):
                self.assertEqual(await self.ask(f"/{name} hi", chat=PRIVATE_CHAT), ["Hello world"] * 2)
                self.assertEqual([call["text"] for call in self.telegram.sent("sendMessage")], ["Hello world"])
                await self.ask(f"/{name} more", chat=PRIVATE_CHAT, reply_to_message=self.delivered[-1])
                self.assertEqual(service.turns(), [("user", "hi"), ANSWER, ("user", "more")])

    async def test_prompt_is_what_follows_the_command(self):
        await self.start()
        for name, service in self.services.items():
            with self.subTest(name):
                for text in [f"/{name} hello", f"/{name}\nhello", f"/{name}@whale_bot hello", f"/{name}@Whale_Bot\nhello", f"/{name.upper()}  hello "]:
                    await self.ask(text)
                    self.assertEqual(service.turns(), [("user", "hello")])
                    await self.ask(caption=text, **PHOTO)
                    self.assertEqual(service.turns(), [("user", "hello", JPEG_TURN)])

    async def test_command_may_have_several_names(self):
        await self.start_bot(plugins={
            name: service.options | {"command": [name, f"{name}_Two"]} for name, service in self.services.items()
        })
        for name, service in self.services.items():
            with self.subTest(name):
                await self.ask(f"/{name} hi")
                await self.ask(f"/{name}_two more", reply_to_message=self.delivered[-1])
                self.assertEqual(service.turns(), [("user", "hi"), ANSWER, ("user", "more")])

    async def test_command_without_a_name_is_a_mistake(self):
        await self.start(command=[])
        for name, service in self.services.items():
            with self.subTest(name):
                self.assertEqual(await self.ask(f"/{name} hi"), [])
                self.assertRegex(self.log.getvalue(), rf"\[WARNING\][^\n]*plugins\.{name}\.command")


class RefusalTests(AITestCase):
    async def test_usage_hint_disappears_after_a_while(self):
        await self.start()
        original = message("Original", sender=MEMBER)
        for name, service in self.services.items():
            with self.subTest(name):
                for fields, hint in [
                    ({"text": f"/{name}"}, f"食用方式：/{name} 你好"),
                    ({"text": f"/{name}@whale_bot  "}, f"食用方式：/{name} 你好"),
                    ({"caption": f"/{name}", **PHOTO}, f"食用方式：/{name}@whale_bot 你好"),
                ]:
                    self.telegram.errors.clear()
                    self.assertEqual(await self.ask(**fields, reply_to_message=original), [hint])
                    self.assertEqual(
                        self.telegram.sent("sendMessage")[0]["reply_parameters"]["message_id"], original["message_id"],
                    )
                    [job] = self.application.job_queue.jobs()
                    self.assertTrue(5 < (job.next_t - datetime.now(UTC)).total_seconds() <= 15)
                    self.assertEqual(self.telegram.sent("deleteMessage"), [])
                    self.telegram.errors["deleteMessage"] = "Bad Request: message to delete not found"  # does no harm
                    await job.run(self.application)
                    self.assertEqual(
                        [call["message_id"] for call in self.telegram.sent("deleteMessage")], [self.delivered[-1]["message_id"]],
                    )
                    job.schedule_removal()
                self.assertEqual(service.requests, [])

    async def test_hint_that_does_not_arrive_is_not_deleted(self):
        await self.start()
        self.telegram.errors["sendMessage"] = BLOCKED
        for name, _ in self.services.items():
            with self.subTest(name):
                await self.ask(f"/{name}")
                self.expect_error("blocked")
                self.assertEqual(self.application.job_queue.jobs(), ())

    async def test_only_administrators_get_an_answer(self):
        await self.start()
        for name, service in self.services.items():
            with self.subTest(name):
                for text in [f"/{name} hi", f"/{name}"]:
                    self.assertEqual(await self.ask(text, sender=MEMBER), [])
                    self.assertEqual(await self.ask(text, sender=None), [])
                self.assertEqual(service.requests, [])

    async def test_failed_lookup_of_the_administrators_is_repeated_next_time(self):
        await self.start()
        for name, service in self.services.items():
            with self.subTest(name):
                self.telegram.errors["getChatAdministrators"] = "Bad Request: chat not found"
                if name == next(iter(self.services)):  # The others know the administrators from now on.
                    self.assertEqual(await self.ask(f"/{name} hi"), [])
                self.telegram.errors.clear()
                self.assertEqual(await self.ask(f"/{name} hi"), ["Hello world"])
                self.assertEqual(len(service.requests), 1)

    async def test_edited_command_is_refused(self):
        await self.start()
        for name, service in self.services.items():
            with self.subTest(name):
                await self.receive("edited_message", message(f"/{name} hi", edit_date=1577836800))
                self.assertEqual(self.answers(), ["暂不支持更新对话内容！请重新发送更新后的对话内容。"])
                self.assertEqual(service.requests, [])


class ConversationTests(AITestCase):
    async def test_replies_to_the_same_answer_are_branches(self):
        await self.start()
        for name, service in self.services.items():
            with self.subTest(name):
                await self.ask(f"/{name} one")
                first = self.delivered[-1]
                service.replies = [Reply(parts=["Second"])]
                await self.ask(f"/{name} two", reply_to_message=first)
                second = self.delivered[-1]
                await self.ask(f"/{name} three", reply_to_message=first)
                self.assertEqual(service.turns(), [("user", "one"), ANSWER, ("user", "three")])
                await self.ask(f"/{name} four", reply_to_message=second)
                self.assertEqual(
                    service.turns(), [("user", "one"), ANSWER, ("user", "two"), ("assistant", "Second"), ("user", "four")],
                )
                await self.ask(f"/{name} five")
                self.assertEqual(service.turns(), [("user", "five")])

    async def test_other_messages_are_quoted(self):
        await self.start()
        for name, service in self.services.items():
            with self.subTest(name):
                await self.ask(f"/{name} one")
                other_chat = PRIVATE_CHAT | {"id": 44}
                for replied, chat, quoted in [
                    (message("Original", sender=MEMBER), GROUP, [("user", "Original")]),
                    (message(caption="A caption", sender=MEMBER, **PHOTO), GROUP, [("user", "A caption", JPEG_TURN)]),
                    (message(sender=MEMBER, **PHOTO), GROUP, [("user", "", JPEG_TURN)]),
                    (message(sender=MEMBER, location={"latitude": 1, "longitude": 1}), GROUP, []),
                    # The same message id in another chat.
                    (self.delivered[-1] | {"chat": other_chat}, other_chat, [("user", "Hello world")]),
                ]:
                    await self.ask(f"/{name} explain", chat=chat, reply_to_message=replied)
                    self.assertEqual(service.turns(), [*quoted, ("user", "explain")])

    async def test_only_the_same_command_continues_a_conversation(self):
        await self.start_bot(plugins={
            entry: service.options | {"command": entry}
            for name, service in self.services.items() for entry in [name, f"{name}_other"]
        })
        for name, service in self.services.items():
            with self.subTest(name):
                await self.ask(f"/{name} one")
                await self.ask(f"/{name}_other two", reply_to_message=self.delivered[-1])
                self.assertEqual(service.turns(), [("user", "Hello world"), ("user", "two")])

    async def test_only_the_newest_answers_are_remembered(self):
        for size, is_remembered in [(2, [False, True, True]), (0, [False] * 3), (-1, [False] * 3)]:
            await self.start(memory_size=size)
            for name, service in self.services.items():
                with self.subTest(name):
                    answers = []
                    for number in range(3):
                        await self.ask(f"/{name} number {number}")
                        answers.append(self.delivered[-1])
                    for number in [2, 1, 0]:
                        service.replies = [Reply(status=400, error="full")]  # An answer would be remembered as well.
                        await self.ask(f"/{name} more", reply_to_message=answers[number])
                        self.assertEqual(service.turns(), [
                            *([("user", f"number {number}"), ANSWER] if is_remembered[number] else [("user", "Hello world")]),
                            ("user", "more"),
                        ])
            await self.stop_bot()


class RestartTests(AITestCase):
    async def test_conversation_goes_on_with_its_files(self):
        await self.start()
        answers = {}
        for name in self.services:
            await self.ask(caption=f"/{name} describe \0", **PHOTO)
            answers[name] = self.delivered[-1]
        await self.stop_bot()
        self.telegram.files["photo.jpg"] = b"new photo"  # The bot remembers its id, not its content.
        await self.start()
        for name, service in self.services.items():
            with self.subTest(name):
                await self.ask(f"/{name} more", reply_to_message=answers[name])
                self.assertEqual(service.turns(), [
                    ("user", "describe \0", f"image/jpeg {b"new photo"}"), ANSWER, ("user", "more"),
                ])

    async def test_which_changes_end_a_conversation(self):
        def query(parameters):
            return {"create_params": {"extra_query": parameters}}

        alpha = query({"tenant": "alpha", "x": "1"})
        cases = [
            *[(name, {}, {"model": "new", "api_key": "new-key", "command": ["new", "ask"]}, True) for name in self.services],
            *[(name, {}, {"command": "new"}, False) for name in self.services],
            ("chat", {"endpoint": "https://me:old@ai.example/v1"}, {"endpoint": "https://me:new@ai.example/v1/"}, True),
            *[("chat", {"endpoint": "https://ai.example/v1"}, change, False) for change in [
                {"endpoint": "https://ai.example/v2"}, {"endpoint": "https://other.example/v1"},
                {"endpoint": "https://ai.example/v1", "api_type": "responses"},
            ]],
            *[(name, alpha, query({"x": "1", "tenant": "alpha"}), True) for name in ["chat", "responses"]],
            *[(name, alpha, query({"tenant": "beta", "x": "1"}), False) for name in ["chat", "responses"]],
            ("chat", alpha, {}, False),
            ("chat", {}, query(None), True),
        ]
        for name, before, after, goes_on in cases:
            with self.subTest(name, before=before, after=after):
                service = self.services[name]
                self.websites["ai.example"] = service
                await self.start_bot(plugins={name: service.options | {"command": "ask"} | before})
                await self.ask("/ask hi")
                await self.stop_bot()
                options = service.options | {"command": "ask"} | after
                if "api_type" in after:
                    service = self.services["responses"]
                self.websites["ai.example"] = self.websites["other.example"] = service
                await self.start_bot(plugins={name: options})
                await self.ask("/new more" if options["command"] == "new" else "/ask more", reply_to_message=self.delivered[-1])
                await self.stop_bot()
                before_it = [("user", "hi"), ANSWER] if goes_on else [("user", "Hello world")]
                self.assertEqual(service.turns(), [*before_it, ("user", "more")])
                sent = dict(service.requests[-1].url.params)
                self.assertEqual(sent, after.get("create_params", {}).get("extra_query") or {})


class DatabaseTests(AITestCase):
    async def test_answers_arrive_without_a_database(self):
        await self.start()
        for name, service in self.services.items():
            with self.subTest(name):
                picture = PNG if name == "gemini" else None
                self.log.truncate(0)
                with self.without_database():
                    service.replies = [Reply(picture=picture)]
                    answers = await self.ask(f"/{name} a prompt")
                    self.assertEqual(answers[0], "Hello world")
                    self.assertEqual(len(answers), 2 if picture else 1)  # The picture follows the text.
                    self.assertRegex(self.log.getvalue(), rf"\[WARNING\][^\n]*/{name}: could not remember an answer: \w+")
                    first = next(answer for answer in reversed(self.delivered) if "text" in answer or "rich_message" in answer)
                    self.assertEqual(await self.ask(f"/{name} more", reply_to_message=first), ["Hello world"])
                    self.assertEqual(service.turns(), [("user", "Hello world"), ("user", "more")])
                    self.assertRegex(self.log.getvalue(), rf"\[WARNING\][^\n]*/{name}: could not load a conversation")
                for text in ["a prompt", "more", "Hello"]:
                    self.assertNotIn(text, self.log.getvalue())
                await self.ask(f"/{name} again")
                await self.ask(f"/{name} more", reply_to_message=self.delivered[-1])
                self.assertEqual(service.turns(), [("user", "again"), ANSWER, ("user", "more")])


class AttachmentTests(AITestCase):
    async def test_files_are_downloaded_at_the_same_time_and_again_when_the_conversation_goes_on(self):
        await self.start()
        serve = self.serve_file
        for name, service in self.services.items():
            with self.subTest(name):
                for number_of_files in [2, 3]:
                    meeting = asyncio.Barrier(number_of_files)

                    async def serve_all_at_once(request):
                        async with asyncio.timeout(5):
                            await meeting.wait()
                        return serve(request)

                    self.websites["api.telegram.org"] = serve_all_at_once
                    if number_of_files == 2:
                        await self.ask(
                            caption=f"/{name} compare", **PHOTO,
                            reply_to_message=message(caption="Original", sender=MEMBER, **PICTURE),
                        )
                        turns = [("user", "Original", PNG_TURN), ("user", "compare", JPEG_TURN)]
                        self.assertEqual(service.turns(), turns)
                    else:
                        # The bot remembers the ids of the files, not their contents.
                        self.telegram.files |= {"photo.jpg": b"new photo", "third.png": b"third"}
                        await self.ask(
                            caption=f"/{name} and this?", reply_to_message=self.delivered[-1],
                            document=PICTURE["document"] | {"file_id": "third.png"},
                        )
                        turns = [
                            ("user", "Original", PNG_TURN), ("user", "compare", f"image/jpeg {b"new photo"}"), ANSWER,
                            ("user", "and this?", f"image/png {b"third"}"),
                        ]
                        self.assertEqual(service.turns(), turns)
                self.telegram.files["photo.jpg"] = JPEG

    async def test_every_file_is_sent_or_refused(self):
        await self.start()
        file = {"file_id": "file", "file_unique_id": "9", "duration": 1, "width": 9, "height": 9, "length": 9}
        sticker = file | {"type": "regular", "is_animated": False, "is_video": False}
        for name, service in self.services.items():
            with self.subTest(name):
                for fields, mime_type in [
                    (PHOTO, "image/jpeg"), (PICTURE, "image/png"),
                    ({"document": file | {"file_name": "a.webp"}}, "image/webp"),
                    ({"document": file | {"file_name": "a.pdf"}}, "application/pdf"),
                    ({"document": file | {"mime_type": "text/x-python", "file_name": "a.pdf"}}, "text/x-python"),
                    ({"document": file}, "application/octet-stream"),
                    ({"audio": file | {"mime_type": "audio/flac"}}, "audio/flac"), ({"audio": file}, "audio/mpeg"),
                    ({"video": file | {"mime_type": "video/webm"}}, "video/webm"), ({"video": file}, "video/mp4"),
                    ({"voice": file}, "audio/ogg"), ({"video_note": file}, "video/mp4"),
                    ({"animation": file | {"mime_type": "video/mp4"}, "document": file | {"mime_type": "video/mp4"}}, "video/mp4"),
                    ({"sticker": sticker}, "image/webp"),
                ]:
                    with self.subTest(fields=fields):
                        self.telegram.files["file"] = b"content"
                        service.requests.clear()
                        content = {"image/jpeg": JPEG, "image/png": PNG}.get(mime_type, b"content")
                        answers = await self.ask(f"/{name} describe", reply_to_message=message(sender=MEMBER, **fields))
                        if name == "gemini" or mime_type.startswith("image/"):
                            self.assertEqual(answers, ["Hello world"])
                            self.assertEqual(service.turns(), [("user", "", f"{mime_type} {content}"), ("user", "describe")])
                        else:
                            self.assertEqual(answers, ["尚不支持图片以外的文件哦😭"])
                            self.assertEqual(service.requests, [])
                            self.assertEqual(self.telegram.sent("getFile"), [])

    async def test_stickers_that_move_are_sent_as_pictures(self):
        """No service can read the animated ones, and only Gemini takes videos."""
        await self.start()
        self.telegram.files |= {"sticker": b"moving", "thumbnail": b"RIFF1234WEBP", "thumbnail.jpg": JPEG}
        sticker = {
            "file_id": "sticker", "file_unique_id": "8", "width": 9, "height": 9, "type": "regular",
            "is_animated": False, "is_video": False,
        }
        for name, service in self.services.items():
            for kind in ["is_animated", "is_video"]:
                for path, picture in [("thumbnail", f"image/webp {b"RIFF1234WEBP"}"), ("thumbnail.jpg", JPEG_TURN), (None, None)]:
                    with self.subTest(name, kind=kind, thumbnail=path):
                        thumbnail = {"thumbnail": {"file_id": path, "file_unique_id": "9", "width": 9, "height": 9}} if path else {}
                        sent = f"video/webm {b"moving"}" if (name, kind) == ("gemini", "is_video") else picture
                        answers = await self.ask(
                            f"/{name} what is this", reply_to_message=message(sticker=sticker | {kind: True} | thumbnail),
                        )
                        self.assertEqual(answers, ["Hello world"])
                        self.assertEqual(
                            service.turns(), [*([("user", "", sent)] if sent else []), ("user", "what is this")],
                        )

    async def test_type_of_a_photo_comes_from_its_path_or_its_content(self):
        await self.start()
        for name, service in self.services.items():
            with self.subTest(name):
                for path, content, mime_type in [
                    ("photo.png", JPEG, "image/png"), ("photo", PNG, "image/png"), ("photo", JPEG, "image/jpeg"),
                    ("photo", b"RIFF1234WEBP", "image/webp"), ("photo", b"GIF89a", "image/gif"), ("photo", b"?", "image/jpeg"),
                ]:
                    self.telegram.files = {path: content}
                    await self.ask(
                        caption=f"/{name} describe", photo=[{"file_id": path, "file_unique_id": "1", "width": 9, "height": 9}],
                    )
                    self.assertEqual(service.turns(), [("user", "describe", f"{mime_type} {content}")])

    async def test_large_file_is_refused(self):
        await self.start(max_attachment_size="1KiB")
        self.telegram.files["photo.jpg"] = bytes(1024)
        for name, service in self.services.items():
            with self.subTest(name):
                self.assertEqual(await self.ask(caption=f"/{name} describe", **PHOTO), ["Hello world"])
                answer = self.delivered[-1]
                service.requests.clear()
                large = {"document": PICTURE["document"] | {"file_size": 1025}}
                sticker = {
                    "file_id": "a", "file_unique_id": "4", "file_size": 1025, "width": 9, "height": 9, "type": "regular",
                    "is_animated": False, "is_video": False,
                }
                for fields in [
                    {"caption": f"/{name} describe", **large},
                    {"caption": f"/{name} describe", "photo": [PHOTO["photo"][0], PHOTO["photo"][1] | {"file_size": 1025}]},
                    {"text": f"/{name} describe", "reply_to_message": message(**large)},
                    {"text": f"/{name} describe", "reply_to_message": message(sticker=sticker)},
                    {"caption": f"/{name} describe", **PHOTO, "reply_to_message": message(**large)},
                ]:
                    self.assertEqual(await self.ask(**fields), ["附件超出 1 KiB 大小限制！"])
                    self.assertEqual(self.telegram.sent("getFile"), [])
                # Telegram does not always tell the size, and a file of an earlier turn counts as well.
                self.telegram.files["photo.jpg"] += b"1"
                for fields in [
                    {"caption": f"/{name} describe", **PHOTO},
                    {"text": f"/{name} more", "reply_to_message": answer},
                ]:
                    self.assertEqual(await self.ask(**fields), ["附件超出 1 KiB 大小限制！"])
                self.telegram.files["photo.jpg"] = bytes(1024)
                self.assertEqual(service.requests, [])

    async def test_failed_download_is_reported_without_the_token(self):
        await self.start()
        for name, service in self.services.items():
            with self.subTest(name):
                await self.ask(caption=f"/{name} describe", **PHOTO)
                answer = self.delivered[-1]
                service.requests.clear()
                del self.telegram.files["photo.jpg"]
                for fields in [
                    {"caption": f"/{name} describe", **PHOTO},
                    {"text": f"/{name} describe", "reply_to_message": message(**PHOTO)},
                    {"caption": f"/{name} describe", **PICTURE, "reply_to_message": message(**PHOTO)},
                    {"text": f"/{name} more", "reply_to_message": answer},
                ]:
                    self.log.truncate(0)
                    [report] = await self.ask(**fields)
                    self.assertTrue(report.startswith("failed to download attachment: "), report)
                    for text in [report, self.log.getvalue()]:
                        self.assertIn("404", text)
                        self.assertIn("/photo.jpg", text)
                        self.assertNotIn("fake-secret", text)
                self.telegram.files["photo.jpg"] = JPEG
                self.telegram.errors["getFile"] = "Bad Request: file is too big"
                [report] = await self.ask(caption=f"/{name} describe", **PHOTO)
                self.assertIn("file is too big", report.lower())
                self.telegram.errors.clear()
                self.assertEqual(service.requests, [])


class FailureTests(AITestCase):
    async def assert_not_remembered(self, name, service):
        """Reply to the last message of the bot, which has to be quoted."""
        text = self.answers()[-1]
        await self.ask(f"/{name} more", reply_to_message=self.delivered[-1])
        self.assertEqual(service.turns(), [("user", text), ("user", "more")])

    async def test_error_follows_the_text_so_far(self):
        await self.start()
        for name, service in self.services.items():
            with self.subTest(name):
                failures = [(Reply(status=400, error=f"broken, says {KEY}"), "❌ 生成内容时出错:\n")]
                if service.streams:
                    failures += [
                        (Reply(parts=(), error=f"broken, says {KEY}"), "❌ 生成内容时出错:\n"),
                        (Reply(error=f"broken, says {KEY}"), "Hello world\n\n❌ 生成内容时出错:\n"),
                    ]
                for reply, start in failures:
                    with self.subTest(reply=reply):
                        self.log.truncate(0)
                        service.replies = [reply]
                        [answer] = await self.ask(f"/{name} a prompt")
                        self.assertTrue(answer.startswith(start), answer)
                        self.assertIn("broken, says ******", answer)
                        self.assertRegex(self.log.getvalue(), rf"\[WARNING\][^\n]*/{name}: no complete answer")
                        # A service may repeat the prompt, so the log has only the type of the error.
                        for secret in [KEY, "broken", "a prompt", "Hello"]:
                            self.assertNotIn(secret, answer.removeprefix(start).replace("broken", "") + self.log.getvalue())
                        self.assertEqual(service.open_streams, 0)
                        await self.assert_not_remembered(name, service)

    async def test_connection_that_breaks_off(self):
        await self.start()

        async def break_off():
            raise error

        for error, reason in [
            (httpx2.ReadError(""), "Connection error."), (TimeoutError(), "TimeoutError"),  # The second has no text.
        ]:
            for name, service in self.services.items():
                with self.subTest(name, reason=reason):
                    if service.streams:
                        service.replies = [Reply(parts=["Hello", " world"], pause=break_off)]
                        [answer] = await self.ask(f"/{name} hi")
                        self.assertEqual(answer, f"Hello\n\n❌ 生成内容时出错:\n{reason}")
                        await self.assert_not_remembered(name, service)

    async def test_empty_answer_is_reported(self):
        await self.start()
        for name, service in self.services.items():
            with self.subTest(name):
                for parts in [(), (" ", "\n")]:
                    service.replies = [Reply(parts=parts)]
                    self.assertEqual(await self.ask(f"/{name} hi"), ["API未返回错误信息，但回复为空。"])
                    await self.assert_not_remembered(name, service)

    async def test_failed_delivery_is_reported_and_not_remembered(self):
        await self.start()
        for name, service in self.services.items():
            with self.subTest(name):
                problems = iter(["Bad Request: token fake-secret is odd"])
                self.telegram.errors |= {
                    "sendRichMessage": "Bad Request: rejected", "sendMessage": lambda parameters: next(problems, None),
                }
                self.assertEqual(await self.ask(f"/{name} hi"), ["Hello world"] * 2 + ["Token *********** is odd"])
                self.expect_error(r"token \*{11} is odd".replace("token", "[Tt]oken"))
                self.telegram.errors.clear()
                await self.assert_not_remembered(name, service)

    async def test_report_of_a_failed_delivery_does_not_ignore_flood_control(self):
        await self.start()
        for number, (name, _) in enumerate(self.services.items()):
            with self.subTest(name):
                problems = iter(["Bad Request: rejected", FLOOD])
                self.telegram.errors |= {
                    "sendRichMessage": "Bad Request: rejected", "sendMessage": lambda parameters: next(problems),
                }
                answers = await self.ask(f"/{name} hi", chat=PRIVATE_CHAT | {"id": 100 + number})
                self.assertEqual(answers, ["Hello world", "Hello world", "Rejected"])
                self.expect_error("gave up replying")


class LongAnswerTests(AITestCase):
    def setUp(self):
        super().setUp()
        self.pastes = []
        self.websites["shz.al"] = self.websites["paste.example"] = self.serve_paste

    def serve_paste(self, request):
        self.pastes.append(request)
        url = f"https://{request.url.host}{request.url.path}paste-name"
        return httpx.Response(200, json={"url": url, "manageUrl": f"{url}:edit-password"})

    async def test_link_opens_the_answer_but_cannot_edit_it(self):
        await self.start(memory_size=1)
        for name, service in self.services.items():
            with self.subTest(name):
                for prompt, title in [("a" * 40, "a" * 40), ("a" * 41, "a" * 36 + "...")]:
                    service.replies = [Reply(parts=["长" * 32768, "!"])]
                    self.pastes.clear()
                    self.log.truncate(0)
                    self.assertEqual(await self.ask(f"/{name} {prompt}"), ["https://shz.al/a/paste-name"])
                    [request] = self.pastes
                    self.assertEqual((request.method, str(request.url)), ("POST", "https://shz.al/"))
                    content = request.content.decode()
                    self.assertIn(f"\r\n\r\n# {title}\n{"长" * 32768}!\r\n--", content)
                    for field, value in [("e", "3d"), ("p", "true")]:
                        self.assertRegex(content, rf'name="{field}"[^\n]*\r\n([^\n]+\r\n)*\r\n{value}\r\n--')
                    # Whoever can read the log must not be able to open the answer.
                    self.assertRegex(self.log.getvalue(), r"\[INFO\][^\n]*uploaded")
                    self.assertNotIn("paste-name", self.log.getvalue())
                    await self.ask(f"/{name} more", reply_to_message=self.delivered[-1])
                    self.assertEqual(
                        service.turns(), [("user", prompt), ("assistant", "长" * 32768 + "!"), ("user", "more")],
                    )

    async def test_longest_answer_without_a_link(self):
        await self.start()
        for name, service in self.services.items():
            with self.subTest(name):
                service.replies = [Reply(parts=["a" * 32768])]
                self.assertEqual(await self.ask(f"/{name} hi"), ["a" * 32768])

    async def test_formatted_text_that_is_too_long_as_plain_text(self):
        """It becomes a file. A link would show it to everybody, although Telegram may only have been slow."""
        await self.start()
        for error in ["Bad Request: can't parse the message", "Internal Server Error"]:
            self.telegram.errors["sendRichMessage"] = error
            for name, service in self.services.items():
                with self.subTest(name, error=error):
                    service.replies = [Reply(parts=["a" * length]) for length in [4096, 4097, 32768]]
                    self.assertEqual(await self.ask(f"/{name} hi"), ["a" * 4096] * 2)
                    for length in [4097, 32768]:
                        [text, (file_name, content, _)] = await self.ask(f"/{name} hi")
                        self.assertEqual((text, file_name, content), ("a" * length, "answer.md", b"a" * length))
                    await self.ask(f"/{name} more", reply_to_message=self.delivered[-1])
                    self.assertEqual(service.turns(), [("user", "hi"), ("assistant", "a" * 32768), ("user", "more")])
        self.assertEqual(self.pastes, [])

    async def test_no_file_for_a_chat_that_blocked_the_bot(self):
        await self.start()
        self.telegram.errors["sendRichMessage"] = BLOCKED
        for name, service in self.services.items():
            with self.subTest(name):
                service.replies = [Reply(parts=["a" * 4097])]
                self.assertEqual(await self.ask(f"/{name} hi"), ["a" * 4097])
                self.expect_error("gave up replying")

    async def test_configuration_names_the_service(self):
        await self.start_bot(
            paste_url="https://me:paste-password@paste.example/sub/",
            plugins={name: service.options for name, service in self.services.items()},
        )
        for name, service in self.services.items():
            with self.subTest(name):
                service.replies = [Reply(parts=["a" * 32769])] * 2
                [link] = await self.ask(f"/{name} hi")
                self.assertEqual(link, "https://paste.example/sub/a/paste-name")
                self.websites["paste.example"] = lambda request: httpx.Response(500)
                [(file_name, content, _)] = await self.ask(f"/{name} hi")
                self.assertEqual((file_name, content), ("answer.md", b"a" * 32769))
                self.assertNotIn("paste-password", self.log.getvalue())
                self.websites["paste.example"] = self.serve_paste

    async def test_file_replaces_the_link(self):
        def serve(request):
            self.pastes.append(request)
            if isinstance(response, Exception):
                raise response
            return response

        self.websites["shz.al"] = serve
        for paste_url, response, problem in [
            ("", None, None), (None, None, None), ("https://shz.al/", httpx.Response(500), "HTTPStatusError 500"),
            ("https://shz.al/", httpx.Response(302, headers={"Location": "/a/paste-name"}), "HTTPStatusError 302"),
            ("https://shz.al/?access=paste-access", httpx.Response(401), "HTTPStatusError 401"),
            ("https://shz.al/", httpx.Response(200, json={}), "KeyError"),
            ("https://shz.al/", httpx.ReadTimeout(""), "ReadTimeout"),
        ]:
            await self.start_bot(
                paste_url=paste_url, plugins={name: service.options for name, service in self.services.items()},
            )
            for name, service in self.services.items():
                with self.subTest(name):
                    self.pastes.clear()
                    self.log.truncate(0)
                    service.replies = [Reply(parts=["长" * 32769])]
                    [(file_name, content, _)] = await self.ask(f"/{name} hi")
                    self.assertEqual((file_name, content.decode()), ("answer.md", "长" * 32769))
                    self.assertEqual(len(self.pastes), 1 if paste_url else 0)
                    if problem:
                        self.assertRegex(self.log.getvalue(), rf"\[WARNING\][^\n]*could not upload[^\n]*: {problem}\n")
                    for secret in ["paste-name", "paste-access"]:  # what opens the answer or the service
                        self.assertNotIn(secret, self.log.getvalue())
                    await self.ask(f"/{name} more", reply_to_message=self.delivered[-1])
                    self.assertEqual(service.turns()[0], ("user", "hi"))
            await self.stop_bot()


class DeliveryTests(AITestCase):
    async def test_flood_control_delays_the_answer(self):
        await self.start()
        for name, service in self.services.items():
            with self.subTest(name):
                floods = iter(["Too Many Requests: retry after 0.01"])
                self.telegram.errors["sendRichMessage"] = lambda parameters: next(floods, None)
                self.assertEqual(await self.ask(f"/{name} hi"), ["Hello world"] * 2)
                await self.ask(f"/{name} more", reply_to_message=self.delivered[-1])
                self.assertEqual(service.turns(), [("user", "hi"), ANSWER, ("user", "more")])

    async def test_nothing_is_generated_for_a_chat_that_is_paused_too_long(self):
        await self.start()
        for number, (name, service) in enumerate(self.services.items()):
            with self.subTest(name):
                chat = PRIVATE_CHAT | {"id": 100 + number}
                self.telegram.errors["sendRichMessage"] = FLOOD
                self.assertEqual(await self.ask(f"/{name} hi", chat=chat), ["Hello world"])  # and nothing else
                self.expect_error("gave up replying")
                self.telegram.errors.clear()
                service.requests.clear()
                await self.ask(caption=f"/{name} hi", chat=chat, **PHOTO)
                self.assertEqual([name for name, _ in self.telegram.calls], [])
                self.assertEqual(service.requests, [])
                self.expect_error("skipped answering")

    async def test_nothing_is_generated_if_the_bot_is_blocked(self):
        await self.start()
        for error in [BLOCKED, FLOOD]:
            self.telegram.errors["sendChatAction"] = error
            for number, (name, service) in enumerate(self.services.items()):
                with self.subTest(name):
                    chat = PRIVATE_CHAT | {"id": 100 + number + 10 * (error == FLOOD)}
                    self.assertEqual(await self.ask(f"/{name} hi", chat=chat), [])
                    self.assertEqual(service.requests, [])
                    self.expect_error("cannot be delivered")

    async def test_generation_stops_when_the_bot_is_blocked(self):
        await self.start()
        self.telegram.errors["sendRichMessageDraft"] = BLOCKED
        for name, service in self.services.items():
            with self.subTest(name):
                if service.streams:
                    service.replies = [Reply(pause=lambda: asyncio.sleep(3600))]
                    async with asyncio.timeout(5):
                        self.assertEqual(await self.ask(f"/{name} hi", chat=PRIVATE_CHAT), [])
                    self.assertEqual((len(service.requests), service.open_streams), (1, 0))
                    self.assertNotIn("no complete answer", self.log.getvalue())  # Nobody would get a report.
                    self.expect_error("cannot be delivered")

    async def test_block_that_shows_at_the_very_end(self):
        """The last draft is still on its way when the answer is complete."""
        await self.start()
        for name, service in self.services.items():
            with self.subTest(name):
                if not service.streams:
                    continue
                on_its_way, complete = asyncio.Event(), asyncio.Event()

                async def block_late(parameters):
                    on_its_way.set()
                    await complete.wait()
                    await asyncio.sleep(0.05)
                    return BLOCKED

                async def until_the_draft_is_sent():
                    async with asyncio.timeout(5):
                        await on_its_way.wait()
                    complete.set()

                self.telegram.errors["sendRichMessageDraft"] = block_late
                service.replies = [Reply(parts=["Hello"], pause=until_the_draft_is_sent)]
                self.assertEqual(await self.ask(f"/{name} hi", chat=PRIVATE_CHAT), [])
                self.expect_error("cannot be delivered")

    async def test_no_error_report_to_a_chat_that_blocked_the_bot(self):
        await self.start()
        self.telegram.errors["sendRichMessage"] = BLOCKED
        for name, _ in self.services.items():
            with self.subTest(name):
                self.assertEqual(await self.ask(f"/{name} hi"), ["Hello world"])
                self.expect_error("gave up replying")


class LogTests(AITestCase):
    async def test_log_has_neither_prompts_nor_answers(self):
        await self.start_bot(log_level="debug", plugins={name: service.options for name, service in self.services.items()})
        for name, _ in self.services.items():
            with self.subTest(name):
                await self.ask(f"/{name} the prompt", reply_to_message=message("the quotation"), chat=PRIVATE_CHAT)
                await self.ask(f"/{name} the prompt", reply_to_message=self.delivered[-1], chat=PRIVATE_CHAT)
                for text in ["the prompt", "the quotation", "Hello world", KEY]:
                    self.assertNotIn(text, self.log.getvalue())


class ProgramTests(AITestCase):
    def test_everything_is_loaded_before_the_first_prompt(self):
        """In a process of its own, because the other tests load it as well."""
        result = subprocess.run(
            [sys.executable, "-m", "unittest", "first_prompt"], cwd=Path(__file__).parent, capture_output=True, text=True,
            env={**os.environ, "PYTHONPATH": str(Path(__file__).parents[1])},
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    async def test_nothing_stays_open(self):
        clients = []
        for kind in [httpx2.Client, httpx2.AsyncClient]:
            def remember(client, *args, initialize=kind.__init__, **options):
                initialize(client, *args, **options)
                clients.append(client)

            self.enterContext(patch.object(kind, "__init__", remember))
        await self.start()
        self.assertGreaterEqual(len(clients), len(self.services))
        for client in clients:
            self.assertTrue(client.is_closed or isinstance(client, httpx2.AsyncClient))
        for name, _ in self.services.items():
            with self.subTest(name):
                self.assertEqual(await self.ask(f"/{name} hi"), ["Hello world"])
        await self.stop_bot()  # This also fails if a task is left.
        self.assertEqual([client for client in clients if not client.is_closed], [])

        clients.clear()
        for module in {"openai" if "chat" in name else "gemini" for name in self.services}:
            self.enterContext(patch(f"whaleyeah.features.ai.{module}.chat_feature", side_effect=RuntimeError("broken")))
        await self.start()
        for name, _ in self.services.items():
            with self.subTest(name):
                self.assertRegex(self.log.getvalue(), rf"\[WARNING\][^\n]*plugins.{name}: disabled because of RuntimeError")
        self.assertGreaterEqual(len(clients), len(self.services))
        self.assertEqual([client for client in clients if not client.is_closed], [])


if __name__ == "__main__":
    unittest.main()
