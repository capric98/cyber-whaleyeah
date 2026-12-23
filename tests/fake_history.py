"""The history in memory instead of PostgreSQL. The tests of the bot in integration/ show that both do the same."""

from dataclasses import astuple, replace
from datetime import UTC, datetime

from search_reference import find, find_nearest
from whaleyeah.features.history.store import MOST_COUNTED, PAGE, Message, Page, Position, clean


def rank(version):
    return version.edited_at or datetime.min.replace(tzinfo=UTC), version.recorded, version.revision


class FakeStore:
    def __init__(self):
        self.versions = {}

    async def save(self, versions):
        for version in versions:
            key = version.chat_id, version.message_id
            if key not in self.versions or rank(version) > rank(self.versions[key]):
                self.versions[key] = replace(version, sender_name=clean(version.sender_name), text=clean(version.text))

    async def search(self, chats, query, after=None):
        versions = {  # by their place in the results
            (version.sent_at, version.chat_id, version.message_id): version
            for version in self.versions.values() if version.chat_id in chats
        }
        texts = {place: version.text for place, version in versions.items()}
        places = find(query, texts)
        total, nearest = min(len(places), MOST_COUNTED), False
        if after:
            places, total = [place for place in places if place < astuple(after)], None
        elif not places:
            places = find_nearest(query, texts)
            total, nearest = len(places), bool(places)
        messages = [
            Message(
                chat_id=version.chat_id, message_id=version.message_id, sender_name=version.sender_name,
                sent_at=version.sent_at, kind=version.kind, text=version.text,
            )
            for version in [versions[place] for place in places[:PAGE]]
        ]
        following = None
        if len(messages) == PAGE and not nearest:
            sent_at, chat_id, message_id = places[PAGE - 1]
            following = Position(sent_at=sent_at, chat_id=chat_id, message_id=message_id)
        return Page(messages=messages, total=total, nearest=nearest, next=following)
