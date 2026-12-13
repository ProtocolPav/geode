import asyncio
import os
import shutil
import time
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


def is_mount(path: Path) -> bool:
    """
    Whether path is a mount point. os.path.ismount compares device IDs, which misses a bind mount from the same
    filesystem (a named volume and a host folder on one Linux disk), so the kernel's mount table is checked too.
    """
    if os.path.ismount(path):
        return True
    try:
        mountinfo = Path('/proc/self/mountinfo').read_text()
    except OSError:
        return False
    # Field 5 is the mount point, with spaces and other special characters octal-escaped
    mount_points = {line.split()[4].encode().decode('unicode_escape') for line in mountinfo.splitlines() if line}
    return os.path.realpath(path) in mount_points


def copy_tree(source: Path, target: Path) -> int:
    """
    Copy a folder, skipping mount points inside it: a pack bind-mounted into behavior_packs/ (as Amethyst often is)
    belongs to the host, is not the runtime's to snapshot, and must not be written to on restore.
    """
    target.mkdir(parents=True, exist_ok=True)
    files = 0
    for item in source.iterdir():
        if item.is_symlink():
            (target / item.name).symlink_to(os.readlink(item))
            files += 1
        elif item.is_dir():
            if not is_mount(item):
                files += copy_tree(item, target / item.name)
        else:
            shutil.copy2(item, target / item.name)
            files += 1
    return files


def remove_tree(path: Path) -> None:
    """Delete a folder's contents but never descend into a mount point, and keep any folder that holds one."""
    for item in path.iterdir():
        if item.is_symlink() or not item.is_dir():
            item.unlink()
        elif not is_mount(item):
            remove_tree(item)
    try:
        path.rmdir()
    except OSError:
        pass  # holds a mount point


class UpdateManager:
    """
    Applies server updates, the same way on every runtime: back up the world, snapshot the files the install
    overwrites (runtime.rollback_files, if any), install the new versions, start. If the server does not reach
    "started", reinstall the previous versions, restore the snapshot and the world backup (a world opened by a
    newer BDS may not load on an older one), and start again.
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
                if target:
                    await self._update(result, target)
                else:
                    result.outcome = 'up_to_date'
            except Exception as e:
                logger.exception(f'Update failed: {e}')
                if result.outcome == 'running':
                    result.outcome = 'failed'
                result.error = result.error or str(e)
            finally:
                result.finished_at = datetime.now()

            return result

    async def _update(self, result: UpdateResult, target: dict[str, str]):
        previous = await self.runtime.installed_versions()
        result.previous = previous
        result.target = target
        logger.info(f'{Colors.BOLD}Updating {self._describe(previous, target)}{Colors.END}')

        # Nothing has changed until the backup and snapshot exist; a failure here aborts the update.
        result.backup = await self._backup()
        if self.server.running:
            await self._stop()
        if self.runtime.rollback_files:
            await asyncio.to_thread(self._snapshot)

        try:
            await self.runtime.install_versions(target)
            await self.server.start()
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

            await self.runtime.install_versions({component: previous[component] for component in target})
            if self.runtime.rollback_files:
                await asyncio.to_thread(self._restore_snapshot)
            await RestorationHandler(result.backup).restore_backup()

            await self.server.start()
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
        logger.info(f'Snapshotting the server files to {self.snapshot_dir} for rollback...')

        for name in self.runtime.rollback_files:
            source = self.runtime.server_dir / name
            start = time.monotonic()
            if source.is_dir():
                files = copy_tree(source, self.snapshot_dir / name)
            elif source.exists():
                shutil.copy2(source, self.snapshot_dir / name)
                files = 1
            else:
                continue
            logger.info(f'  {name}: {files} file(s) in {time.monotonic() - start:.1f}s')

    def _restore_snapshot(self):
        for name in self.runtime.rollback_files:
            source = self.snapshot_dir / name
            target = self.runtime.server_dir / name

            if target.is_dir():
                remove_tree(target)
            elif target.exists():
                target.unlink()

            if source.is_dir():
                copy_tree(source, target)
            elif source.exists():
                shutil.copy2(source, target)

    @staticmethod
    def _describe(previous: dict, target: dict) -> str:
        return ', '.join(f'{c} {previous.get(c) or "(none)"} -> {v}' for c, v in target.items())
