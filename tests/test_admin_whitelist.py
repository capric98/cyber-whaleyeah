import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, call, patch

import httpx
from telegram.error import Forbidden, TimedOut

from whaleyeah.plugins.admin_whitelist import ADMIN_CACHE_TTL, AdminWhitelist


def admins(*user_ids):
    return tuple(SimpleNamespace(user=SimpleNamespace(id=user_id)) for user_id in user_ids)


class AdminWhitelistTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.lookup = AsyncMock()
        self.bot = SimpleNamespace(get_chat_administrators=self.lookup)

    def update(self, user_id):
        sender = SimpleNamespace(id=user_id) if user_id is not None else None
        return SimpleNamespace(effective_user=sender, get_bot=lambda: self.bot)

    async def test_unreachable_chat_does_not_hide_other_chats_or_cache_a_denial(self):
        whitelist = AdminWhitelist([-101, -102])
        timeout = TimedOut()
        timeout.__cause__ = httpx.ReadTimeout("read timed out")
        self.lookup.side_effect = [TimedOut(), timeout, admins(42), admins(43)]

        with self.assertLogs("whaleyeah.plugins.admin_whitelist", level="WARNING") as logs:
            self.assertTrue(await whitelist.allows(self.update(42)))
        self.assertIn("-101", logs.output[0])
        self.assertIn("ReadTimeout", logs.output[0])
        self.assertEqual(self.lookup.await_args_list, [call(chat_id=-101), call(chat_id=-101), call(chat_id=-102)])

        self.assertTrue(await whitelist.allows(self.update(42)))
        self.assertEqual(self.lookup.await_count, 3)
        self.assertTrue(await whitelist.allows(self.update(43)))
        self.lookup.assert_awaited_with(chat_id=-101)

    async def test_expired_admins_are_not_trusted_if_refresh_fails(self):
        whitelist = AdminWhitelist([-101])
        self.lookup.side_effect = [admins(42), Forbidden("unavailable"), admins(43)]
        with patch("whaleyeah.plugins.admin_whitelist.monotonic", return_value=10) as clock:
            self.assertTrue(await whitelist.allows(self.update(42)))
            self.assertFalse(await whitelist.allows(self.update(43)))
            self.lookup.assert_awaited_once_with(chat_id=-101)

            clock.return_value += ADMIN_CACHE_TTL
            with self.assertLogs("whaleyeah.plugins.admin_whitelist", level="WARNING"):
                self.assertFalse(await whitelist.allows(self.update(42)))
            self.assertEqual(self.lookup.await_count, 2)
            self.assertTrue(await whitelist.allows(self.update(43)))
            self.assertFalse(await whitelist.allows(self.update(42)))
            self.assertEqual(self.lookup.await_count, 3)

    async def test_concurrent_commands_share_a_lookup_even_if_one_is_cancelled(self):
        whitelist = AdminWhitelist([-101])
        started = asyncio.Event()
        release = asyncio.Event()

        async def fetch(chat_id):
            started.set()
            await release.wait()
            return admins(42)

        self.lookup.side_effect = fetch
        first = asyncio.create_task(whitelist.allows(self.update(41)))
        second = asyncio.create_task(whitelist.allows(self.update(42)))
        await started.wait()
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        release.set()
        self.assertTrue(await second)
        self.lookup.assert_awaited_once_with(chat_id=-101)

    async def test_empty_whitelist_or_missing_sender_does_not_grant_access(self):
        self.assertFalse(await AdminWhitelist([]).allows(self.update(42)))
        self.assertFalse(await AdminWhitelist([-101]).allows(self.update(None)))
        self.lookup.assert_not_awaited()
