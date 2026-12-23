"""Check that the bot does not start with the address of MongoDB. The other tests of the status need PostgreSQL."""

import unittest

from whaleyeah.storage.status import NotReady, check_address


class AddressTests(unittest.TestCase):
    def test_address_of_mongodb_is_refused_without_showing_it(self):
        for address in ("mongodb://bot:hunter2@db/history", "mongodb+srv://bot:hunter2@db.example.com"):
            with self.subTest(address), self.assertRaisesRegex(NotReady, "still names MongoDB.*legacy.history") as caught:
                check_address(address)
            self.assertNotIn("hunter2", str(caught.exception))
        for address in ("postgresql://whaleyeah@whaleyeah-postgres/whaleyeah", "host=mongodb"):
            check_address(address)
