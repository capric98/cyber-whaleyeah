"""Check when jobs run, and what they announce."""

import asyncio
from datetime import UTC, datetime, timedelta
import re
import unittest

import httpx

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
        for problem in ["missing_job", "rooms"]:
            self.assertRegex(self.log.getvalue(), rf"\[WARNING\].*{problem}")
        self.assertEqual(len(await self.send("/help")), 1)


class AnnouncementTestCase(BotTestCase):
    seen_warnings = 0

    async def start_job(self, name, **settings):
        await self.start_bot(jobs={name: {"type": "repeating", "interval": 3600, "settings": settings}})
        [self.job] = self.application.job_queue.jobs()
        self.warnings()  # Those of the start do not matter.

    async def restart_job(self, name, **settings):
        await self.stop_bot()
        await self.start_job(name, **settings)

    def warnings(self):
        """Return the warnings since the last call."""
        warnings = re.findall(r"\[WARNING\] .* - whaleyeah\.\S+ - (.*)", self.log.getvalue())
        new = warnings[self.seen_warnings:]
        self.seen_warnings = len(warnings)
        return new

    async def run_job(self):
        """Let the job do its work now, and return the chat id and the text of every message that it sends."""
        self.telegram.calls.clear()
        await self.job.run(self.application)
        if self.errors:
            raise self.errors.pop()
        return self.announcements()

    def announcements(self):
        return sorted((sent["chat_id"], shown(sent)) for sent in self.telegram.sent("sendMessage"))

    async def run_job_with_one_chat_failing_and_one_slow(self):
        """Check that the job waits for the slow chat, and return the chats that it tried."""
        self.telegram.errors["sendMessage", CHATS[1]] = "Bad Request: chat not found"
        answered = self.telegram.delays["sendMessage", CHATS[0]] = asyncio.Event()
        running = asyncio.create_task(self.run_job())
        async with asyncio.timeout(5):
            while "Chat not found" not in self.log.getvalue() or len(self.telegram.sent("sendMessage")) < len(CHATS):
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.05)
            self.assertFalse(running.done())
            answered.set()
            return [chat for chat, _ in await running]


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
        self.assertEqual(set(request.extensions["timeout"].values()), {5})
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

    async def test_next_stream_may_begin_between_two_checks(self):
        await self.start_job("bilivestalker", rooms=[12345], chat_id=GROUP["id"])
        for live_time, announcements in [
            ("2026-12-23 20:00:00", 1), ("2026-12-23 20:00:00", 0), ("2026-12-23 21:00:00", 1),
        ]:
            self.set_room(12345, 1, "唱歌", live_time)
            self.assertEqual(len(await self.run_job()), announcements)

    async def test_time_of_a_stream_may_be_missing(self):
        await self.start_job("bilivestalker", rooms=[12345], chat_id=GROUP["id"])
        for live_status, live_time, announcements in [
            (1, None, 1), (1, None, 0), (1, "2026-12-23 20:00:00", 0),
            (0, None, 0),
            (1, "2026-12-23 21:00:00", 1), (1, None, 0), (1, "2026-12-23 21:00:00", 0),
        ]:
            self.set_stream(live_status, live_time)
            self.assertEqual(len(await self.run_job()), announcements)

    def set_stream(self, live_status, live_time):
        self.set_room(12345, live_status, "唱歌", live_time)
        if live_time is None:
            del self.rooms[12345]["data"]["live_time"]

    async def test_time_that_the_website_tells_later_is_remembered(self):
        await self.start_job("bilivestalker", rooms=[12345], chat_id=GROUP["id"])
        for is_restarted in [False, True]:
            for live_status, live_time, announcements in [
                (1, None, 1), (1, "2026-12-23 20:00:00", 0),
                (1, "2026-12-23 21:00:00", 1),  # So this is another stream.
                (1, None, 0), (1, "2026-12-23 21:00:00", 0), (1, None, 0), (1, "2026-12-23 22:00:00", 1),
                (0, None, 0),
            ]:
                with self.subTest(is_restarted=is_restarted, live_time=live_time):
                    if is_restarted:
                        await self.restart_job("bilivestalker", rooms=[12345], chat_id=GROUP["id"])
                    self.set_stream(live_status, live_time)
                    self.assertEqual(len(await self.run_job()), announcements)

    async def test_zeros_are_not_the_time_of_a_stream(self):
        await self.start_job("bilivestalker", rooms=[12345], chat_id=GROUP["id"])
        zeros = "0000-00-00 00:00:00"
        for live_time, announcements in [
            (zeros, 1), (zeros, 0), ("2026-12-23 20:00:00", 0), (zeros, 0), ("2026-12-23 20:00:00", 0),
            ("2026-12-23 21:00:00", 1),
        ]:
            self.set_stream(1, live_time)
            self.assertEqual(len(await self.run_job()), announcements)

    async def test_restart_repeats_no_announcement(self):
        settings = {"rooms": [12345, 678910], "chat_id": CHATS}
        await self.start_job("bilivestalker", **settings)
        self.set_room(12345, 1, "唱歌", "2026-12-23 20:00:00")
        self.assertEqual(len(await self.run_job()), 2)
        await self.restart_job("bilivestalker", **settings)
        self.assertEqual(await self.run_job(), [])

        # While the bot is away, one stream ends and the next one begins, and another room starts, too.
        self.set_room(12345, 1, "跳舞", "2026-12-23 21:00:00")
        self.set_room(678910, 1, "画画", "2026-12-23 21:30:00")
        await self.restart_job("bilivestalker", **settings)
        lines = [line for _, line in await self.run_job()]
        self.assertEqual([sum(title in line for line in lines) for title in ["唱歌", "跳舞", "画画"]], [0, 2, 2])
        await self.restart_job("bilivestalker", **settings)
        self.assertEqual(await self.run_job(), [])

        self.set_room(12345, 0)
        self.set_room(678910, 0)
        self.assertEqual(await self.run_job(), [])
        self.assertEqual(await self.state("bilivestalker"), {})

    async def test_unreachable_chat_is_told_after_a_restart(self):
        await self.start_job("bilivestalker", rooms=[12345], chat_id=CHATS)
        self.set_room(12345, 1, "唱歌", "2026-12-23 20:00:00")
        self.telegram.errors["sendMessage", CHATS[1]] = "Bad Request: chat not found"
        await self.run_job()
        self.telegram.errors.clear()
        await self.restart_job("bilivestalker", rooms=[12345], chat_id=CHATS)
        self.assertEqual([chat for chat, _ in await self.run_job()], CHATS[1:])

    async def test_nothing_is_announced_while_the_database_is_away(self):
        await self.start_job("bilivestalker", rooms=[12345, 678910], chat_id=CHATS)
        self.set_room(12345, 1, "唱歌", "2026-12-23 20:00:00")
        self.assertEqual(len(await self.run_job()), 2)
        self.set_room(678910, 1, "画画", "2026-12-23 20:30:00")
        with self.database_is_away():
            self.assertEqual(await self.run_job(), [])
        [warning] = self.warnings()
        self.assertRegex(warning, "could not check the rooms without the database: .*no connection")
        self.assertEqual([chat for chat, line in await self.run_job() if "画画" in line], sorted(CHATS))
        self.assertEqual(await self.run_job(), [])
        self.assertEqual(self.warnings(), [])

    async def test_announcement_that_cannot_be_saved_is_not_repeated(self):
        settings = {"rooms": [12345], "chat_id": CHATS}
        await self.start_job("bilivestalker", **settings)
        self.set_room(12345, 1, "唱歌", "2026-12-23 20:00:00")
        with self.state_cannot_be_saved():
            self.assertEqual(len(await self.run_job()), 2)
            self.assertEqual(await self.run_job(), [])
            self.assertEqual(await self.run_job(), [])
        self.assertRegex(self.warnings()[0], "bilivestalker: could not save 12345/")
        self.assertEqual(await self.state("bilivestalker"), {})
        self.assertEqual(await self.run_job(), [])  # This saves it.
        await self.restart_job("bilivestalker", **settings)
        self.assertEqual(await self.run_job(), [])

    async def test_announcement_that_could_not_be_saved_is_saved_when_the_bot_stops(self):
        settings = {"rooms": [12345], "chat_id": CHATS}
        await self.start_job("bilivestalker", **settings)
        self.set_room(12345, 1, "唱歌", "2026-12-23 20:00:00")
        with self.state_cannot_be_saved():
            self.assertEqual(len(await self.run_job()), 2)
        await self.restart_job("bilivestalker", **settings)
        self.assertEqual(await self.run_job(), [])

    async def test_announcement_is_saved_only_when_it_is_sent(self):
        """Otherwise a crash would lose it. A chat that has got it does not wait for the others."""
        await self.start_job("bilivestalker", rooms=[12345], chat_id=CHATS)
        self.set_room(12345, 1, "唱歌", "2026-12-23 20:00:00")
        sent = self.telegram.delays["sendMessage", CHATS[0]] = asyncio.Event()
        running = asyncio.create_task(self.run_job())
        async with asyncio.timeout(5):
            while not (saved := await self.state("bilivestalker")):
                await asyncio.sleep(0.01)
            self.assertEqual(saved, {f"12345/{CHATS[1]}": "2026-12-23 20:00:00"})
            self.assertEqual(len(self.telegram.sent("sendMessage")), 2)
            sent.set()
            await running
        self.assertEqual(await self.state("bilivestalker"), {f"12345/{chat}": "2026-12-23 20:00:00" for chat in CHATS})

    async def test_bot_that_stops_during_an_announcement_repeats_nothing(self):
        self.set_room(12345, 1, "唱歌", "2026-12-23 20:00:00")
        sent = self.telegram.delays["sendMessage", CHATS[0]] = asyncio.Event()
        settings = {"rooms": [12345], "chat_id": CHATS}
        await self.start_bot(jobs={"bilivestalker": {"type": "repeating", "interval": 0.2, "settings": settings}})
        async with asyncio.timeout(5):
            while len(self.telegram.sent("sendMessage")) < 2:
                await asyncio.sleep(0.01)

        def finish():
            self.assertFalse(self.running.done())
            sent.set()

        asyncio.get_running_loop().call_later(0.3, finish)
        await self.stop_bot()
        await self.start_job("bilivestalker", **settings)
        self.assertEqual(await self.run_job(), [])

    async def test_one_query_reads_everything(self):
        await self.start_job("bilivestalker", rooms=[12345, 678910], chat_id=CHATS)
        self.set_room(12345, 1, "唱歌", "2026-12-23 20:00:00")
        for expected in [["read", "write", "write"], ["read"]]:
            self.states.used.clear()
            await self.run_job()
            self.assertEqual(self.states.used, expected)
        self.states.used.clear()
        await self.stop_bot()
        self.assertEqual(self.states.used, [])

    async def test_failing_room_does_not_stop_the_others(self):
        def refuse(request):
            raise httpx.ConnectTimeout("")

        await self.start_job("bilivestalker", rooms=[12345, 678910], chat_id=GROUP["id"])
        self.set_room(678910, 1, "画画", "2026-12-23 20:30:00")
        self.websites["api.live.bilibili.com"] = lambda request: (
            refuse(request) if request.url.params["room_id"] == "12345" else self.answer(request)
        )
        [(_, line)] = await self.run_job()
        self.assertIn("画画", line)
        self.assertRegex(self.log.getvalue(), r"\[WARNING\].*12345.*ConnectTimeout")
        self.assertNotIn("678910", self.log.getvalue())

    async def test_rooms_are_checked_at_the_same_time(self):
        asked = set()
        all_asked = asyncio.Event()

        async def answer_when_all_are_asked(request):
            asked.add(request.url.params["room_id"])
            if len(asked) == 2:
                all_asked.set()
            await all_asked.wait()
            return self.answer(request)

        self.websites["api.live.bilibili.com"] = answer_when_all_are_asked
        await self.start_job("bilivestalker", rooms=[12345, 678910], chat_id=GROUP["id"])
        self.set_room(12345, 1, "唱歌", "2026-12-23 20:00:00")
        async with asyncio.timeout(5):
            self.assertEqual(len(await self.run_job()), 1)

    async def test_room_that_is_listed_twice_is_announced_once(self):
        await self.start_job("bilivestalker", rooms=[12345, 12345], chat_id=GROUP["id"])
        self.set_room(12345, 1, "唱歌", "2026-12-23 20:00:00")
        self.assertEqual(len(await self.run_job()), 1)

    async def test_unreachable_chat_is_tried_again_while_the_stream_runs(self):
        await self.start_job("bilivestalker", rooms=[12345], chat_id=CHATS)
        self.set_room(12345, 1, "唱歌", "2026-12-23 20:00:00")
        self.assertCountEqual(await self.run_job_with_one_chat_failing_and_one_slow(), CHATS)
        self.assertEqual([chat for chat, _ in await self.run_job()], CHATS[1:])
        self.telegram.errors.clear()
        self.assertEqual([chat for chat, _ in await self.run_job()], CHATS[1:])
        self.assertEqual(await self.run_job(), [])

    async def test_missed_announcement_is_not_made_after_the_stream(self):
        await self.start_job("bilivestalker", rooms=[12345], chat_id=GROUP["id"])
        self.set_room(12345, 1, "唱歌", "2026-12-23 20:00:00")
        self.telegram.errors["sendMessage"] = "Bad Request: chat not found"
        await self.run_job()
        self.telegram.errors.clear()
        self.set_room(12345, 0)
        self.assertEqual(await self.run_job(), [])


