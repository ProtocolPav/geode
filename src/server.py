import asyncio.subprocess
import asyncio
import os
import platform
import re
import signal
import time
from datetime import datetime

import demoji
import httpx
from jproperties import Properties
from sanic import InternalServerError
from src.api_client import ManagedAPIClient
from typing_extensions import Literal

from src import installation
from src.extensions import ExtensionManager
from src.models.settings import server_settings
from src.runtimes import ServerRuntime, get_runtime

from sanic.log import logger, Colors

from src.handlers.backup import BackupHandler
from src.handlers.relay import RelayHandler
from src.handlers.config import ConfigHandler
from src.parsing import default_parsers, parse_line

from pyventus.events import EventLinker, AsyncIOEventEmitter

from nexuscore.api.guilds import get_online_members_v1_guilds_me_online_get, create_connection_v1_guilds_me_connection_post
from nexuscore.models import ConnectionIn, ConnectionInType, OnlineMember

class BedrockServer:
    __process: asyncio.subprocess.Process | None
    _stopping: bool = False
    last_backup: str | None = None  # Path of the last successful backup, as RestorationHandler takes it
    __tasks: list[asyncio.Task]
    __event_emitter = AsyncIOEventEmitter()
    config: ConfigHandler = ConfigHandler()
    api: ManagedAPIClient = ManagedAPIClient()
    events: EventLinker = EventLinker
    status: Literal['stopped', 'started', 'backup', 'map_update'] = 'stopped'
    runtime: ServerRuntime
    properties: dict[str, str]
    start_time: datetime | None = None
    started_at: float | None = None  # time.monotonic() when the server last reported started
    STARTUP_LOG_AFTER_START = 60  # Seconds of output kept after "started": plugins are enabled just after it
    STARTUP_LOG_MAX = 20000

    def __init__(self, runtime: ServerRuntime | None = None, extensions: ExtensionManager | None = None):
        if platform.system().lower() != 'linux' or platform.machine().lower() != 'x86_64':
            raise OSError('Geode only supports x86_64 Debian-based Linux distributions, we advise you to run Geode via Docker.')

        self.runtime = runtime or get_runtime(self.config)
        self.extensions = extensions or ExtensionManager(server_settings(self.config).extensions, self.runtime)
        self.__process = None
        self.startup_log: list[str] = []

        self.parsers = default_parsers()

    async def send_command(self, command: str, sleep: int = 0):
        """
        Send a Minecraft command to the server.

        The server reads one command per line, so line breaks in the command become spaces.

        :param command: The command to send
        :param sleep: (Optional) The number of seconds to sleep after the command is sent
        """
        command = re.sub(r'[\r\n]+', ' ', command)
        logger.debug(f'{Colors.GREY}Running Command {Colors.BLUE}{command}{Colors.END}')
        self.__process.stdin.write(f'{command}\n'.encode())
        await self.__process.stdin.drain()
        await asyncio.sleep(sleep)

    async def __server_output(self):
        """
        Processes the Minecraft BDS output and fires any events
        """
        while True:
            raw = await self.__process.stdout.readline()
            if not raw:  # EOF: the process has exited, __watch_exit handles it
                break

            line = self.runtime.message(raw.decode(errors='replace').rstrip())

            self.__record_startup(line)

            parsed = parse_line(self.parsers, line, self.status)
            if parsed and parsed.name == 'server.start':
                self.started_at = time.monotonic()
            if parsed:
                self.emit(parsed.name, line, *parsed.args)

            if not parsed and line: # Check that a line exists so it wont print empty lines
                logger.info(line)
            elif parsed and parsed.propagate:
                logger.info(f'{Colors.YELLOW}{line}{Colors.END}')

    def __record_startup(self, line: str):
        """Keep the output from the process start until shortly after "started", for the extension load check."""
        if len(self.startup_log) >= self.STARTUP_LOG_MAX:
            return
        if self.started_at is None or time.monotonic() - self.started_at < self.STARTUP_LOG_AFTER_START:
            self.startup_log.append(line)

    def startup_log_complete(self) -> bool:
        return self.started_at is not None and time.monotonic() - self.started_at >= self.STARTUP_LOG_AFTER_START

    async def __watch_exit(self):
        """
        Waits for the server process to exit. A non-zero exit that Geode did not ask for is a crash.
        Exit codes work the same for every runtime, unlike crash messages in the log.
        """
        exit_code = await self.__process.wait()

        if exit_code != 0 and not self._stopping:
            logger.error(f'Server process exited unexpectedly with code {exit_code}')
            self.emit('server.crash', exit_code)
        else:
            logger.info(f'Server process exited with code {exit_code}')
            self.emit('server.stop', exit_code)

    async def start(self):
        """
        Start the server. The runtime installs it if missing and applies the pins first; it never upgrades
        on its own (see UpdateManager).
        """
        if not self.__process or self.__process.returncode is not None and self.status == 'stopped':
            await self.runtime.prepare()
            await self.extensions.prepare()
            await installation.ensure_unmined()

            prop_file = Properties()
            with open(self.runtime.server_dir / 'server.properties', 'rb') as file:
                prop_file.load(file)
            self.properties = prop_file.properties
            for prop, val in self.properties.items():
                logger.debug(f'{Colors.GREY}{prop}{Colors.END} = {val}')

            self._stopping = False
            self.startup_log = []
            self.started_at = None
            # Own process group, so kill() also reaches anything the runtime spawns (e.g. Endstone's bedrock_server).
            # stderr goes into stdout so an unread pipe can never fill up and block the server.
            self.__process = await asyncio.subprocess.create_subprocess_exec(
                *self.runtime.command(),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                limit= 1024 * 512,
                cwd=self.runtime.server_dir,
                env=self.runtime.env(),
                start_new_session=True)
            logger.debug(f'Created {self.runtime.name} server process with PID {self.__process.pid}')

            self.start_time = datetime.now()

            self.__tasks = [
                asyncio.create_task(self.__server_output(), name=f"Bedrock Server Output"),
                asyncio.create_task(self.__watch_exit(), name=f"Bedrock Server Exit Watcher"),
            ]
        elif self.__process and self.__process.returncode is None:
            raise InternalServerError('Cannot start the server because it is already running')
        elif self.status != 'stopped':
            raise InternalServerError(f'Cannot start the server. Required Status: stopped. Current status: {self.status}')

    async def stop(self):
        if self.__process and self.__process.returncode is None and self.status == 'started':
            self._stopping = True
            await self.send_command('save resume')
            await self.send_command('stop')
        elif not self.__process or self.__process.returncode is not None:
            raise InternalServerError('Cannot stop the server because it is not running')
        elif self.status != 'started':
            raise InternalServerError(f'Cannot stop the server. Required Status: started. Current status: {self.status}')

    async def kill(self):
        if not self.running:
            raise InternalServerError('Cannot kill the server because it is not running')

        self._stopping = True
        try:
            os.killpg(self.__process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

        await self.__process.wait()
        self.status = 'stopped'

    @property
    def version(self) -> str:
        return self.runtime.version() or 'unknown'

    @property
    def running(self) -> bool:
        return self.__process is not None and self.__process.returncode is None

    async def online_players(self) -> list[OnlineMember]:
        """
        The players Nexuscore considers online. Amethyst reports joins and leaves to Nexuscore,
        so this is the source of truth for who is on the server.
        """
        return await get_online_members_v1_guilds_me_online_get.asyncio(client=await self.api.get()) or []

    async def disconnect_all(self):
        sent_successfully = False
        while not sent_successfully:
            try:
                online = await self.online_players()

                logger.info(f"Disconnecting all Online Players: {len(online)}")
                for user in online:
                    await create_connection_v1_guilds_me_connection_post.asyncio(
                        client=await self.api.get(),
                        body=ConnectionIn(thorny_id=user.thorny_id, type_=ConnectionInType.DISCONNECT)
                    )
                sent_successfully = True

            except httpx.TimeoutException:
                logger.debug(f"TimeoutException raised while disconnecting all. Retrying in 30 seconds.")
                await asyncio.sleep(30)

    def emit(self, event_name: str, *args, **kwargs):
        self.__event_emitter.emit(event_name, self, *args, **kwargs)

    @events.on('server.start')
    async def on_server_start(self, line: str):
        """
        When the server has started and is ready for playing.

        :param line: The console log line where the event occurs
        """
        self.status = 'started'

        await RelayHandler.relay_start(await self.api.get(), self.version)
        await self.disconnect_all()

    @events.on('server.stop')
    async def on_server_stop(self, exit_code: int):
        """
        When the server process has exited.

        :param exit_code: The exit code of the server process
        """
        self.status = 'stopped'

        await RelayHandler.relay_stop(await self.api.get())
        await self.disconnect_all()

    @events.on('server.crash')
    async def on_server_crash(self, exit_code: int):
        """
        When the server process exited with a non-zero code that Geode did not ask for.

        :param exit_code: The exit code of the server process
        """
        await self.on_server_stop(exit_code)

        await RelayHandler.relay_crash(await self.api.get())

    @events.on('backup.hold')
    async def on_backup_hold(self, line: str):
        await self.send_command('save query')

    @events.on('backup.query')
    async def on_backup_query(self, line: str, *file_list: tuple):
        backup_handler = BackupHandler(file_list, self.properties['level-name'])

        try:
            if self.status == 'map_update':
                self.emit('broadcast.announcement', f'A Map Update is in progress. Expect reduced server performance.')
                await backup_handler.map_update()
                self.emit('broadcast.message', f'Map Update complete!')
            elif self.status == 'backup':
                self.last_backup = await backup_handler.backup()
        finally:
            await self.send_command('save resume')

    @events.on('backup.error')
    async def on_backup_error(self, line: str):
        await self.send_command('save query')

    @events.on('backup.resume')
    async def on_backup_resume(self, line: str):
        self.status = 'started'

    @events.on('preemption')
    async def on_preemption(self):
        await RelayHandler.relay_preemption(await self.api.get())

        try:
            for player in await self.online_players():
                await self.send_command(f'kick "{player.whitelist}" by §l§uGeode§r due to server preemption')
        except Exception as e:
            logger.error(f'Could not kick online players before preemption: {e}')

        await self.stop()

    @events.on('broadcast.message')
    async def on_broadcast_message(self, content: str):
        processed_message = demoji.replace_with_desc(content)
        processed_message = processed_message.translate(str.maketrans({'’': "\'",
                                                                       '“': '\"',
                                                                       '”': '\"',
                                                                       '‘': "\'"}))

        header = " "
        await self.send_command(f'tellraw @a {{"rawtext": [{{"text": "{header}{processed_message}"}}]}}')

        if await self.online_players():
            await RelayHandler.relay_message(await self.api.get(), content)

    @events.on('broadcast.announcement')
    async def on_broadcast_announcement(self, content: str):
        await self.send_command('execute at @a run playsound random.toast @p ~ ~3 ~ 100 0.2')
        self.emit('broadcast.message', content)

    @events.on('broadcast.discord')
    async def on_broadcast_discord(self, sender: str, content: str):
        processed_message = demoji.replace_with_desc(content)
        processed_message = processed_message.translate(str.maketrans({'’': "\'",
                                                                       '“': '\"',
                                                                       '”': '\"',
                                                                       '‘': "\'"}))

        await self.send_command(f'tellraw @a {{"rawtext": [{{"text": " §7{sender}:§r {processed_message}"}}]}}')
