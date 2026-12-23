"""Check how the bot prepares MongoDB when it starts."""

import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch

from fake_server import start_server
from whaleyeah.database import init_database, mob


DATABASE = {"uri": "mongodb://127.0.0.1", "db_name": "whaleyeah", "IWAKU_GROUP_ID": -1001145141919}


class DatabaseStartTests(unittest.TestCase):
    def start(self, database):
        """Return the keys of the indexes that the bot creates in the history."""
        history = Mock(create_index=AsyncMock())
        client = Mock()
        client.get_database("whaleyeah").get_collection = {"history": history, "tokens": Mock()}.__getitem__
        started = Mock()

        def run(application, **kwargs):
            # What python-telegram-bot does before it asks Telegram for updates.
            asyncio.run(application.post_init(application))
            started()

        with patch.dict(mob.__dict__), patch("whaleyeah.database.AsyncIOMotorClient", return_value=client):
            start_server(run, init_database=init_database, database=database)
        started.assert_called_once()
        return [call.args[0] for call in history.create_index.await_args_list]

    def test_words_are_indexed(self):
        self.assertEqual(self.start(DATABASE), ["tokens"])

    def test_former_option_use_text_search_is_ignored(self):
        for value in [True, False]:
            with self.subTest(value=value):
                self.assertEqual(self.start({**DATABASE, "use_text_search": value}), ["tokens"])


if __name__ == "__main__":
    unittest.main()
