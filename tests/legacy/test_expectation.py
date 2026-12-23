"""Check which versions the check itself expects, against the rules written down in the simplest way."""

import math
import random
import unittest

from whaleyeah.legacy.history.evidence import Seen
from whaleyeah.legacy.history.expectation import Expectation, State, digest


def version(text, *, edited=-math.inf, revision=None, name="Name", kind="text", message_id=1, chat=-1):
    recorded = revision is not None
    return Seen(
        chat=chat, id=message_id, edited=edited, recorded=recorded, revision=revision or 0, sent=5.5, sender=43, name=name, kind=kind,
        text=text, original=f"original of {text}" if recorded else None,
    )


class ExpectationTests(unittest.TestCase):
    def expect(self, *exported, recorded=()):
        expectation = Expectation()
        for seen in exported:
            expectation.add_exported(seen)
        for seen in recorded:
            expectation.add_recorded(seen, recent=False)
        return expectation

    def test_every_field(self):
        for kind in ("text", "animation", "document", "photo"):
            [(message_id, wanted)] = self.expect(recorded=[version("a", edited=7.0, revision=2**40, kind=kind, message_id=-(2**40))])
            self.assertEqual(message_id, -(2**40))
            self.assertEqual(wanted.state, State(
                7.0, True, 2**40, 5.5, 43, kind, digest("Name"), digest("a"), 7.0, 2**40, digest("original of a"),
            ))
        [(_, wanted)] = self.expect(version("a"))
        self.assertEqual(wanted, (State(-math.inf, False, 0, 5.5, 43, "text", digest("Name"), digest("a"), -math.inf, -1, b""), True, False, False))

    def test_random_versions(self):
        """The best of all versions gives the row, and the best recorded one the name and the original."""
        source = random.Random(5)
        for number in range(3000):
            edits = [-math.inf, 1.0, 2.0]
            exported = [version(f"export {n}", edited=source.choice(edits), name="Now") for n in range(source.randrange(3))]
            recorded = [version(f"document {n}", edited=source.choice(edits), revision=source.randrange(3), name=f"Name {n}")
                        for n in range(source.randrange(4))]
            if not exported and not recorded:
                continue
            [(_, wanted)] = self.expect(*exported, recorded=recorded)
            # max() returns the first of several, and of two exported ones the first stays, but of two documents the later one.
            best = max([*reversed(recorded), *exported], key=lambda seen: (seen.edited, seen.recorded, seen.revision))
            [original] = [max(reversed(recorded), key=lambda seen: (seen.edited, seen.revision))] if recorded else [None]
            with self.subTest(number):
                self.assertEqual((wanted.state.text, wanted.state.edited), (digest(best.text), best.edited))
                self.assertEqual(wanted.state.name, digest((original or best).name))
                self.assertEqual(wanted.state.original, digest(original.original) if original else b"")
                self.assertEqual(wanted.exported, bool(exported))

    def test_left_out_and_recent(self):
        expectation = Expectation()
        expectation.add_left_out(-1, 1)
        expectation.add_exported(version("a", message_id=2))
        expectation.add_left_out(-1, 2)
        self.assertEqual([expectation.is_in_the_export(-1, number) for number in (1, 2, 3)], [True, True, False])
        self.assertFalse(expectation.is_in_the_export(-2, 1))
        expectation.add_recorded(version("b", revision=2), recent=True)
        expectation.add_recorded(version("c", revision=1), recent=False)
        expectation.add_recorded(version("d", revision=1, message_id=2), recent=False)
        expectation.add_recorded(version("e", revision=1, message_id=4), recent=False)
        self.assertEqual({message_id: wanted[1:] for message_id, wanted in expectation}, {
            1: (False, True, True), 2: (True, False, False), 4: (False, False, False),
        })
        self.assertEqual([expectation.is_in_the_export(-1, number) for number in (1, 2, 4)], [True, True, False])
        self.assertIsNone(expectation.pop(-1, 3))
        self.assertIsNone(expectation.pop(-2, 1))
        self.assertEqual(expectation.pop(-1, 1).state.text, digest("b"))
        self.assertIsNone(expectation.pop(-1, 1))
        self.assertEqual([message_id for message_id, _ in expectation], [2, 4])
