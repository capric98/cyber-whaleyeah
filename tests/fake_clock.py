"""An event loop on which waiting takes no real time, for tests that compare times."""

import asyncio
import selectors


class _Clock(selectors.DefaultSelector):
    """Where an event loop would wait for its next timer, set the time forward to it."""

    # Each turn of the loop takes this long, so that code which never waits cannot stop the time.
    TURN = 0.00001

    now = 1000.0

    def select(self, timeout=None):
        if timeout is None:
            return super().select()
        events = super().select(0)
        self.now += self.TURN if events or timeout <= 0 else timeout
        return events


class InstantLoop(asyncio.SelectorEventLoop):
    """Time stands still while a callback runs, and jumps to the next timer once everything waits.

    On a real clock, a busy computer may interrupt a test anywhere: between the moment from which the code keeps a
    distance and the one that the test records (12 ms were seen), or for longer than a short limit. Here, both are
    the same moment, so tests need no tolerance and notice each wait that is too short. It is not for tests that wait
    for threads or the network, whose time would not count.

    Use it as the ``loop_factory`` of an ``IsolatedAsyncioTestCase``.
    """

    def __init__(self):
        self._clock = _Clock()
        super().__init__(self._clock)

    def time(self):
        return self._clock.now

    def stall(self, seconds):
        """Let time pass while nothing else can run, as if a callback had blocked the loop."""
        self._clock.now += seconds
