"""The rules of the search: what a message has to contain so that a query finds it.

A query is divided into conditions. The first search finds the messages that fulfil all of them. If there are none, the
second one looks for the messages that fulfil the most, and accepts one mistake in each condition.

A condition has a pattern, which decides, and lists of keys, by which the index of PostgreSQL finds the messages that
are worth a look: every message that the pattern accepts has all keys of at least one of these lists.

All words come in the spelling of the SQL function search_text(), in small letters and with GPT-4 as gpt4, and the
patterns are meant for messages in the same spelling. Keys are those of search_keys(): two neighbouring characters, or a
single one outside ASCII. The patterns mean the same in PostgreSQL and in Python.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from enum import Enum, auto
import re


LETTERS = "a-z\u00c0-\u052f"  # of words, in small letters: Latin, Greek and Cyrillic
LETTER = f"[{LETTERS}]"
LETTER_OR_DIGIT = f"[0-9{LETTERS}]"
PIECE = re.compile(
    # A word or number, with signs inside and the end of C++ and C#: gpt4, 3.14, node.js, foo_bar
    rf"(?P<word>{LETTER_OR_DIGIT}+(?:[!-/:-@\[-`{{-~]{{1,3}}{LETTER_OR_DIGIT}+)*(?:\+\+|\#)?)"
    rf"|(?P<chinese>(?:(?![0-9_{LETTERS}])\w)+)"  # and Japanese and Korean
)

# These two limit the second search to 16 patterns and some 300 lists of keys.
MOST_CONDITIONS = 8
LONGEST_WORD_WITH_A_MISTAKE = 20

type Keys = tuple[str, ...]


class Kind(Enum):
    WORD = auto()  # a word or a number
    CHINESE = auto()  # up to three characters, one of which may be a letter or digit, as in b站
    NEIGHBOURS = auto()  # a place in a longer Chinese text
    SIGNS = auto()  # an emoji, for example


@dataclass(frozen=True, slots=True)
class Condition:
    kind: Kind
    text: str  # the part of the query
    pattern: str
    keys: tuple[Keys, ...]


@dataclass(frozen=True, slots=True)
class FirstSearch:
    """A message is found if it has all keys and matches all patterns. The keys only make this faster."""

    keys: list[str]
    patterns: list[str]


@dataclass(frozen=True, slots=True)
class NearCondition:
    """A condition of the second search. It is fulfilled if `near` matches, and without a mistake if `exact` does too."""

    exact: str
    near: str
    keys: tuple[Keys, ...]  # of `near`


def first_search(words: Iterable[str]) -> FirstSearch | None:
    """Without any key there is no search, because PostgreSQL would have to read all messages."""
    conditions = divide_query(words)
    keys = {key for condition in conditions if len(condition.keys) == 1 for key in condition.keys[0]}
    return FirstSearch(sorted(keys), [condition.pattern for condition in conditions]) if keys else None


def second_search(words: Iterable[str]) -> list[NearCondition]:
    """The conditions that count: a single character says too little. A query with too many of them gets no answer."""
    conditions = [condition for condition in divide_query(words) if len(condition.text) > 1 and all(condition.keys)]
    if len(conditions) > MOST_CONDITIONS:
        return []
    return [NearCondition(condition.pattern, near.pattern, near.keys)
            for condition in conditions for near in [allow_a_mistake(condition)]]


# ---- What a query asks for

def divide_query(words: Iterable[str]) -> list[Condition]:
    """The conditions, each of them once, no matter how often the query repeats it."""
    conditions = []
    for word in words:
        pieces = divide_word(word)
        if not pieces:
            conditions.append(Condition(Kind.SIGNS, word, re.escape(word), (keys_of(word),)))
        for kind, piece in pieces:
            if kind is Kind.CHINESE and len(piece) > 3:
                conditions += divide_chinese(piece)
            else:
                conditions.append(Condition(kind, piece, bounded(piece), (keys_of(piece),)))
    return list(dict.fromkeys(conditions))


def divide_word(word: str) -> list[tuple[Kind, str]]:
    """Divide where Chinese meets letters or digits. A single letter or digit stays with the Chinese next to it.

    Other signs are left out, and also divide.
    """
    pieces: list[tuple[Kind, str]] = []
    end = None
    for match in PIECE.finditer(word):
        kind, piece = Kind.WORD if match["word"] else Kind.CHINESE, match[0]
        if pieces and match.start() == end:
            kind_before, before = pieces[-1]
            if (
                kind_before is kind is Kind.CHINESE
                or kind_before is Kind.CHINESE and len(piece) == 1
                or kind is Kind.CHINESE and len(before) == 1
            ):
                pieces.pop()
                kind, piece = Kind.CHINESE, before + piece
        pieces.append((kind, piece))
        end = match.end()
    return pieces


def divide_chinese(piece: str) -> list[Condition]:
    """From four characters on, it is enough if each one occurs next to one of its neighbours.

    For the first and the last character that is one certain pair, which includes the second and the last but one. Every
    other character has two pairs, and one of them has to occur.
    """
    first, *inner, last = pairs(piece)
    places = [(first,), (last,), *zip(inner, inner[1:])]
    return [Condition(Kind.NEIGHBOURS, "".join(place), "|".join(map(bounded, place)), tuple((pair,) for pair in place))
            for place in places]


def bounded(piece: str) -> str:
    """The pattern for a piece as it is.

    A number is found only as a whole, and one or two letters only as a whole word. After a number, though, the word may
    go on: 16g is also found in 16GB.
    """
    before = after = ""
    if re.prefixmatch("[0-9]", piece):
        before = "(?<![0-9])"
    elif re.prefixmatch(f"{LETTER}{{1,2}}(?!{LETTER})", piece):
        before = f"(?<!{LETTER})"
    if re.search("[0-9]$", piece):
        after = "(?![0-9])"
    elif re.search(f"(?<!{LETTER_OR_DIGIT}){LETTER}{{1,2}}$", piece):
        after = f"(?!{LETTER})"
    return before + re.escape(piece) + after


# ---- One mistake

def allow_a_mistake(condition: Condition) -> Condition:
    """The same condition, but it also accepts one mistake, if enough of it is left."""
    match condition.kind:
        case Kind.WORD:
            pattern, keys = misspelled_word(condition.text)
        case Kind.CHINESE:
            pattern, keys = misspelled_chinese(condition.text)
        case _:
            return condition
    if not keys:
        return condition
    return replace(condition, pattern=f"{condition.pattern}|{pattern}", keys=without_supersets([*condition.keys, *keys]))


def misspelled_chinese(piece: str) -> tuple[str, list[Keys]]:
    """Two characters have to be right, so letters and digits, which are no keys of their own, allow no mistake."""
    if all(map(is_key, piece)):
        match [re.escape(character) for character in piece]:
            case [a, b]:  # one or two characters between them
                return rf"{a}[^\n]{{1,2}}{b}", [tuple(piece)]
            case [a, b, c]:  # one of them is wrong or missing
                return rf"{a}{b}|{b}{c}|{a}[^\n]?{c}", [(piece[:2],), (piece[1:],), (piece[0], piece[2])]
    return "", []


def misspelled_word(word: str) -> tuple[str, list[Keys]]:
    """Four letters have to be right, and so do the first character, all digits and all signs.

    A word with a mistake is found only at the start of a word. A letter that is missing at the very end needs nothing
    here, because the word as it is already finds the beginning of a longer one.
    """
    letters = len(re.findall(LETTER, word))
    if letters < 4 or len(word) > LONGEST_WORD_WITH_A_MISTAKE:
        return "", []

    ways: list[tuple[str, Keys]] = []
    for index in range(1, len(word)):
        head, character, tail = word[:index], word[index], word[index + 1:]
        is_letter = bool(re.prefixmatch(LETTER, character))
        if is_letter and letters > 4:  # it is wrong, or one too many
            ways.append((f"{re.escape(head)}{LETTER}?{re.escape(tail)}", pairs(head, tail)))
        if is_letter or re.search(f"{LETTER}$", head):  # a letter is missing before it
            ways.append((f"{re.escape(head)}{LETTER}{re.escape(character + tail)}", pairs(head, character + tail)))
        if is_letter and re.prefixmatch(LETTER, tail) and tail[0] != character:  # it is swapped with the next one
            swapped = head + tail[0] + character + tail[1:]
            ways.append((re.escape(swapped), pairs(swapped)))

    ways = [(pattern, keys) for pattern, keys in ways if keys]
    before = "(?<![0-9])" if re.prefixmatch("[0-9]", word) else f"(?<!{LETTER})"
    after = "(?![0-9])" if re.search("[0-9]$", word) else ""
    return f"{before}(?:{'|'.join(pattern for pattern, _ in ways)}){after}", [keys for _, keys in ways]


# ---- Keys

def is_key(characters: str) -> bool:
    return not re.search("\\s|^[\u0001-\u007f]$", characters)


def pairs(*texts: str) -> Keys:
    """All neighbours. The spelling of some characters contains a blank, such as the macron in kaomoji."""
    return tuple(a + b for text in texts for a, b in zip(text, text[1:]) if is_key(a + b))


def keys_of(text: str) -> Keys:
    """The keys that every message with this text has. A single character is only needed if it has no neighbour."""
    return pairs(text) if len(text) > 1 else tuple(filter(is_key, text))


def without_supersets(lists: Sequence[Keys]) -> tuple[Keys, ...]:
    """Leave out the lists that contain all keys of another one, because each list is a search in the index."""
    unique = dict.fromkeys(map(frozenset, lists))
    return tuple(tuple(sorted(keys)) for keys in unique if not any(other < keys for other in unique))
