"""Check the search of the history in PostgreSQL."""

import asyncio
from datetime import UTC, datetime, timedelta
import random
import re
from time import monotonic
from unittest.mock import patch

import psycopg

from integration.postgres import DatabaseTestCase
from search_reference import SETS, find, find_nearest, load_set, search_keys, search_text, words
from whaleyeah.features.history import rules, store
from whaleyeah.features.history.store import HistoryStore, Version
from whaleyeah.storage.database import Database


CHAT, OTHER_CHAT, THIRD_CHAT = -1001145141919, -1002222222222, -1003333333333
START = datetime(2026, 1, 1, tzinfo=UTC)

# For random messages and queries: scripts, signs, characters that NFKC or case folding changes, and all kinds of blanks.
ATOMS = [
    *"数据库迁移王小明卡站年一二，。！？～…「」 　\n", *"abCDxyzQ019-_./+#:@&%$^*()[]{}|\\?'\"<>=~`",
    "ＡＢ", "１２", "ß", "ẞ", "İ", "ı", "ſ", "ﬁ", "Σ", "ς", "é", "e\u0301", "Ё", "カ", "ｶﾞ", "がく", "한국",
    "😂", "❤️", "👩‍💻", "々", "〇", "ー",
    "\u200b", "½", "²", "㋿", "gpt", "GPT-4", "wi-fi", "C++", "node.js", "postgres", "Docker", "ïdéal", "привет",
    "\u00b4", "\u00a8", "\uffe3", "\u309b", "\u309c", "\ufdfa",  # NFKC gives these a blank
    "\u00a0", "\u0085", "\u1680", "\u2028", "\u001f", "\t",
]


def misspell(rng, query):
    """Leave out, double, replace or swap a character."""
    if len(query) < 2:
        return query
    place = rng.randrange(len(query) - 1)
    head, character, following, tail = query[:place], query[place], query[place + 1], query[place + 2:]
    return head + rng.choice([
        following, character * 2 + following, rng.choice("abcxyz明年") + following, following + character,
    ]) + tail


def random_message(rng):
    return "".join(rng.choices(ATOMS, k=rng.randint(1, 30)))


def random_query(rng, message):
    """Mostly a part of the message, perhaps in another spelling or with a mistake."""
    if rng.random() < 0.2:
        return "".join(rng.choices(ATOMS, k=rng.randint(1, 6)))
    start = rng.randrange(len(message))
    query = message[start:start + rng.randint(1, 9)]
    return rng.choice([
        query, query.upper(), query.lower(), query.replace("-", ""), query.replace(" ", ""),
        misspell(rng, query), misspell(rng, query),
    ])


