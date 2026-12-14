"""
Putting files into the server folder: restoring a backup (downloaded from the backup storage, or a local snapshot)
and the update's copy of the server files. Mount points are never written to or emptied: a pack bind-mounted into
behavior_packs/ (as Amethyst often is) belongs to the host.
"""
import os
import shutil
import tempfile
import threading
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

from sanic.log import logger

from src.cloud_services.base import get_cloud_service
from src.handlers.config import ConfigHandler
from src.operations.snapshots import META_FILES, Snapshot
from src.operations.steps.threads import check, run_stoppable, run_to_end

SERVER_PATH = Path('../server/')
BACKUP_PATH = Path('../server/backups/')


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
    Copy a folder into target, over what is there, skipping mount points on either side: a mounted folder is never
    copied, and never written into. Returns the number of files copied.
    """
    if is_mount(target):
        return 0
    target.mkdir(parents=True, exist_ok=True)
    files = 0
    for item in source.iterdir():
        destination = target / item.name
        if item.is_symlink():
            if destination.is_symlink() or destination.is_file():
                destination.unlink()
            destination.symlink_to(os.readlink(item))
            files += 1
        elif item.is_dir():
            if not is_mount(item):
                files += copy_tree(item, destination)
        else:
            shutil.copy2(item, destination)
            files += 1
    return files


def remove_tree(path: Path) -> None:
    """Delete a folder's contents but never descend into a mount point, and keep any folder that holds one."""
    if is_mount(path):
        return
    for item in path.iterdir():
        if item.is_symlink() or not item.is_dir():
            item.unlink()
        elif not is_mount(item):
            remove_tree(item)
    try:
        path.rmdir()
    except OSError:
        pass  # holds a mount point


def replace(source: Path, target: Path) -> None:
    """Replace target (a file or a folder) with source, keeping mount points inside target."""
    if target.is_symlink() or target.is_file():
        target.unlink()
    elif target.is_dir():
        remove_tree(target)

    if source.is_dir():
        copy_tree(source, target)
    elif source.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)


REPLACED_WHOLE = ('plugins',)  # Folders put back exactly as backed up: a plugin added since must not stay


def put_in_place(source: Path, server_path: Path = SERVER_PATH, skip: tuple[str, ...] = ()) -> None:
    """
    Put a backup's content (source) into the server folder:
    - each world in it (worlds/<level>) replaces that world; other worlds are left alone.
    - plugins/ and single files are replaced.
    - other folders (config/) only get the files the backup has: files it does not have are kept.
    """
    for item in source.iterdir():
        if item.name in skip:
            continue
        target = server_path / item.name
        logger.debug(f'Restoring {item.name}')
        if item.name == 'worlds' and item.is_dir():
            for world in item.iterdir():
                replace(world, target / world.name)
        elif item.is_dir() and item.name not in REPLACED_WHOLE:
            copy_tree(item, target)
        else:
            replace(item, target)


def _download(backup_name: str, dst: Path, stop: threading.Event | None = None):
    """Download a backup and unzip it into dst/restoration."""
    config = ConfigHandler()
    get_cloud_service().download_backup(config['backup']['bucket_name'], dst / 'download.zip', backup_name)
    with zipfile.ZipFile(dst / 'download.zip', 'r') as zip_file:
        for member in zip_file.infolist():
            check(stop, 'unzipping the backup')
            zip_file.extract(member, dst / 'restoration')


@asynccontextmanager
async def downloaded_backup(backup_name: str, backup_path: Path = BACKUP_PATH) -> AsyncIterator[Path]:
    """
    Download a backup from the backup storage and unzip it; the block gets the folder, deleted when it ends. Nothing
    on the server changes, so the server can keep running meanwhile. A cancellation stops the unzip.
    """
    backup_path.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=backup_path) as temp_dir:
        temp = Path(temp_dir)
        await run_stoppable(_download, backup_name, temp)
        yield temp / 'restoration'


async def put_backup_in_place(folder: Path, server_path: Path = SERVER_PATH):
    """
    Put a downloaded backup's files in place. The server must be stopped. A cancellation waits for it to finish, so
    it never leaves half a backup in place.
    """
    await run_to_end(put_in_place, folder, server_path)


async def restore_snapshot(snapshot: Snapshot, server_path: Path = SERVER_PATH):
    """Put a local snapshot's files in place, as restoring its backup would. The server must be stopped."""
    await run_to_end(put_in_place, snapshot.path, server_path, META_FILES)
