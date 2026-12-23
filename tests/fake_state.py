"""What features keep across restarts, in memory instead of PostgreSQL."""

from collections import defaultdict
from contextlib import contextmanager
import json

from psycopg import OperationalError

from whaleyeah.storage.state import State


class FakeTable:
    """Takes the place of the table. The tests in integration/ show that both do the same."""

    def __init__(self):
        self.values = defaultdict(dict)  # by feature, the JSON of each value by its key
        self.used = []  # "read" or "write" for every time
        self.refused = ()

    def use(self, how):
        self.used.append(how)
        if how in self.refused:
            raise OperationalError("no connection")

    @contextmanager
    def refusing(self, *refused):
        """Let these fail while the block runs."""
        self.refused = refused
        try:
            yield
        finally:
            self.refused = ()


class FakeState(State):
    """Only what would be SQL is replaced."""

    def __init__(self, table, feature):
        super().__init__(None, feature)
        self._table = table

    async def _read(self):
        self._table.use("read")
        return {key: json.loads(value) for key, value in self._table.values[self._feature].items()}

    async def _write(self, values):
        self._table.use("write")
        for key, value in values.items():
            if value is None:
                self._table.values[self._feature].pop(key, None)
            else:
                self._table.values[self._feature][key] = json.dumps(value)