class SearchTestCase(DatabaseTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.database = await self.enterAsyncContext(Database(self.uri))
        self.store = HistoryStore(self.database)
        self.query("TRUNCATE messages CASCADE")

    async def save(self, texts, *, chat=CHAT, apart=timedelta(minutes=1)):
        """Save texts by message id. A higher id is a newer message, unless `apart` is nothing."""
        await self.store.save([
            Version(
                chat_id=chat, message_id=number, sender_id=43, sender_name="李雷", sent_at=START + number * apart,
                edited_at=None, recorded=True, revision=number, kind="text", text=text,
            )
            for number, text in texts.items()
        ])

    async def find(self, query, *chats, after=None):
        """The ids and the page."""
        page = await self.store.search(chats or [CHAT], query, after)
        return [message.message_id for message in page.messages], page


class SearchTests(SearchTestCase):
    async def test_page_has_typed_messages_and_their_number(self):
        await self.save({1: "数据库", 2: "看 GPT-4", 3: "gpt4 又降智"})
        ids, page = await self.find("GPT 4")
        self.assertEqual((ids, page.total, page.nearest, page.next), ([3, 2], 2, False, None))
        self.assertEqual(page.messages[1], store.Message(
            chat_id=CHAT, message_id=2, sender_name="李雷", sent_at=START + timedelta(minutes=2), kind="text", text="看 GPT-4",
        ))

    async def test_query_that_asks_for_nothing(self):
        await self.save({1: "a b", 2: ""})
        for query in ("", " ", "a", "\0", "\ud83d"):
            self.assertEqual(await self.store.search([CHAT], query), store.Page(messages=[]), repr(query))
        ids, _ = await self.find("\0gp\ud83dt4")
        self.assertEqual(ids, [])

    async def test_characters_that_postgresql_does_not_accept_are_ignored(self):
        await self.save({1: "gpt4"})
        self.assertEqual((await self.find("\0gp\ud83dt4"))[0], [1])

    async def test_message_without_text_is_never_found(self):
        await self.save({1: "猫粮"})
        await self.store.save([Version(
            chat_id=CHAT, message_id=1, sender_id=43, sender_name="李雷", sent_at=START,
            edited_at=START, recorded=True, revision=9, kind="photo", text="",
        )])
        for query in ("猫粮", "猫", "猫娘"):
            self.assertEqual((await self.find(query))[1], store.Page(messages=[], total=0))

    async def test_nearest_messages_only_if_the_first_page_is_empty(self):
        await self.save({1: "docker 日志", 2: "docker 又挂了", 3: "清理日志"})
        self.assertEqual((await self.find("docker 日志"))[1].nearest, False)
        ids, page = await self.find("docker 日志 备份")
        self.assertEqual((ids, page.total, page.nearest, page.next), ([1], 1, True, None))
        ids, page = await self.find("备份")
        self.assertEqual((ids, page.total, page.nearest, page.next), ([], 0, False, None))

        before_all = store.Position(sent_at=START, chat_id=CHAT, message_id=1)
        self.assertEqual(await self.find("dokcer", after=before_all), ([], store.Page(messages=[])))

    async def test_nearest_messages_are_the_twenty_newest_of_the_best(self):
        await self.save({number: "docker 日志" if number % 2 else "docker" for number in range(1, 61)})
        ids, page = await self.find("docker 日志 备份")
        self.assertEqual(ids, list(range(59, 20, -2)))
        self.assertEqual((page.total, page.next), (20, None))

    async def test_more_conditions_count_more_than_fewer_mistakes(self):
        await self.save({1: "docker iphone 日志", 2: "dokcer iphnoe", 3: "docker iphone"})
        self.assertEqual((await self.find("dokcer iphnoe 日志"))[0], [1])
        self.assertEqual((await self.find("dokcer iphnoe 备份"))[0], [2])

    async def test_mistake_is_not_a_line_break(self):
        # In PostgreSQL a dot also stands for a line break, in Python it does not.
        await self.save({1: "睡\n觉", 2: "王\n明"})
        for query in ("睡觉", "王晓明"):
            self.assertEqual((await self.find(query))[0], [])

    async def test_full_pages_of_another_chat_are_never_shown(self):
        """Each query of the search has to keep the chats apart, so let the other chat fill a page in each of them."""
        for name, query, own, others, shown, total in (
            ("the newest messages", "docker", dict.fromkeys(range(1, 31), "docker"), "docker", range(30, 10, -1), 30),
            ("the index", "docker", {1: "docker", 2: "docker"}, "docker", [2, 1], 2),
            ("the index, without a match", "docker", {1: "猫"}, "docker", [], 0),
            ("the second search", "docker 日志", {1: "docker", 2: "日志", 3: "猫"}, "docker", [2, 1], 2),
            ("the second search, better match", "docker 日志 备份", {1: "docker", 2: "猫"}, "docker 日志", [1], 1),
            ("the second search, without a match", "docekr", {1: "猫"}, "docker", [], 0),
        ):
            self.query("TRUNCATE messages CASCADE")
            await self.save(own)
            # Their messages are more, and newer.
            await self.save(dict.fromkeys(range(101, 151), others), chat=OTHER_CHAT)
            await self.save(dict.fromkeys(range(201, 251), others), chat=THIRD_CHAT)
            with self.subTest(name):
                _, page = await self.find(query)
                self.assertEqual(
                    [(message.chat_id, message.message_id) for message in page.messages], [(CHAT, number) for number in shown],
                )
                self.assertEqual(page.total, total)
                for chats in ([], [-1]):
                    self.assertEqual(await self.store.search(chats, query), store.Page(messages=[], total=0))
                page = await self.store.search([THIRD_CHAT, CHAT], query)
                self.assertNotIn(OTHER_CHAT, {message.chat_id for message in page.messages})

    async def test_no_search_shows_another_chat(self):
        everything = {1: "docker 日志", 2: "docker 又挂了", 3: "备份日志"}
        await self.save(everything)
        await self.save({**everything, 4: "docker 日志 备份"}, chat=OTHER_CHAT)
        await self.save(everything, chat=THIRD_CHAT)
        for query, expected in (("docker", {1, 2}), ("docekr 日志", {1}), ("docker 日志 恢复", {1}), ("docker 日志 备份", {1, 3})):
            for chats in ([CHAT], [THIRD_CHAT], [CHAT, THIRD_CHAT], [THIRD_CHAT, CHAT, CHAT]):
                with self.subTest(query=query, chats=chats):
                    _, page = await self.find(query, *chats)
                    found = [(message.chat_id, message.message_id) for message in page.messages]
                    self.assertCountEqual(found, [(chat, number) for chat in set(chats) for number in expected])
        self.assertEqual(await self.find("docker", -1), ([], store.Page(messages=[], total=0)))
        self.assertEqual((await self.store.search([], "docker")).messages, [])

    async def test_pages_have_no_gaps_and_no_repeats(self):
        for apart, others, pages in (
            (timedelta(0), 27, 4),  # all in one second; the last page is empty, because the one before was full
            (timedelta(seconds=1), 26, 3),  # one message of each chat in a second; the first page ends between them
        ):
            self.query("TRUNCATE messages CASCADE")
            await self.save(dict.fromkeys(range(1, 34), "docker"), apart=apart)
            await self.save(dict.fromkeys(range(1, others + 1), "docker"), chat=OTHER_CHAT, apart=apart)
            await self.save(dict.fromkeys(range(100, 130), "doc ock cke ker"), apart=apart)  # has all keys of docker
            found, totals, after = [], [], None
            for number in range(1, pages + 1):
                page = await self.store.search([OTHER_CHAT, CHAT, CHAT], "docker", after)
                found += [(message.sent_at, message.chat_id, message.message_id) for message in page.messages]
                totals.append(page.total)
                after = page.next
                self.assertIs(after is None, number == pages)
            self.assertEqual(totals, [33 + others, *[None] * (pages - 1)])
            self.assertEqual(len(set(found)), 33 + others)
            self.assertEqual(found, sorted(found, reverse=True))
            self.assertEqual((await self.find("docker"))[1].total, 33)

    async def test_long_history(self):
        await self.save({number: "docker" if number <= 1100 else f"hello {number}" for number in range(1, 6501)})
        await self.save({number: "hello" for number in range(1, 6001)}, chat=OTHER_CHAT)
        ids, page = await self.find("docker")  # far behind the newest messages
        self.assertEqual((ids, page.total), (list(range(1100, 1080, -1)), 1000))
        ids, page = await self.find("docker", after=page.next)
        self.assertEqual((ids, page.total), (list(range(1080, 1060, -1)), None))
        ids, page = await self.find("docker", CHAT, OTHER_CHAT)
        self.assertEqual(ids, list(range(1100, 1080, -1)))
        # Among the newest are some, but not a whole page.
        await self.save({number: "docker" for number in range(6501, 6511)})
        ids, page = await self.find("docker")
        self.assertEqual(ids, [*range(6510, 6500, -1), *range(1100, 1090, -1)])

    async def test_search_that_is_blocked_ends_and_leaves_no_query_behind(self):
        await self.save({1: "docker"})
        with psycopg.connect(self.uri) as other:
            other.execute("LOCK messages")
            with patch.object(store, "SEARCH_LIMIT", 0.3):
                started = monotonic()
                with self.assertRaises(TimeoutError):
                    await self.find("docker")
                self.assertLess(monotonic() - started, 3)
            self.assertNotIn(("active",), self.of_sessions("state"))
        self.assertEqual((await self.find("docker"))[0], [1])

    async def test_server_gives_up_too_but_only_on_searches(self):
        settings = []
        fetch = store._fetch

        async def spy(connection, *arguments):
            settings.extend(await (await connection.execute("SHOW statement_timeout")).fetchall())
            return await fetch(connection, *arguments)

        with patch.object(store, "_fetch", spy):
            await self.find("docker")
            self.assertEqual(set(settings), {("5s",)})
            async with self.database.connection() as connection:
                self.assertEqual(await (await connection.execute("SHOW statement_timeout")).fetchall(), [("0",)])


class SameAsPythonTests(SearchTestCase):
    """The patterns and the SQL functions have to mean the same in PostgreSQL as in Python."""

    async def compare(self, texts, queries):
        """Both searches, as the bot uses them, and the second one also for queries that need only the first."""
        for query in queries:
            query = store.clean(query)
            with self.subTest(query=ascii(query)):
                expected = find(query, texts)
                ids, page = await self.find(query)
                self.assertEqual(ids, expected[:20] or find_nearest(query, texts))
                self.assertEqual(page.nearest, not expected and bool(ids))
                if conditions := rules.second_search(words(query)):
                    async with self.database.connection() as connection:
                        rows = await (await connection.execute(*store.find_nearest(conditions, [CHAT]))).fetchall()
                    self.assertEqual([number for _, number, *_ in rows], find_nearest(query, texts))

    async def test_sets_of_queries(self):
        for path in SETS:
            texts, queries = load_set(path)
            self.query("TRUNCATE messages CASCADE")
            await self.save(texts)
            with self.subTest(file=path.name):
                await self.compare(texts, [query["query"] for query in queries])

    async def test_random_queries(self):
        rng = random.Random(1)
        texts = {number: random_message(rng) for number in range(1, 151)}
        await self.save(texts)
        await self.compare(texts, [random_query(rng, rng.choice(list(texts.values()))) for _ in range(300)])

    def test_spelling_and_keys(self):
        [(spelling, keys, two)] = self.query("""
            SELECT search_text('GPT-4 和 Wi-Fi 在 B 站'), search_keys('用 vim 吧'), search_keys('a, 吧')
        """)
        self.assertEqual(spelling, "gpt4和wifi在b站")
        self.assertCountEqual(keys, ["用", "用v", "vi", "im", "m吧", "吧"])
        self.assertCountEqual(two, ["a,", "吧"])

    def test_random_texts_have_the_same_spelling_and_keys(self):
        rng = random.Random(2)
        texts = [random_message(rng) for _ in range(5000)]
        rows = self.query("""
            SELECT search_text(text), search_keys(text)
            FROM unnest(%s::text[]) WITH ORDINALITY AS texts (text, place) ORDER BY place
        """, texts)
        for text, (spelling, keys) in zip(texts, rows, strict=True):
            self.assertEqual(spelling, search_text(text), ascii(text))
            self.assertCountEqual(keys, search_keys(text), ascii(text))

    def test_random_patterns_match_the_same_messages(self):
        rng = random.Random(3)
        spellings, patterns = [], []
        for _ in range(3000):
            message = random_message(rng)
            query = words(random_query(rng, message))
            conditions = rules.divide_query(query)
            for pattern in {c.pattern for c in conditions} | {c.near for c in rules.second_search(query)}:
                spellings.append(search_text(message))
                patterns.append(pattern)
        rows = self.query("""
            SELECT spelling ~ pattern
            FROM unnest(%s::text[], %s::text[]) WITH ORDINALITY AS pairs (spelling, pattern, place) ORDER BY place
        """, spellings, patterns)
        matched = [bool(re.search(pattern, spelling)) for spelling, pattern in zip(spellings, patterns)]
        self.assertGreater(min(sum(matched), len(matched) - sum(matched)), 500)
        for spelling, pattern, (found,), expected in zip(spellings, patterns, rows, matched, strict=True):
            self.assertIs(found, expected, ascii((spelling, pattern)))
