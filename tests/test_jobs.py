"""Check when jobs run, and what they announce."""

import contextlib
from datetime import UTC, datetime, timedelta
import unittest

import httpx
from telegram.error import BadRequest

from fake_bot import BotTestCase
from fake_telegram import GROUP, PRIVATE_CHAT, shown


CHATS = [GROUP["id"], PRIVATE_CHAT["id"]]


class ScheduleTests(BotTestCase):
    async def test_configuration_sets_the_schedule(self):
        await self.start_bot(jobs={
            "pizzint": {
                "type": "repeating", "interval": 3600, "first": 60, "name": "pizza", "settings": {"chat_id": CHATS},
            },
            "bilivestalker": {
                "type": "once", "when": 1800, "name": "live", "settings": {"rooms": [12345], "chat_id": CHATS},
            },
        })
        now = datetime.now(UTC)
        jobs = {job.name: job for job in self.application.job_queue.jobs()}
        for name, seconds in {"pizza": 60, "live": 1800}.items():
            self.assertAlmostEqual(jobs[name].next_t, now + timedelta(seconds=seconds), delta=timedelta(seconds=10))
        self.assertEqual(jobs["pizza"].trigger.interval, timedelta(hours=1))

    async def test_job_that_cannot_be_loaded_is_left_out(self):
        hourly = {"type": "repeating", "interval": 3600}
        await self.start_bot(jobs={
            "missing_job": {**hourly, "settings": {}},
            "bilivestalker": {**hourly, "settings": {"chat_id": CHATS}},
            "pizzint": {**hourly, "settings": {"chat_id": CHATS}},
        })
        self.assertEqual(len(self.application.job_queue.jobs()), 1)
        for problem in ["No module named", "rooms"]:
            self.assertRegex(self.log.getvalue(), rf"\[WARNING\].*{problem}")
        self.assertEqual(len(await self.send("/help")), 1)


class AnnouncementTestCase(BotTestCase):
    async def start_job(self, name, **settings):
        await self.start_bot(jobs={name: {"type": "repeating", "interval": 3600, "settings": settings}})
        [self.job] = self.application.job_queue.jobs()

    async def run_job(self):
        """Let the job do its work now, and return the chat id and the text of every message that it sends."""
        self.telegram.calls.clear()
        await self.job.run(self.application)
        if self.errors:
            raise self.errors.pop()
        return self.announcements()

    def announcements(self):
        return sorted((sent["chat_id"], shown(sent)) for sent in self.telegram.sent("sendMessage"))


class BilibiliTests(AnnouncementTestCase):
    def setUp(self):
        super().setUp()
        self.rooms = {}
        self.websites["api.live.bilibili.com"] = self.answer
        for room_id in [12345, 678910]:
            self.set_room(room_id, 0)

    def set_room(self, room_id, live_status, title="", live_time="0000-00-00 00:00:00"):
        room = {"room_id": room_id, "live_status": live_status, "title": title, "live_time": live_time}
        self.rooms[room_id] = {"code": 0, "message": "ok", "data": room}

    def answer(self, request):
        self.assertEqual(request.url.path, "/room/v1/Room/get_info")
        self.assertIn("Mozilla/5.0", request.headers["User-Agent"])  # The bot poses as a browser.
        return httpx.Response(200, json=self.rooms[int(request.url.params["room_id"])])

    async def test_start_of_a_stream_is_announced_once_in_every_chat(self):
        await self.start_job("bilivestalker", rooms=[12345, 678910], chat_id=CHATS)
        self.assertEqual(await self.run_job(), [])

        self.set_room(12345, 1, "唱歌 <3 *_*", "2026-12-23 20:00:00")
        line = "有人开始直播啦！\n唱歌 <3 *_*：https://live.bilibili.com/12345"
        self.assertEqual(await self.run_job(), sorted((chat, line) for chat in CHATS))

        self.set_room(678910, 1, "画画", "2026-12-23 20:30:00")
        line = "有人开始直播啦！\n画画：https://live.bilibili.com/678910"
        self.assertEqual(await self.run_job(), sorted((chat, line) for chat in CHATS))
        self.assertEqual(await self.run_job(), [])

    async def test_next_stream_is_announced_too(self):
        await self.start_job("bilivestalker", rooms=[12345], chat_id=CHATS)
        for day, status in enumerate([2, 0], start=1):  # 2 means that the room repeats recordings.
            with self.subTest(status=status):
                self.set_room(12345, status)
                self.assertEqual(await self.run_job(), [])
                self.set_room(12345, 1, "唱歌", f"2026-12-0{day} 20:00:00")
                self.assertEqual(len(await self.run_job()), len(CHATS))

    async def test_chat_may_be_a_single_one(self):
        await self.start_job("bilivestalker", rooms=[12345], chat_id=GROUP["id"])
        self.set_room(12345, 1, "唱歌", "2026-12-23 20:00:00")
        [(chat, _)] = await self.run_job()
        self.assertEqual(chat, GROUP["id"])

    async def test_refused_check_is_logged_and_changes_nothing(self):
        await self.start_job("bilivestalker", rooms=[12345, 678910], chat_id=GROUP["id"])
        self.set_room(12345, 1, "唱歌", "2026-12-23 20:00:00")
        self.assertEqual(len(await self.run_job()), 1)

        streaming = self.rooms[12345]
        self.rooms[12345] = {"code": -412, "message": "request was banned"}
        self.set_room(678910, 1, "画画", "2026-12-23 20:30:00")
        [(_, line)] = await self.run_job()
        self.assertIn("画画", line)
        self.assertRegex(self.log.getvalue(), r"\[WARNING\].*12345.*request was banned")

        self.rooms[12345] = streaming
        self.assertEqual(await self.run_job(), [])

    async def test_unreachable_chat_does_not_hold_up_the_others(self):
        await self.start_job("bilivestalker", rooms=[12345], chat_id=CHATS)
        self.set_room(12345, 1, "唱歌", "2026-12-23 20:00:00")
        self.telegram.errors["sendMessage", CHATS[0]] = "Bad Request: chat not found"
        with contextlib.suppress(BadRequest):
            await self.run_job()
        self.assertIn(CHATS[1], [chat for chat, _ in self.announcements()])


