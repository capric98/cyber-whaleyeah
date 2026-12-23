"""Records the messages of the group, lets its administrators search them, and quotes the message that they pick."""

import asyncio
import logging

import jieba

from ...config import FeatureSettings
from ...feature import Feature, Services
from .portal import create_portal
from .recorder import create_recorder
from .search import create_search


class Settings(FeatureSettings):
    pass


async def create(settings: Settings, services: Services) -> Feature:
    jieba.setLogLevel(logging.INFO)
    await asyncio.to_thread(jieba.initialize)  # loads the dictionary, which otherwise delays the first message
    return Feature(
        handlers=(create_portal(services), create_search(services.administrators)),
        observers=(create_recorder(services.commands),),
    )