class PizzaIndexTests(AnnouncementTestCase):
    def setUp(self):
        super().setUp()
        self.websites["www.pizzint.watch"] = self.answer

    def answer(self, request):
        self.assertEqual(request.url.path, "/api/dashboard-data")
        self.assertIn("Mozilla/5.0", request.headers["User-Agent"])
        self.assertEqual(set(request.extensions["timeout"].values()), {5})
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

    async def test_level_is_bold(self):
        await self.start_job("pizzint", chat_id=GROUP["id"])
        await self.run_job_at(4)
        await self.run_job_at(3)
        [sent] = self.telegram.sent("sendMessage")
        self.assertIn("<b>DEFCON 3</b>", sent["text"])
        self.assertEqual(sent["parse_mode"], "HTML")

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

    async def test_descriptions_are_plain_text(self):
        await self.start_job("pizzint", chat_id=GROUP["id"], description=["**<b>1 & 2"])
        await self.run_job_at(2)
        [(_, text)] = await self.run_job_at(1)
        self.assertEqual(text, "当前披萨指数：DEFCON 1\n披萨指数上升至**<b>1 & 2")

    async def test_failed_check_is_logged_and_changes_nothing(self):
        await self.start_job("pizzint", chat_id=[GROUP["id"]])
        await self.run_job_at(4)
        for dashboard, next_level, announcements in [
            ({"success": False, "note": "no pizza"}, 4, 0),
            ({"success": True, "note": "no level"}, 3, 1),
            ({"success": False, "defcon_level": 1, "note": "old level"}, 3, 0),
            ({"success": True, "defcon_level": -1, "note": "level unknown"}, 3, 0),
        ]:
            with self.subTest(dashboard):
                self.dashboard = dashboard
                self.assertEqual(await self.run_job(), [])
                self.assertRegex(self.log.getvalue(), rf"\[WARNING\].*{dashboard["note"]}")
                self.assertEqual(len(await self.run_job_at(next_level)), announcements)

    async def test_unreachable_website_is_logged_and_changes_nothing(self):
        def refuse(request):
            raise httpx.ConnectTimeout("")

        await self.start_job("pizzint", chat_id=GROUP["id"])
        await self.run_job_at(4)
        self.websites["www.pizzint.watch"] = refuse
        self.assertEqual(await self.run_job(), [])
        self.assertRegex(self.log.getvalue(), r"\[WARNING\].*pizza index.*ConnectTimeout")
        self.websites["www.pizzint.watch"] = self.answer
        self.assertEqual(await self.run_job_at(4), [])

    async def test_unreachable_chat_is_told_the_change_since_its_last_level(self):
        await self.start_job("pizzint", chat_id=CHATS)
        await self.run_job_at(4)
        self.dashboard = {"success": True, "defcon_level": 2}
        self.assertCountEqual(await self.run_job_with_one_chat_failing_and_one_slow(), CHATS)
        self.telegram.errors.clear()
        self.assertEqual(await self.run_job_at(3), sorted([
            (CHATS[0], "当前披萨指数：DEFCON 3\n披萨指数下降至警戒等级，可能出现紧张局势。"),  # from 2
            (CHATS[1], "当前披萨指数：DEFCON 3\n披萨指数上升至警戒等级，可能出现紧张局势。"),  # from 4
        ]))
        self.assertEqual(await self.run_job_at(3), [])

    async def test_change_while_the_bot_was_away_is_announced_once(self):
        await self.start_job("pizzint", chat_id=CHATS)
        await self.run_job_at(4)
        text = "当前披萨指数：DEFCON 2\n披萨指数上升至临战等级，五角大楼通宵达旦。"
        for level, announcements in [(4, []), (2, sorted((chat, text) for chat in CHATS)), (2, [])]:
            await self.restart_job("pizzint", chat_id=CHATS)
            self.assertEqual(await self.run_job_at(level), announcements)

    async def test_first_level_in_a_new_chat_is_not_announced(self):
        await self.start_job("pizzint", chat_id=CHATS[:1])
        await self.run_job_at(4)
        await self.restart_job("pizzint", chat_id=CHATS)
        self.assertEqual([chat for chat, _ in await self.run_job_at(3)], CHATS[:1])
        await self.restart_job("pizzint", chat_id=CHATS)
        self.assertEqual([chat for chat, _ in await self.run_job_at(2)], sorted(CHATS))

    async def test_nothing_is_announced_while_the_database_is_away(self):
        await self.start_job("pizzint", chat_id=CHATS)
        await self.run_job_at(4)
        with self.database_is_away():
            self.assertEqual(await self.run_job_at(3), [])
        [warning] = self.warnings()
        self.assertRegex(warning, "could not check the pizza index without the database: .*no connection")
        self.assertEqual(len(await self.run_job_at(3)), 2)
        self.assertEqual(self.warnings(), [])

    async def test_level_that_cannot_be_saved_is_not_repeated(self):
        await self.start_job("pizzint", chat_id=CHATS)
        with self.state_cannot_be_saved():
            for level, announcements in [(4, 0), (3, 2), (3, 0)]:
                self.assertEqual(len(await self.run_job_at(level)), announcements)
        self.assertRegex(self.warnings()[0], "pizzint: could not save ")
        self.assertEqual(await self.state("pizzint"), {})
        await self.run_job_at(3)  # This saves it.
        await self.restart_job("pizzint", chat_id=CHATS)
        self.assertEqual(await self.run_job_at(3), [])

    async def test_level_that_could_not_be_saved_is_saved_when_the_bot_stops(self):
        await self.start_job("pizzint", chat_id=CHATS)
        await self.run_job_at(4)
        with self.state_cannot_be_saved():
            self.assertEqual(len(await self.run_job_at(3)), 2)
        await self.restart_job("pizzint", chat_id=CHATS)
        self.assertEqual(await self.run_job_at(3), [])

    async def test_level_is_saved_only_when_it_is_sent(self):
        await self.start_job("pizzint", chat_id=CHATS)
        await self.run_job_at(4)
        sent = self.telegram.delays["sendMessage", CHATS[0]] = asyncio.Event()
        running = asyncio.create_task(self.run_job_at(3))
        async with asyncio.timeout(5):
            while (levels := await self.state("pizzint")) == {str(chat): 4 for chat in CHATS}:
                await asyncio.sleep(0.01)
            self.assertEqual(levels, {str(CHATS[0]): 4, str(CHATS[1]): 3})
            sent.set()
            await running
        self.assertEqual(await self.state("pizzint"), {str(chat): 3 for chat in CHATS})


if __name__ == "__main__":
    unittest.main()
