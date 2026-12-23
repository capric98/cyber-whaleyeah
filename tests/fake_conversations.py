"""Conversations in memory instead of PostgreSQL. The tests of the AI commands in integration/ show that both do the same."""

import json


class FakeConversations:
    def __init__(self, stored, database, *, commands, service, size):
        self.stored = stored  # by chat and message id, from old to new; all bots of a test share it, as they do a database
        self.commands, self.service, self.size = commands, service, size

    async def load(self, chat_id, message_id):
        command, service, turns = self.stored.get((chat_id, message_id), (None, None, None))
        return json.loads(turns) if self.size > 0 and command in self.commands and service == self.service else None

    async def save(self, chat_id, message_id, turns):
        self.stored.pop((chat_id, message_id), None)
        self.stored[chat_id, message_id] = self.commands[0], self.service, json.dumps(turns)
        own = [place for place, (command, _, _) in self.stored.items() if command in self.commands]
        for place in own[:len(own) - max(self.size, 0)]:
            del self.stored[place]