class PizzaIndexTests(AnnouncementTestCase):
    def setUp(self):
        super().setUp()
        self.websites["www.pizzint.watch"] = self.answer

    def answer(self, request):
        self.assertEqual(request.url.path, "/api/dashboard-data")
        self.assertIn("Mozilla/5.0", request.headers["User-Agent"])
        return httpx.Response(200, json=self.dashboard)

    async def run_job_at(self, level):
        self.dashboard = {"success": True, "defcon_level": level}
        return await self.run_job()

    async def test_change_is_announced_in_every_chat(self):
        await self.start_job("pizzint", chat_id=CHATS)
        self.assertEqual(await self.run_job_at(4), [])  # not a change yet
        for level, text in [
            (3, "当前披萨指数：DEFCON 3\n披萨指数上升至警戒等级，可能出现紧张局势。"),  # A lower level is a higher risk.
            (1, "当前披萨指数：DEFCON 1\n披萨指数上升至最高等级，大的要来了。"),
            (2, "当前披萨指数：DEFCON 2\n披萨指数下降至临战等级，五角大楼通宵达旦。"),
            (4, "当前披萨指数：DEFCON 4\n披萨指数下降至日常等级，一切正常。"),
            (5, "当前披萨指数：DEFCON 5\n披萨指数下降至最低等级，今日无事。"),
        ]:
            with self.subTest(level=level):
                self.assertEqual(await self.run_job_at(level), sorted((chat, text) for chat in CHATS))
                self.assertEqual(await self.run_job_at(level), [])

    async def test_descriptions_can_be_replaced(self):
        await self.start_job("pizzint", chat_id=[GROUP["id"]], description=["非常高！", "很高。"])
        await self.run_job_at(3)
        for level, text in [
            (2, "当前披萨指数：DEFCON 2\n披萨指数上升至很高。"),
            (1, "当前披萨指数：DEFCON 1\n披萨指数上升至非常高！"),
            (3, "当前披萨指数：DEFCON 3"),  # has no description
        ]:
            with self.subTest(level=level):
                self.assertEqual(await self.run_job_at(level), [(GROUP["id"], text)])

    async def test_failed_check_is_logged_and_changes_nothing(self):
        await self.start_job("pizzint", chat_id=[GROUP["id"]])
        await self.run_job_at(4)
        for dashboard, next_level, announcements in [
            ({"success": False, "note": "no pizza"}, 4, 0),
            ({"success": True, "note": "no level"}, 3, 1),
        ]:
            with self.subTest(dashboard):
                self.dashboard = dashboard
                self.assertEqual(await self.run_job(), [])
                self.assertRegex(self.log.getvalue(), rf"\[WARNING\].*{dashboard["note"]}")
                self.assertEqual(len(await self.run_job_at(next_level)), announcements)

    async def test_unreachable_chat_does_not_hold_up_the_others(self):
        await self.start_job("pizzint", chat_id=CHATS)
        await self.run_job_at(4)
        self.telegram.errors["sendMessage", CHATS[0]] = "Bad Request: chat not found"
        self.assertIn(CHATS[1], [chat for chat, _ in await self.run_job_at(3)])
        self.assertRegex(self.log.getvalue(), r"\[WARNING\].*Chat not found")


if __name__ == "__main__":
    unittest.main()
