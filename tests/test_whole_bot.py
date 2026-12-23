"""Run every feature at once, and send an update of every kind through the bot.

This finds what the tests of single features do not look for: what blocks the event loop, errors that nobody expects,
and tasks that nobody waits for.
"""

import asyncio
import gc
import itertools
import json
from time import perf_counter, thread_time
import unittest
from unittest.mock import patch

import httpx
import httpx2
from telegram import Update
from telegram.ext import TypeHandler

from fake_bot import BotTestCase
from fake_telegram import GROUP, PRIVATE_CHAT, shown
from fake_updates import UPDATES
from whaleyeah.feature import JOBS, PLUGINS
from whaleyeah.tg import drafts


LONGEST_STEP = 0.1  # seconds for which the event loop may do nothing else
CHATS = [GROUP["id"], PRIVATE_CHAT["id"]]
AI = {"api_key": "key", "model": "model", "whitelist_chat": [GROUP["id"]]}
PLUGIN_SETTINGS = {
    "saucenao": {"api_key": "key"},
    "openai": AI,
    "openai_compatible": {**AI, "command": "gpt", "api_type": "chat"},
    "gemini": AI,
}
DEBUG_PLUGINS = {"chatterbox": {}, "inlineexample": {}}
JOB_SETTINGS = {
    "bilivestalker": {"rooms": [12345, 678910], "chat_id": CHATS},
    "pizzint": {"chat_id": CHATS},
}


def events(*events):
    """Answer as AI services do."""
    content = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
    return httpx2.Response(200, headers={"Content-Type": "text/event-stream"}, content=content + "data: [DONE]\n\n")


def answer_of_openai(request):
    text = "Hello" * (9999 if "long" in request.content.decode() else 1)
    if request.url.path.endswith("/responses"):
        return events({
            "type": "response.output_text.delta", "delta": text, "item_id": "1", "output_index": 0, "content_index": 0,
            "sequence_number": 0,
        })
    chunk = {"id": "1", "object": "chat.completion.chunk", "created": 1, "model": "model"}
    return events({**chunk, "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]})


def answer_of_gemini(request):
    text = "Hello" * (9999 if "long" in request.content.decode() else 1)
    return events(
        {"event_type": "step.start", "index": 0, "step": {"type": "model_output"}},
        {"event_type": "step.delta", "index": 0, "delta": {"type": "text", "text": text}},
        {"event_type": "step.stop", "index": 0},
        {"event_type": "interaction.completed", "interaction": {"id": "1", "status": "completed"}},
    )


def answer_of_saucenao(request):
    return httpx.Response(200, json={
        "header": {"user_id": "1", "status": 0, "short_remaining": 3, "long_remaining": 99},
        "results": [{"header": {"similarity": "95.0", "index_name": "Pixiv"}, "data": {"author_name": "Painter"}}],
    })


class WholeBotTests(BotTestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(drafts, "_CHAT_CALL_GAP", 0.0))
        self.telegram.results["sendRichMessage"] = self.telegram.results["sendMessage"]
        live_statuses, levels = itertools.cycle([0, 1]), itertools.cycle([1, 2, 3, 4, 5])
        self.asked = dict.fromkeys(websites := {
            "api.telegram.org": lambda request: httpx.Response(200, content=b"\x89PNG\r\n\x1a\n"),
            "api.openai.com": answer_of_openai,
            "generativelanguage.googleapis.com": answer_of_gemini,
            "shz.al": lambda request: httpx.Response(200, json={"url": "https://shz.al/abcd"}),
            "saucenao.com": answer_of_saucenao,
            "api.live.bilibili.com": lambda request: httpx.Response(200, json={
                "code": 0, "data": {"live_status": next(live_statuses), "title": "唱歌", "live_time": "today"},
            }),
            "www.pizzint.watch": lambda request: httpx.Response(200, json={"success": True, "defcon_level": next(levels)}),
        }, 0)
        self.telegram.files["documents/file_1.png"] = b"\x89PNG\r\n\x1a\n"

        def counted(host, answer):
            def count(request):
                self.asked[host] += 1
                return answer(request)
            return count

        self.websites |= {host: counted(host, answer) for host, answer in websites.items()}

        self.slow_steps = []  # with the time that each one computed
        run = asyncio.Handle._run

        def measure(step):
            began, computed = perf_counter(), thread_time()
            run(step)
            if perf_counter() - began > LONGEST_STEP:
                self.slow_steps.append((thread_time() - computed, repr(step)))

        self.enterContext(patch.object(asyncio.Handle, "_run", measure))

    async def check_steps(self, do, *arguments):
        """Do something, and fail if it blocks the event loop.

        On a busy computer, any step can be slow. But then it computes little, and is not slow every time.
        """
        for _ in range(20):
            self.slow_steps.clear()
            await do(*arguments)
            if not self.slow_steps:
                return
            if max(self.slow_steps)[0] > LONGEST_STEP:
                break
        self.fail(f"This blocks the event loop: {self.slow_steps}")

    async def let_jobs_run(self):
        hosts = ["api.live.bilibili.com", "www.pizzint.watch"]
        enough = {host: self.asked[host] + 3 for host in hosts}
        async with asyncio.timeout(10):
            while any(self.asked[host] < enough[host] for host in hosts):
                await asyncio.sleep(0.01)

    async def send_everything(self, plugins):
        await self.start_bot(plugins=plugins, jobs={
            name: {"type": "repeating", "interval": 0.05, "settings": settings} for name, settings in JOB_SETTINGS.items()
        })
        self.assertNotIn("disabled", self.log.getvalue())
        [enabled] = [names for sent in await self.send("/help") if (names := shown(sent).split("\n⦁ ")[1:])]
        self.assertCountEqual(enabled, [*plugins, "iwaku"])
        # The AI commands block the event loop once, while they load modules for their first answers.
        for request in itertools.product(["/openai", "/gpt", "/gemini"], ["天气", "long"]):
            await self.send(" ".join(request))
        # A garbage collection would count as work of whatever it interrupts. Let it skip all that is loaded now.
        gc.freeze()
        self.addCleanup(gc.unfreeze)
        await self.check_steps(self.let_jobs_run)

        kinds = set()

        async def remember_kind(update, context):
            kinds.update(kind for kind in Update.ALL_TYPES if getattr(update, kind))

        self.application.add_handler(TypeHandler(Update, remember_kind), 99)
        for kind, contents in UPDATES.items():
            for content in contents:
                try:
                    await self.check_steps(self.receive, kind, content)
                except Exception as error:
                    error.add_note(f"The update was a {kind}: {content}")
                    raise
        await self.receive("kind_of_the_future", {"id": "1"})
        self.assertEqual(kinds, set(Update.ALL_TYPES))

        await self.check_steps(self.let_jobs_run)  # They still run.
        await self.stop_bot()

    async def test_every_kind_of_update_and_every_job(self):
        self.assertEqual({*PLUGIN_SETTINGS, *DEBUG_PLUGINS}, set(PLUGINS))
        self.assertEqual(set(JOB_SETTINGS), set(JOBS))
        await self.send_everything(PLUGIN_SETTINGS)
        self.assertNotIn(0, self.asked.values())
        self.assertGreater(len(self.history.documents), 0)

    async def test_every_kind_of_update_with_the_debug_plugins(self):
        await self.send_everything(PLUGIN_SETTINGS | DEBUG_PLUGINS)


if __name__ == "__main__":
    unittest.main()
