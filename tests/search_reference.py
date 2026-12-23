"""The search of the history in plain Python, to compare PostgreSQL with.

search_text() and search_keys() are the SQL functions of the same name; the rest does what the queries of the store do.
"""

import json
from pathlib import Path
import re
import unicodedata

from whaleyeah.features.history.rules import first_search, second_search


SETS = sorted(Path(__file__).with_name("search_sets").glob("*.json"))
JOINED = re.compile(
    "(?<=[a-z])-(?=[a-z])"
    "|(?<=[a-z])[ _-](?=[0-9])|(?<=[0-9])[ _-](?=[a-z])"
    "|(?<=[0-9a-z]) (?=[^\u0001-\u007f])|(?<=[^\u0001-\u007f]) (?=[0-9a-z])"
)
# What PostgreSQL takes for blanks. Python's \s also has the separators U+001C to U+001F.
BLANK = re.compile("[\t-\r \u0085\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]")


def search_text(value: str) -> str:
    return JOINED.sub("", unicodedata.normalize("NFKC", value).casefold())


def search_keys(value: str) -> set[str]:
    text = search_text(value)
    pairs = {a + b for a, b in zip(text, text[1:])}
    return {key for key in pairs | {c for c in text if not "\u0001" <= c <= "\u007f"} if not BLANK.search(key)}


def words(query: str) -> list[str]:
    return [search_text(word) for word in query.split()]


def find(query: str, texts: dict[int, str]) -> list[int]:
    """The first search. A higher number is a newer message."""
    wanted = first_search(words(query))
    if wanted is None:
        return []
    return [
        number for number in sorted(texts, reverse=True)
        if search_keys(texts[number]).issuperset(wanted.keys)
        and all(re.search(pattern, search_text(texts[number])) for pattern in wanted.patterns)
    ]


def find_nearest(query: str, texts: dict[int, str]) -> list[int]:
    """The second search."""
    conditions = second_search(words(query))
    ranks = {}
    for number, text in texts.items():
        keys, spelling = search_keys(text), search_text(text)
        met = [condition for condition in conditions
               if any(keys.issuperset(wanted) for wanted in condition.keys) and re.search(condition.near, spelling)]
        if met:
            ranks[number] = len(met), sum(bool(re.search(condition.exact, spelling)) for condition in met)
    best = max(ranks.values(), default=None)
    return [number for number in sorted(ranks, reverse=True) if ranks[number] == best][:20]


def load_set(path: Path) -> tuple[dict[int, str], list[dict]]:
    """The messages by number, and the queries with what they have to find."""
    data = json.loads(path.read_text())
    return dict(enumerate(data["messages"], 1)), data["queries"]
