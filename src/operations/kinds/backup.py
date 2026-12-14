"""
A backup, from start to finish:

    world lane   1. take_snapshot: copy the world and the extra files into a new snapshot, marked pending-upload.
                    Server running: save hold -> save query (the file list) -> copy -> save resume.
                    Server stopped: list the files on disk -> copy.
    upload lane  2. zip the snapshot and upload it (steps.archive), within limits.upload.
                 3. clear the pending-upload marker; the snapshot is deleted once it is not the latest.

A backup whose upload was cut off (preemption, crash) keeps its marker, and is uploaded again after the next start
(OperationRunner.retry_pending_uploads submits a backup with params snapshot=...: step 1 is skipped).
"""
import asyncio

from src.operations.context import Ctx
from src.operations.models import Operation, OperationFailed
from src.operations.snapshots import Snapshot
from src.operations.steps import world_files


async def run(op: Operation, ctx: Ctx) -> dict:
    snapshot: Snapshot | None = op.params.get('snapshot')  # Retrying an interrupted upload
    if snapshot is None:
        async with ctx.lanes.world.hold(op):
            snapshot = await take_snapshot(op, ctx, pending_upload=True)

    with ctx.snapshots.using(snapshot):
        try:
            async with ctx.lanes.upload.hold(op, 'uploading'):
                path = await asyncio.wait_for(ctx.steps.upload(snapshot), ctx.limits.upload)
        except asyncio.CancelledError:
            raise  # Keeps the pending-upload marker: uploaded after the next start
        except asyncio.TimeoutError:
            snapshot.mark_pending_upload(False)
            raise OperationFailed(f'The upload took longer than {ctx.limits.upload:.0f}s')
        except BaseException:
            snapshot.mark_pending_upload(False)
            raise
        snapshot.mark_pending_upload(False)

    return {'path': path, 'snapshot': snapshot.created_at.isoformat()}


def upload_later(ctx: Ctx, snapshot: Snapshot, trigger: str) -> Operation:
    """
    Queue the upload of a snapshot another operation took (an update or restore's "before" backup) without waiting
    for it. The backup takes over the caller's reference to the snapshot.
    """
    return ctx.submit('backup', trigger, snapshot=snapshot)


async def take_snapshot(op: Operation, ctx: Ctx, pending_upload: bool = False) -> Snapshot:
    """
    Copy the world and the files a backup includes into a new snapshot, which the caller then holds a reference
    to. The caller holds the world lane. Map renders use this too.
    """
    assert ctx.lanes.world.holder is op, 'a snapshot needs the world lane'
    status = ctx.server.status
    if status not in ('started', 'stopped') or (status == 'stopped' and ctx.server.running):
        raise OperationFailed(f'Cannot copy the world while the server is {status}')

    with ctx.snapshots.new(world_files.level_name(ctx.server_path), pending_upload) as snapshot:
        # The same copy either way; only where the file list comes from differs
        if status == 'started':
            op.step = 'copying the world (save hold)'
            async with ctx.steps.hold_world(ctx.server, ctx.limits) as files:
                await ctx.steps.copy_world(files, snapshot.path, ctx.server_path, ctx.limits.copy)
        else:
            op.step = 'copying the world from disk'
            files = await asyncio.to_thread(world_files.world_files_on_disk, snapshot.level_name, ctx.server_path)
            await ctx.steps.copy_world(files, snapshot.path, ctx.server_path, ctx.limits.copy)
        await ctx.steps.copy_extras(snapshot.path, ctx.server_path)
    return snapshot
