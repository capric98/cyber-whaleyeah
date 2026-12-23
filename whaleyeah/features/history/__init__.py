"""Records the messages of the configured chats, lets their administrators search them, and quotes the one that they pick."""

from ...config import FeatureSettings
from ...feature import Feature, Services
from .portal import create_portal
from .recorder import create_recorder
from .search import create_search
from .store import HistoryStore


class Settings(FeatureSettings):
    chats: tuple[int, ...]


async def create(settings: Settings, services: Services) -> Feature:
    store = HistoryStore(services.database)
    return Feature(
        handlers=(create_portal(services, settings.chats), create_search(store, settings.chats, services.administrators)),
        observers=(create_recorder(store, settings.chats, services.commands),),
    )
