"""Ask every AI service once, in a process that has not done so before. Started by test_ai_chat.py."""

import sys

from pydantic import BaseModel

from fake_ai import AITestCase
from fake_telegram import PRIVATE_CHAT


def loaded():
    """Return the names of all modules, and of all types that Pydantic has built, which some do only when they are used."""
    models, found = [BaseModel], set(sys.modules)
    for model in models:
        models += model.__subclasses__()
        if model.__pydantic_complete__:
            found.add(repr(model))
    return found


class FirstPrompt(AITestCase):
    def setUp(self):
        super().setUp()
        self.services = {"gemini": self.services["gemini"]}

    async def test_everything_is_loaded_before(self):
        await self.start()
        before = loaded()
        for name in self.services:
            self.assertEqual(await self.ask(f"/{name} hi", chat=PRIVATE_CHAT), ["Hello world"])
            self.assertNotIn(0, [draft["draft_id"] for draft in self.telegram.sent("sendRichMessageDraft")])
        # A few small modules do no harm. Without preparation there are hundreds.
        self.assertLess(len(new := loaded() - before), 20, sorted(new))
