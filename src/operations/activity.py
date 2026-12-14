import asyncio
from datetime import datetime
from typing import TYPE_CHECKING, Callable

from sanic.log import logger

if TYPE_CHECKING:
    from src.server import BedrockServer

POLL_INTERVAL = 60  # seconds between checks of who is online


class ActivityTracker:
    """
    The one place that knows whether anyone is playing: who is online now, since when the server has been empty, and
    whether the world may have changed since a given time. Polls Nexuscore's online members while the server runs
    (later the #81 telemetry plugin). If Nexuscore cannot be reached, the world counts as changed: a backup or render
    too many is better than one missed.

    Emits players.joined_empty_server and players.server_became_empty through the server's events.
    """

    def __init__(self, server: 'BedrockServer', poll_interval: float = POLL_INTERVAL,
                 clock: Callable[[], datetime] = datetime.now):
        self.server = server
        self.poll_interval = poll_interval
        self.clock = clock
        self.online: int | None = None  # None while the server is not started or Nexuscore is unreachable
        self.empty_since: datetime | None = None
        self.reachable = True
        # The last time anyone may have changed the world. Unknown before the first check, so it starts now:
        # anything older counts as changed.
        self.last_active: datetime = clock()
        self._task: asyncio.Task | None = None

    def start(self):
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name='Activity Tracker')

    async def _run(self):
        while True:
            try:
                await self.check()
            except Exception as e:
                logger.error(f'Activity check failed: {e}')
            await asyncio.sleep(self.poll_interval)

    def world_changed(self):
        """The world was changed without anyone playing (a restore or update): older snapshots are out of date."""
        self.last_active = self.clock()

    def changed_since(self, moment: datetime) -> bool:
        """Whether anyone may have played since moment."""
        return self.last_active >= moment

    async def check(self):
        now = self.clock()
        if self.server.status != 'started':
            self.online = None
            self.empty_since = None
            return

        try:
            count = len(await self.server.online_players())
            self.reachable = True
        except Exception as e:
            if self.reachable:
                logger.warning(f'Cannot reach Nexuscore to see who is online ({e}); counting the world as changed')
            self.reachable = False
            self.online = None
            self.empty_since = None
            self.last_active = now
            return

        previous = self.online
        if count:
            self.last_active = now
            self.empty_since = None
            if previous == 0:
                self.server.emit('players.joined_empty_server', count)
        else:
            if previous:  # Someone was online at the last check
                self.last_active = now
                self.server.emit('players.server_became_empty')
            if self.empty_since is None:
                self.empty_since = now
        self.online = count

    def describe(self) -> dict:
        return {
            'online': self.online,
            'empty_since': self.empty_since,
            'last_active': self.last_active,
            'nexuscore_reachable': self.reachable,
        }
