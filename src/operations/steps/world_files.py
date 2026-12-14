"""
Copying the world and the files a backup includes into a snapshot folder: from the file list save query gives
(server running) or from disk (server stopped).
"""
import asyncio
import shutil
import threading
from pathlib import Path

from jproperties import Properties

from src.handlers.config import ConfigHandler
from src.operations.models import OperationFailed

SERVER_PATH = Path('../server/')
COPY_CHUNK = 1024 * 1024  # bytes copied between checks of the stop flag


class CopyStopped(Exception):
    """A world copy was stopped through its stop flag (time limit or cancellation)."""


def level_name(server_path: Path = SERVER_PATH) -> str:
    properties = Properties()
    with open(server_path / 'server.properties', 'rb') as file:
        properties.load(file)
    return properties.properties['level-name']


def copy_world(file_list: tuple, dst: Path, server_path: Path = SERVER_PATH, stop: threading.Event | None = None):
    """
    Copy the world files `save query` listed into dst/worlds/, each cut at the length BDS reported: past it, a file
    may hold writes made after the save hold. Runs in a thread, which asyncio cannot interrupt, so it checks `stop`
    every COPY_CHUNK bytes and raises CopyStopped once it is set.

    :param file_list: (path relative to worlds/, length) pairs, as BDS lists them
    """
    worlds = server_path / 'worlds'
    for file_name, file_length in file_list:
        source = worlds / file_name
        target = dst / 'worlds' / file_name
        target.parent.mkdir(parents=True, exist_ok=True)

        if not source.exists():
            continue
        remaining = int(file_length)
        with open(source, 'rb') as src, open(target, 'wb') as out:
            while remaining > 0:
                if stop is not None and stop.is_set():
                    raise CopyStopped(f'Stopped while copying {file_name}')
                chunk = src.read(min(COPY_CHUNK, remaining))
                if not chunk:
                    break
                out.write(chunk)
                remaining -= len(chunk)


def world_files_on_disk(level: str, server_path: Path = SERVER_PATH) -> tuple:
    """The world's files with their full lengths, as `save query` would list them, for a stopped server."""
    world = server_path / 'worlds' / level
    file_list = tuple((str(f.relative_to(world.parent)), f.stat().st_size) for f in world.rglob('*') if f.is_file())
    if not file_list:
        raise FileNotFoundError(f'No world files found in {world}')
    return file_list


def copy_extras(dst: Path, server_path: Path = SERVER_PATH, config: ConfigHandler | None = None):
    """The packs and server files a backup includes, as the backup settings choose."""
    config = config or ConfigHandler()
    backup_config = config.get('backup', {})
    extra_files = []

    if backup_config.get('include_addons', True):
        extra_files += list((server_path / 'worlds').glob('**/*_packs*'))

    if backup_config.get('include_server_files', True):
        extra_files += [server_path / name for name in (
            'server.properties',
            'allowlist.json',
            'permissions.json',
            'config/default/permissions.json',
            'config/default/variables.json',
            'config/default/secrets.json',
            # Endstone; skipped when missing
            'endstone.toml',
            'plugins',
        )]

    for extra_file in extra_files:
        target = dst / extra_file.relative_to(server_path)

        if extra_file.is_dir():
            shutil.copytree(extra_file, target, dirs_exist_ok=True)
        elif extra_file.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(extra_file, target)


async def copy_files(file_list: tuple, dst: Path, server_path: Path, timeout: float):
    """
    Copy world files in a thread, within a time limit. On the time limit or a cancellation the thread is told to stop
    and awaited, so the copy never keeps running behind an operation that has ended.
    """
    stop = threading.Event()
    copy = asyncio.ensure_future(asyncio.to_thread(copy_world, file_list, dst, server_path, stop))
    try:
        await asyncio.wait_for(asyncio.shield(copy), timeout)
    except BaseException as e:
        stop.set()
        try:
            await copy
        except BaseException:
            pass
        if isinstance(e, asyncio.TimeoutError):
            raise OperationFailed(f'Copying the world took longer than {timeout:.0f}s') from None
        raise
