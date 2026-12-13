import asyncio
import shutil
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from jproperties import Properties
from sanic.log import logger, Colors

from src.handlers.backup import BackupHandler
from src.handlers.restoration import RestorationHandler

if TYPE_CHECKING:
    from src.geode import Geode

START_TIMEOUT = 15 * 60  # seconds an updated server gets to reach "started" (Endstone may download BDS first)
SNAPSHOT_DIR = Path('../server/backups/update-rollback/')  # On the server volume, so it survives a crash mid-update


class UpdateInProgress(Exception):
    pass


class UpdateFailed(Exception):
    pass


@dataclass
class UpdateResult:
    started_at: datetime
    outcome: Literal['running', 'up_to_date', 'updated', 'rolled_back', 'failed'] = 'running'
    previous: dict[str, str | None] = field(default_factory=dict)
    target: dict[str, str] = field(default_factory=dict)
    backup: str | None = None
    error: str | None = None
    finished_at: datetime | None = None


class UpdateManager:
    """
    Applies server updates. On a runtime that supports rollback (Endstone), an update is:
    back up the world, snapshot the files the server install overwrites, install the new versions, start,
    and if the server does not reach "started", reinstall the old versions, restore the snapshot and the
    world backup (a world opened by a newer BDS may not load on an older one), and start again.
    """

    def __init__(self, geode: 'Geode', snapshot_dir: Path = SNAPSHOT_DIR, start_timeout: float = START_TIMEOUT):
        self.geode = geode
        self.snapshot_dir = snapshot_dir
        self.start_timeout = start_timeout
        self.lock = asyncio.Lock()
        self.last_result: UpdateResult | None = None

    @property
    def server(self):
        return self.geode.server

    @property
    def runtime(self):
        return self.geode.server.runtime

    @property
    def in_progress(self) -> bool:
        return self.lock.locked()

    async def status(self) -> dict:
        return {
            'runtime': self.runtime.name,
            'supports_rollback': self.runtime.supports_rollback,
            'installed': await self.runtime.installed_versions(),
            'available': await self.runtime.available_update(),
            'pinned': self.runtime.pinned_versions(),
            'in_progress': self.in_progress,
            'last_result': self.last_result,
        }

    async def apply(self) -> UpdateResult:
        """
        Apply the available update, if any. Raises UpdateInProgress if one is already running.
        """
        if self.lock.locked():
            raise UpdateInProgress('An update is already in progress')

        async with self.lock:
            result = UpdateResult(started_at=datetime.now())
            self.last_result = result

            try:
                target = await self.runtime.available_update()
                if not target:
                    result.outcome = 'up_to_date'
                elif self.runtime.supports_rollback:
                    await self._apply_with_rollback(result, target)
                else:
                    await self._apply_simple(result, target)
            except Exception as e:
                logger.exception(f'Update failed: {e}')
                if result.outcome == 'running':
                    result.outcome = 'failed'
                result.error = result.error or str(e)
            finally:
                result.finished_at = datetime.now()

            return result

    async def _apply_simple(self, result: UpdateResult, target: dict[str, str]):
        """
        Runtimes without rollback (plain BDS): back up, stop, start with update.
        """
        result.target = target
        result.previous = await self.runtime.installed_versions()
        result.backup = await self._backup()

        if self.server.running:
            await self._stop()

        await self.server.start(update=True)
        if not await self._wait_started():
            raise UpdateFailed('The server did not start after the update')

        result.outcome = 'updated'

    async def _apply_with_rollback(self, result: UpdateResult, target: dict[str, str]):
        previous = await self.runtime.installed_versions()
        result.previous = previous
        result.target = target
        logger.info(f'{Colors.BOLD}Updating {self._describe(previous, target)}{Colors.END}')

        # Nothing has changed until the backup and snapshot exist; a failure here aborts the update.
        result.backup = await self._backup()
        if self.server.running:
            await self._stop()
        await asyncio.to_thread(self._snapshot)

        try:
            await self.runtime.install_versions(target)
            await self.server.start(update=False)
            if not await self._wait_started():
                raise UpdateFailed('The server did not start after the update')
        except Exception as e:
            result.error = str(e)
            logger.error(f'Update failed ({e}). Rolling back...')
            await self._rollback(result, previous, target)
            return

        result.outcome = 'updated'
        logger.info(f'{Colors.GREEN}Update complete{Colors.END}')

    async def _rollback(self, result: UpdateResult, previous: dict[str, str | None], target: dict[str, str]):
        try:
            if self.server.running:
                await self.server.kill()
            await self._wait_stopped()

            await self.runtime.install_versions({component: previous.get(component) for component in target})
            await asyncio.to_thread(self._restore_snapshot)
            await RestorationHandler(result.backup).restore_backup()

            await self.server.start(update=False)
            if not await self._wait_started():
                raise UpdateFailed('The server did not start after rolling back')
        except Exception as e:
            result.outcome = 'failed'
            result.error = f'{result.error}; rollback failed: {e}'
            logger.error(f'Rollback failed: {e}. The server needs attention.')
            return

        result.outcome = 'rolled_back'
        logger.info(f'{Colors.YELLOW}Rolled back to the previous versions{Colors.END}')

    async def _backup(self) -> str:
        """
        A full backup: through save hold while the server runs, straight from disk while it is stopped.
        """
        if self.server.status == 'started':
            before = self.server.last_backup
            await self.geode.initiate_save('backup')
            while self.server.status != 'started':
                if not self.server.running:
                    raise UpdateFailed('The server stopped during the backup')
                await asyncio.sleep(1)
            if self.server.last_backup == before or self.server.last_backup is None:
                raise UpdateFailed('The backup before the update failed')
            return self.server.last_backup

        if self.server.running:
            raise UpdateFailed(f'Cannot back up while the server is {self.server.status}')

        return await BackupHandler.from_disk(self._level_name()).backup()

    def _level_name(self) -> str:
        properties = Properties()
        with open(self.runtime.server_dir / 'server.properties', 'rb') as file:
            properties.load(file)
        return properties.properties['level-name']

    async def _stop(self):
        await self.server.stop()
        await self._wait_stopped()

    async def _wait_stopped(self, timeout: float = 120):
        for _ in range(int(timeout * 10)):
            if not self.server.running and self.server.status == 'stopped':
                return
            await asyncio.sleep(0.1)
        raise UpdateFailed('The server did not stop')

    async def _wait_started(self) -> bool:
        """
        True once the server reports started; False if its process exits first or it takes too long.
        """
        for _ in range(int(self.start_timeout * 10)):
            if self.server.status == 'started':
                return True
            if not self.server.running:
                return False
            await asyncio.sleep(0.1)
        return False

    def _snapshot(self):
        if self.snapshot_dir.exists():
            shutil.rmtree(self.snapshot_dir)
        self.snapshot_dir.mkdir(parents=True)

        for name in self.runtime.rollback_files:
            source = self.runtime.server_dir / name
            if source.is_dir():
                shutil.copytree(source, self.snapshot_dir / name, symlinks=True)
            elif source.exists():
                shutil.copy2(source, self.snapshot_dir / name)

    def _restore_snapshot(self):
        for name in self.runtime.rollback_files:
            source = self.snapshot_dir / name
            target = self.runtime.server_dir / name

            if target.is_dir():
                shutil.rmtree(target)
            elif target.exists():
                target.unlink()

            if source.is_dir():
                shutil.copytree(source, target, symlinks=True)
            elif source.exists():
                shutil.copy2(source, target)

    @staticmethod
    def _describe(previous: dict, target: dict) -> str:
        return ', '.join(f'{c} {previous.get(c) or "(none)"} -> {v}' for c, v in target.items())
