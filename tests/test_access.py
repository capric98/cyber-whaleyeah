"""Only administrators may do some things, and Telegram is asked about them as rarely as possible."""

import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, call, patch

import httpx
from telegram.error import Forbidden, TimedOut

from whaleyeah.tg.access import ADMIN_CACHE_TTL, Administrators


def admins(*user_ids):
    return tuple(SimpleNamespace(user=SimpleNamespace(id=user_id)) for user_id in user_ids)


class AdministratorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.lookup = AsyncMock()
        self.administrators = Administrators(SimpleNamespace(get_chat_administrators=self.lookup))

    async def allows(self, user_id, *chat_ids):
        return await self.administrators.include(SimpleNamespace(id=user_id), chat_ids or (-101,))

    async def test_unreachable_chat_does_not_hide_other_chats_or_cache_a_denial(self):
        timeout = TimedOut()
        timeout.__cause__ = httpx.ReadTimeout("read timed out")
        self.lookup.side_effect = [TimedOut(), timeout, admins(42), admins(43)]

        with self.assertLogs("whaleyeah.tg.access", level="WARNING") as logs:
            self.assertTrue(await self.allows(42, -101, -102))
        self.assertIn("-101", logs.output[0])
        self.assertIn("ReadTimeout", logs.output[0])
        self.assertEqual(self.lookup.await_args_list, [call(chat_id=-101), call(chat_id=-101), call(chat_id=-102)])

        self.assertTrue(await self.allows(42, -101, -102))
        self.assertEqual(self.lookup.await_count, 3)
        self.assertTrue(await self.allows(43, -101, -102))
        self.lookup.assert_awaited_with(chat_id=-101)

    async def test_expired_admins_are_not_trusted_if_refresh_fails(self):
        self.lookup.side_effect = [admins(42), Forbidden("unavailable"), admins(43)]
        with patch("whaleyeah.tg.access.monotonic", return_value=10) as clock:
            self.assertTrue(await self.allows(42))
            self.assertFalse(await self.allows(43))
            self.lookup.assert_awaited_once_with(chat_id=-101)

            clock.return_value += ADMIN_CACHE_TTL
            with self.assertLogs("whaleyeah.tg.access", level="WARNING"):
                self.assertFalse(await self.allows(42))
            self.assertEqual(self.lookup.await_count, 2)
            self.assertTrue(await self.allows(43))
            self.assertFalse(await self.allows(42))
            self.assertEqual(self.lookup.await_count, 3)

    async def test_concurrent_commands_share_a_lookup_even_if_one_is_cancelled(self):
        started = asyncio.Event()
        release = asyncio.Event()

        async def fetch(chat_id):
            started.set()
            await release.wait()
            return admins(42)

        self.lookup.side_effect = fetch
        first = asyncio.create_task(self.allows(41))
        second = asyncio.create_task(self.allows(42))
        await started.wait()
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        release.set()
        self.assertTrue(await second)
        self.lookup.assert_awaited_once_with(chat_id=-101)

    async def test_empty_whitelist_or_missing_sender_does_not_grant_access(self):
        self.assertFalse(await self.administrators.include(SimpleNamespace(id=42), []))
        self.assertFalse(await self.administrators.include(None, [-101]))
        self.lookup.assert_not_awaited()

    async def test_each_chat_has_administrators_of_its_own(self):
        self.lookup.side_effect = lambda chat_id: {-101: admins(42), -102: admins(43), "@whales": admins(44)}[chat_id]
        self.assertTrue(await self.allows(42, -101))
        self.assertFalse(await self.allows(42, -102))
        self.assertTrue(await self.allows(44, -102, "@whales"))
        self.assertFalse(await self.allows(44, -101, -102))
        self.assertEqual(self.lookup.await_count, 3)

    async def test_slow_chat_does_not_delay_a_known_administrator(self):
        self.lookup.return_value = admins(42)
        self.assertTrue(await self.allows(42, -102))
        self.lookup.side_effect = AssertionError("asked about the first chat")
        self.assertTrue(await self.allows(42, -101, -102))

    async def test_no_lookup_is_left_behind(self):
        asked = asyncio.Event()

        async def fetch(chat_id):
            asked.set()
            try:
                await asyncio.sleep(10)
            finally:
                await asyncio.sleep(0.01)

        self.lookup.side_effect = fetch
        async with asyncio.timeout(5), self.administrators:
            question = asyncio.create_task(self.allows(42))
            await asked.wait()
            question.cancel()
            await asyncio.wait([question])
        self.assertEqual(asyncio.all_tasks(), {asyncio.current_task()})
