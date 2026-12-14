"""Zipping a snapshot and uploading it to the backup storage (upload lane)."""
import tempfile
import threading
import zipfile
from datetime import datetime
from pathlib import Path

from sanic.log import logger

from src.cloud_services.base import get_cloud_service
from src.handlers.config import ConfigHandler
from src.operations.snapshots import Snapshot
from src.operations.steps.threads import check, run_stoppable

BACKUP_PATH = Path('../server/backups/')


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


def _zip_and_upload(snapshot: Snapshot, backup_path: Path, stop: threading.Event | None = None) -> str:
    config = ConfigHandler()
    cloud_service = get_cloud_service()
    tier = backup_tier(snapshot.created_at, config)
    name = f'{snapshot.level_name}_{snapshot.created_at:%Y-%m-%d_%H-%M-%S}.zip'

    backup_path.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=backup_path) as temp_dir:
        archive = Path(temp_dir) / name
        with zipfile.ZipFile(archive, 'w', zipfile.ZIP_DEFLATED) as zip_file:
            for file_path in snapshot.files():
                check(stop, 'zipping the backup')
                zip_file.write(file_path, file_path.relative_to(snapshot.path))
        check(stop, 'zipping the backup')

        if cloud_service.service == 'local':
            destination = f'{backup_path}/{tier}/{name}'
        else:
            destination = f'{tier}/{name}'

        logger.info(f'Uploading {name} to {destination}')
        cloud_service.upload_backup(config['backup']['bucket_name'], archive, destination)
        logger.info(f'Backup uploaded to {destination}')
        return destination


async def upload_snapshot(snapshot: Snapshot, backup_path: Path = BACKUP_PATH) -> str:
    """
    Zip a snapshot, upload it and return its path, as server_files.downloaded_backup takes it. Cancelled, the zip stops
    at the next file and the operation waits for it, so the snapshot is not released while it is being read.
    """
    return await run_stoppable(_zip_and_upload, snapshot, backup_path)
