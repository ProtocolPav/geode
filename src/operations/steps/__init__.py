"""
The low-level work operations are made of, grouped by what it works on. Nothing here knows about the queue or the
lanes: operations in src.operations.kinds call these steps in order.
"""

from dataclasses import dataclass
from typing import Any, Callable

from src.operations.steps import archive, save_hold, server_files, unmined, world_files
from src.operations.steps.threads import run_stoppable


@dataclass
class Steps:
    """
    The steps operations call, as one replaceable set: tests pass stand-ins instead of patching modules.
    """
    # (server, limits) -> async context manager holding saves, giving the file list
    hold_world: Callable[..., Any] = save_hold.held_world
    # (file_list, dst, server_dir, timeout) -> copies world files, stoppable
    copy_world: Callable[..., Any] = world_files.copy_files
    # (dst, server_dir) -> copies the packs and server files a backup includes
    copy_extras: Callable[..., Any] = lambda dst, server_dir: run_stoppable(world_files.copy_extras, dst, server_dir)
    # (snapshot) -> zips and uploads, returns the backup's path
    upload: Callable[..., Any] = archive.upload_snapshot
    # (snapshot) -> {'completed': [...], 'failed': [...]}
    render: Callable[..., Any] = unmined.render_snapshot
    # (backup path) -> async context manager: downloads and unzips a backup, gives the folder
    download_backup: Callable[..., Any] = server_files.downloaded_backup
    # (folder, server_dir) -> puts a downloaded backup's files in place
    put_backup_in_place: Callable[..., Any] = server_files.put_backup_in_place
    # (snapshot, server_dir) -> puts a local snapshot's files in place
    restore_snapshot: Callable[..., Any] = server_files.restore_snapshot
