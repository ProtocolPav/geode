import asyncio
from datetime import datetime, timedelta

from src.handlers.loop import LoopHandler
from src.models.messages import DiscordMessage, Message
from src.operations.activity import ActivityTracker
from src.operations.runner import OperationRunner
from src.operations.steps import server_life
from src.server import BedrockServer
from src.updates import UpdateManager
from src.handlers.config import ConfigHandler

from sanic.log import logger, Colors

EMPTY_CHECK_INTERVAL = 300  # seconds between checks for an empty server
EMPTY_UPDATE_AFTER = timedelta(minutes=20)  # how long the server must be empty before updating


class Geode:
    config: ConfigHandler = ConfigHandler()
    looper: LoopHandler = LoopHandler()
    server: BedrockServer

    def __init__(self, server: BedrockServer | None = None, operations: OperationRunner | None = None,
                 activity: ActivityTracker | None = None):
        self.version = 'v1.0'
        self.start_time = datetime.now()

        asyncio.create_task(self.looper.start_looper(self), name='Looper')

        logger.info(f'Running Geode {Colors.PURPLE}{self.version}{Colors.END}')
        self.server = server or BedrockServer()
        self.updates = UpdateManager(self)
        self.activity = activity or ActivityTracker(self.server)  # Who is online, from Nexuscore
        self.activity.start()
        self.operations = operations or OperationRunner(self.server, self.updates, activity=self.activity)

        if self.config.get('updates', {}).get('auto_update_if_empty', False):
            self.looper.add_loop(Geode.update_if_empty_loop, 'Update If Empty Loop', EMPTY_CHECK_INTERVAL, 120)

    async def schedule_message(self, message: Message):
        async def send(geode: Geode):
            geode.server.emit(f'broadcast.{message.type}', message.content)

        message_id = f"{message.content[:40].strip()}... ({message.interval_seconds} seconds) ({message.repetitions} reps)"
        self.looper.add_loop(send, f'Message {message_id}', message.interval_seconds, repetitions=message.repetitions)

    async def relay_discord_message(self, message: DiscordMessage):
        if self.server.running:
            self.server.emit(f'broadcast.discord', sender=message.sender, content=message.content)

    async def start_server(self):
        """
        Queue the server's start when Geode starts, without waiting for it, so the API comes up meanwhile. With
        updates.auto_update_on_start, a pending update is queued first, through the update flow (backup first, roll
        back on failure); the start then finds the server running. A start that fails is a failed operation (logged
        and relayed), not an exception. Backups whose upload was interrupted are uploaded again.
        """
        if self.config.get('updates', {}).get('auto_update_on_start', True):
            try:
                if await self.updates.available_update():
                    self.operations.submit('update', 'Geode start')
            except Exception as e:
                logger.error(f'Could not check for updates on start: {e}')

        if not self.server.running:
            self.operations.submit('start', 'Geode start')

        self.operations.retry_pending_uploads()

    async def preempt(self):
        """
        The VM is about to go away (about 30 seconds). Cancel queued and running operations (at most 5s; a save hold
        is resumed), tell Discord and kick players (at most 5s each), then stop the server, killing it if it has not
        exited within 15s (operations.limits). Returns with the server stopped, whatever state it was in. Interrupted uploads are retried
        after the next start.
        """
        await self.operations.cancel_all()
        await self.server.announce_preemption()
        if await server_life.stop_urgently(self.server, self.operations.limits.preempt_stop):
            logger.warning('The server did not stop in time for the preemption and was killed')

    async def update_if_empty_loop(self):
        """
        Applies an available update once nobody has been online for EMPTY_UPDATE_AFTER, as the activity tracker sees.
        """
        empty_since = self.activity.empty_since
        if self.server.status != 'started' or empty_since is None:
            return
        if datetime.now() - empty_since < EMPTY_UPDATE_AFTER or self.operations.find('update'):
            return

        update = await self.updates.available_update()
        if update:
            logger.info(f'Server has been empty since {empty_since:%H:%M}. Updating {Colors.YELLOW}{update}{Colors.END}')
            self.operations.submit('update', 'server empty')

    @looper.loop('Backup Loop', 3600, 60)
    async def backup_loop(self):
        if self.server.status == 'started':
            self.operations.submit('backup', 'schedule')

    # Temporary change - map Updates to happen every 2.5 hours
    @looper.loop('Map Render Loop', 3600*2.5)
    async def map_render_loop(self):
        if self.server.status == 'started':
            self.operations.submit('map_render', 'schedule')
