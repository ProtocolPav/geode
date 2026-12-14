"""
The steps of a backup and a map render, each working on a snapshot (see src.operations.snapshots):

- copy_world / copy_extras / snapshot_from_disk fill a snapshot (world lane).
- upload_snapshot zips a snapshot and uploads it (upload lane).
- render_snapshot runs unmined on a snapshot (render lane).
"""
import asyncio
import shutil
import tempfile
import threading
import zipfile
from datetime import datetime
from pathlib import Path

from jproperties import Properties
from sanic.log import logger

from src.cloud_services.base import get_cloud_service
from src.handlers.config import ConfigHandler
from src.operations.snapshots import Snapshot

SERVER_PATH = Path('../server/')
BACKUP_PATH = Path('../server/backups/')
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


def backup_tier(taken_at: datetime, config: ConfigHandler | None = None) -> str:
    """The cloud subdirectory for a backup taken at taken_at: monthly, daily or hourly, as configured."""
    backup_config = (config or ConfigHandler())['backup']
    monthly = backup_config['monthly_backups']
    daily = backup_config['daily_backups']

    if monthly['enabled'] and monthly['day'] == taken_at.day and taken_at.hour == 0:
        return monthly['cloud_subdirectory']
    if daily['enabled'] and daily['hour'] == taken_at.hour:
        return daily['cloud_subdirectory']
    return backup_config['hourly_backups']['cloud_subdirectory']


def _zip_and_upload(snapshot: Snapshot, backup_path: Path) -> str:
    config = ConfigHandler()
    cloud_service = get_cloud_service()
    tier = backup_tier(snapshot.created_at, config)
    name = f'{snapshot.level_name}_{snapshot.created_at:%Y-%m-%d_%H-%M-%S}.zip'

    backup_path.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=backup_path) as temp_dir:
        archive = Path(temp_dir) / name
        with zipfile.ZipFile(archive, 'w', zipfile.ZIP_DEFLATED) as zip_file:
            for file_path in snapshot.files():
                zip_file.write(file_path, file_path.relative_to(snapshot.path))

        if cloud_service.service == 'local':
            destination = f'{backup_path}/{tier}/{name}'
        else:
            destination = f'{tier}/{name}'

        logger.info(f'Uploading {name} to {destination}')
        cloud_service.upload_backup(config['backup']['bucket_name'], archive, destination)
        logger.info(f'Backup uploaded to {destination}')
        return destination


async def upload_snapshot(snapshot: Snapshot, backup_path: Path = BACKUP_PATH) -> str:
    """Zip a snapshot, upload it and return its path, as RestorationHandler takes it."""
    return await asyncio.to_thread(_zip_and_upload, snapshot, backup_path)


async def render_snapshot(snapshot: Snapshot) -> dict[str, list[str]]:
    """Render the map layers from a snapshot with unmined. Returns the layers that rendered and those that failed."""
    world = snapshot.world.resolve()
    base_cmd = f"../unmined/unmined-cli web render --world='{world}'"

    # Make dynamic area based on nexuscore border sizes
    common_params = ' '.join([
        "--imageformat=png",
        "--zoomin=2",
        "--area='b((2111, 2111), (-2112, -2112))'",
        "--log-level=error",
        "--shadows=3d",
        "--chunkprocessors=1"
    ])

    # Make dynamic parameterization, based on user configurations
    # allow people to pass in their own blockstyles.txt via docker, for custom block palletes
    render_tasks = {
        'overworld': f"{base_cmd} --output='../unmined/overworld' --dimension=overworld --mapsettings='./map/Everthorn.json' {common_params}",
        'nether': f"{base_cmd} --output='../unmined/nether' --dimension=nether --mapsettings='./map/Nether.json' {common_params}",
        'subway': f"{base_cmd} --output='../unmined/subway' --dimension=overworld --mapsettings='./map/Subway.json' {common_params}",
        'the_end': f"{base_cmd} --output='../unmined/the_end' --dimension=end --mapsettings='./map/End.json' {common_params}"
    }

    processes = {}
    try:
        for layer, cmd in render_tasks.items():
            processes[layer] = await asyncio.create_subprocess_shell(
                cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)

        logger.info(f'Starting {len(render_tasks)} map renders...')
        start_time = datetime.now()
        codes = await asyncio.gather(*[p.wait() for p in processes.values()])
    finally:
        for process in processes.values():  # Cancelled (time limit, preemption): stop unmined too
            if process.returncode is None:
                process.kill()

    completed = [layer for layer, code in zip(processes, codes) if code == 0]
    failed = [layer for layer in processes if layer not in completed]
    duration = datetime.now() - start_time
    logger.info(f'Map render finished in {duration.seconds // 60}m {duration.seconds % 60}s. '
                f'Completed: {", ".join(completed) or "none"}. Failed: {", ".join(failed) or "none"}')
    return {'completed': completed, 'failed': failed}
