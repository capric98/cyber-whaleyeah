"""Check what PostgreSQL keeps of the versions of a message."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from itertools import permutations
import json

import psycopg

from integration.postgres import DatabaseTestCase
from whaleyeah.features.history.store import HistoryStore, Version
from whaleyeah.storage.database import Database


CHAT = -1001145141919
SENT = datetime(2026, 1, 1, tzinfo=UTC)
LATER = SENT + timedelta(minutes=5)


def recorded(text, *, revision=100, **changes):
    return Version(**{
        "chat_id": CHAT, "message_id": 1, "sender_id": 43, "sender_name": "李雷", "sent_at": SENT, "edited_at": None,
        "recorded": True, "revision": revision, "kind": "text", "text": text, "original": json.dumps({"text": text}),
        **changes,
    })


def imported(text, *, revision=1, **changes):
    return recorded(text, revision=revision, **{"recorded": False, "original": None, "sender_name": "李雷 (now)", **changes})


class SavingTests(DatabaseTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.query("DROP SCHEMA public CASCADE")
        self.query("CREATE SCHEMA public")
        self.store = HistoryStore(await self.enterAsyncContext(Database(self.uri)))

    def stored(self, columns, table="messages"):
        return self.query(f"SELECT {columns} FROM {table} ORDER BY chat_id, message_id")

    async def test_all_fields_are_stored(self):
        original = '{"update_id": 100,  "message": {"text": "看图"}}'  # as it is, with both blanks
        await self.store.save([
            recorded("看图", message_id=7, kind="photo", edited_at=LATER, original=original),
            recorded("猫", message_id=8, original=original),
            recorded("狗", message_id=9, original=None),
            imported("Wi-Fi 断了", message_id=-8),
        ])
        self.assertEqual(
            self.stored("""chat_id, message_id, sender_id, sender_name, sent_at, nullif(edited_at, '-infinity'), recorded,
                           revision, kind, text, spelling"""),
            [
                (CHAT, -8, 43, "李雷 (now)", SENT, None, False, 1, "text", "Wi-Fi 断了", "wifi断了"),
                (CHAT, 7, 43, "李雷", SENT, LATER, True, 100, "photo", "看图", "看图"),
                (CHAT, 8, 43, "李雷", SENT, None, True, 100, "text", "猫", "猫"),
                (CHAT, 9, 43, "李雷", SENT, None, True, 100, "text", "狗", "狗"),
            ],
        )
        self.assertEqual(
            self.stored("chat_id, message_id, nullif(edited_at, '-infinity'), revision, data::text", "message_originals"),
            [(CHAT, 7, LATER, 100, original), (CHAT, 8, None, 100, original)],
        )

    async def test_order_of_the_versions_does_not_matter(self):
        # From the lowest to the highest rank.
        versions = [
            imported("import", revision=8), imported("next import", revision=9), recorded("sent", revision=5),
            recorded("sent, received again", revision=6),
            imported("edited in the same second, imported", edited_at=SENT, revision=7),
            recorded("edited in the same second", edited_at=SENT, revision=4),
            imported("edited later, imported", edited_at=LATER, revision=2),
            recorded("edited later", edited_at=LATER, revision=2),
            recorded("edited twice in a second", edited_at=LATER, revision=3),
        ]
        for lower, higher in zip(versions, versions[1:]):
            with self.subTest(lower=lower.text, higher=higher.text):
                for number, order in enumerate(([lower, higher], [higher, lower], [lower, higher, lower])):
                    for version in order:
                        await self.store.save([replace(version, message_id=number)])
                    await self.store.save([replace(version, message_id=number + 10) for version in order])
                self.assertEqual(self.stored("text"), [(higher.text,)] * 6)
                self.query("TRUNCATE messages CASCADE")

        orders = list(permutations([versions[0], versions[3], *versions[-3:]]))
        for place in range(5):  # every order is a message of its own
            await self.store.save([replace(order[place], message_id=number) for number, order in enumerate(orders)])
        last = versions[-1]
        self.assertEqual(set(self.stored("edited_at, recorded, revision, text")), {(LATER, True, 3, last.text)})
        self.assertEqual(set(self.stored("edited_at, revision, data::text", "message_originals")), {(LATER, 3, last.original)})
        self.assertEqual(len(self.stored("text")), len(orders))

    async def test_versions_that_arrive_at_the_same_time(self):
        batches = []
        for number in range(12):  # two edits in each second
            version = recorded(f"edit {number}", edited_at=SENT + timedelta(seconds=number // 2), revision=number)
            batch = [replace(version, message_id=message) for message in range(20)]
            batches += [batch, batch[::-1]]
        async with asyncio.timeout(10):
            await asyncio.gather(*(self.store.save(batch) for batch in batches))
        self.assertEqual(self.stored("text"), [("edit 11",)] * 20)
        self.assertEqual(self.stored("revision, data->>'text'", "message_originals"), [(11, "edit 11")] * 20)

    async def test_import_changes_no_name_and_no_original(self):
        await self.store.save([recorded("before")])
        await self.store.save([imported("after", edited_at=LATER)])
        self.assertEqual(self.stored("sender_name, recorded, text"), [("李雷", False, "after")])
        self.assertEqual(self.stored("data->>'text'", "message_originals"), [("before",)])

        await self.store.save([recorded("last", sender_name="李雷雷", edited_at=LATER, revision=101, kind="photo")])
        self.assertEqual(self.stored("sender_name, recorded, kind, text"), [("李雷雷", True, "photo", "last")])

    async def test_import_with_an_original_does_not_save_it(self):
        await self.store.save([recorded("before"), imported("other", message_id=2, original='{"text": "other"}')])
        await self.store.save([imported("after", edited_at=LATER, original='{"text": "after"}')])
        self.assertEqual(self.stored("text"), [("after",), ("other",)])
        self.assertEqual(self.stored("message_id, data->>'text'", "message_originals"), [(1, "before")])

    async def test_original_is_kept_even_if_an_import_has_a_later_text(self):
        await self.store.save([imported("after", edited_at=LATER)])
        await self.store.save([recorded("before")])
        self.assertEqual(self.stored("sender_name, text"), [("李雷 (now)", "after")])
        self.assertEqual(self.stored("data->>'text'", "message_originals"), [("before",)])

    async def test_characters_that_postgresql_does_not_accept(self):
        original = json.dumps({"text": "a\0b\ud83d"})
        self.assertIn(r"\u0000", original)
        self.assertIn(r"\ud83d", original)
        await self.store.save([recorded("a\0b\ud83d 😂\udc00", sender_name="\ud83d李\0雷", original=original)])
        self.assertEqual(self.stored("sender_name, text"), [("李雷", "ab 😂")])
        self.assertEqual(self.stored("data::text", "message_originals"), [(original,)])

    async def test_batch_is_saved_as_a_whole_or_not_at_all(self):
        with self.assertRaises(psycopg.errors.CheckViolation):
            await self.store.save([recorded("good"), recorded("bad", message_id=2, kind="sticker")])
        with self.assertRaises(psycopg.errors.InvalidTextRepresentation):
            await self.store.save([recorded("good"), recorded("bad", message_id=2, original="{")])
        self.assertEqual(self.stored("text"), [])
        self.assertEqual((await self.store.save([])).total(), 0)

    async def test_what_saving_did(self):
        async def save(*versions):
            return dict(+await self.store.save(versions))

        first = recorded("first")
        self.assertEqual(await save(first, replace(first, message_id=2)), {"new": 2})
        self.assertEqual(await save(first, replace(first, message_id=2, revision=101)), {"kept": 1, "same": 1})
        self.assertEqual(await save(recorded("second", edited_at=LATER)), {"changed": 1})
        self.assertEqual(await save(recorded("second", edited_at=LATER, revision=101, kind="photo")), {"changed": 1})
        self.assertEqual(await save(imported("third", edited_at=LATER), imported("third", message_id=3)), {"kept": 1, "new": 1})
        twice = [recorded("a", message_id=4), recorded("b", message_id=4, revision=101)]
        self.assertEqual(await save(*twice), {"new": 1, "changed": 1})

    async def test_early_messages_are_replaced_as_a_whole_or_not_at_all(self):
        early = [imported("old 1", message_id=-1), imported("old 2", message_id=-2), imported("other", chat_id=CHAT - 1, message_id=-2)]
        await self.store.save([*early, imported("late")])
        rows = "chat_id, message_id, text"
        before = self.stored(rows)

        with self.assertRaises(ZeroDivisionError):
            async with self.store.replacing_early_messages(CHAT) as (_, save):
                await save([imported("new 2", message_id=-2, revision=2)])
                1 / 0
        self.assertEqual(self.stored(rows), before)

        async with self.store.replacing_early_messages(CHAT) as (number, save):
            self.assertEqual(number, 2)
            self.assertEqual(dict(+await save([imported("new 2", message_id=-2)])), {"new": 1})
            with self.assertRaises(psycopg.errors.NumericValueOutOfRange):  # and the others stay
                await save([imported("good", message_id=-4), imported("bad", message_id=-5, sender_id=2**70)])
            await self.store.save([recorded("meanwhile", message_id=5)])  # nobody has to wait
            self.assertEqual(await save([imported("new 3", message_id=-3)]), {"new": 1, "kept": 0})
            self.assertEqual(self.stored(rows), [*before, (CHAT, 5, "meanwhile")])
        self.assertEqual(self.stored(rows), [
            (CHAT - 1, -2, "other"), (CHAT, -3, "new 3"), (CHAT, -2, "new 2"), (CHAT, 1, "late"), (CHAT, 5, "meanwhile"),
        ])

    async def test_vacuum_updates_the_statistics(self):
        await self.store.save([recorded("hello", message_id=number) for number in range(50)])
        await self.store.vacuum()
        self.assertEqual(
            self.query("SELECT relname, reltuples FROM pg_class WHERE relname IN ('messages', 'message_originals') ORDER BY 1"),
            [("message_originals", 50), ("messages", 50)],
        )
        # The connection still makes transactions, or this would delete the message at once.
        await self.store.save([recorded("early", message_id=-1)])
        with self.assertRaises(ZeroDivisionError):
            async with self.store.replacing_early_messages(CHAT):
                raise ZeroDivisionError
        self.assertEqual(len(self.stored("text")), 51)

    async def test_imports_are_numbered(self):
        self.assertEqual([await self.store.next_import() for _ in range(3)], [1, 2, 3])
