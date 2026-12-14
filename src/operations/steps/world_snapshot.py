"""
Taking a snapshot of the world: the first step of every backup and map render. The caller holds the world lane.

    server running: save hold -> save query (the file list) -> copy -> save resume
    server stopped: list the files on disk -> copy
    then: the packs and server files a backup includes
"""
import asyncio
from typing import TYPE_CHECKING

from src.operations.models import OperationFailed
from src.operations.snapshots import Snapshot
from src.operations.steps import world_files

if TYPE_CHECKING:
    from src.operations.context import Ctx
    from src.operations.models import Operation


async def take_snapshot(op: 'Operation', ctx: 'Ctx', pending_upload: bool = False) -> Snapshot:
    """
    Copy the world and the files a backup includes into a new snapshot, which the caller then holds a reference
    to. The caller holds the world lane. Backups, map renders, restores and updates take theirs this way.

    With pending_upload, the snapshot is a backup the caller uploads (or hands to upload_later): it is marked
    uploading from the start, so retry_uploads never queues it a second time meanwhile.
    """
    status = ctx.server.status
    if status not in ('started', 'stopped') or (status == 'stopped' and ctx.server.running):
        raise OperationFailed(f'Cannot copy the world while the server is {status}')

    with ctx.snapshots.new(world_files.level_name(ctx.server_path), pending_upload) as snapshot:
        snapshot.uploading = pending_upload
        # The same copy either way; only where the file list comes from differs
        if status == 'started':
            op.step = 'copying the world (save hold)'
            async with ctx.steps.hold_world(ctx.server, ctx.limits) as files:
                await ctx.steps.copy_world(files, snapshot.path, ctx.server_path, ctx.limits.copy)
        else:
            op.step = 'copying the world from disk'
            files = await asyncio.to_thread(world_files.world_files_on_disk, snapshot.level_name, ctx.server_path)
            await ctx.steps.copy_world(files, snapshot.path, ctx.server_path, ctx.limits.disk_copy)
        await ctx.steps.copy_extras(snapshot.path, ctx.server_path)
    return snapshot
