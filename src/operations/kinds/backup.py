"""
A backup, from start to finish:

    world lane   1. take_snapshot: copy the world and the extra files into a new snapshot, marked pending-upload.
                    Server running: save hold -> save query (the file list) -> copy -> save resume.
                    Server stopped: list the files on disk -> copy.
    upload lane  2. zip the snapshot and upload it (steps.archive), within limits.upload.
                 3. clear the pending-upload marker; the snapshot is deleted once it is not the latest.
                 4. retry a failed upload that was kept, if any.

Uploads that did not happen are retried with a backup operation given params snapshot=... (step 1 is skipped):
- cut off (preemption, crash): the marker stays, and it is uploaded again after the next start.
- failed (bucket or network down): the marker says so and the backup is kept, at most one: a newer failure
  replaces it. It is retried after the next successful upload and after the next start; failing again, it is dropped.
"""
import asyncio

from src.operations.context import Ctx
from src.operations.models import Operation, OperationFailed
from src.operations.snapshots import Snapshot
from src.operations.steps import world_files


async def run(op: Operation, ctx: Ctx) -> dict:
    snapshot: Snapshot | None = op.params.get('snapshot')  # Retrying an upload
    if snapshot is None:
        async with ctx.lanes.world.hold(op):
            snapshot = await take_snapshot(op, ctx, pending_upload=True)
    retrying_a_failure = snapshot.upload_failed

    try:
        with ctx.snapshots.using(snapshot):
            try:
                async with ctx.lanes.upload.hold(op, 'uploading'):
                    path = await asyncio.wait_for(ctx.steps.upload(snapshot), ctx.limits.upload)
            except asyncio.CancelledError:
                raise  # Keeps the pending-upload marker: uploaded after the next start
            except Exception as e:
                error = f'The upload took longer than {ctx.limits.upload:.0f}s' if isinstance(e, asyncio.TimeoutError) else str(e)
                raise OperationFailed(f'{error}. {_upload_failed(ctx, snapshot, retrying_a_failure)}') from e
            snapshot.mark_pending_upload(False)
    finally:
        snapshot.uploading = False

    retry_uploads(ctx, 'retrying a failed upload')
    return {'path': path, 'snapshot': snapshot.created_at.isoformat()}


def _upload_failed(ctx: Ctx, snapshot: Snapshot, retrying_a_failure: bool) -> str:
    """Keep the backup for a retry, unless this was the retry. At most one failed backup is kept."""
    if retrying_a_failure:
        snapshot.mark_pending_upload(False)
        return 'It had failed before and is dropped'
    for other in ctx.snapshots.pending_uploads():
        if other is not snapshot and other.upload_failed and not other.uploading:
            other.mark_pending_upload(False)  # The newer failure replaces it
    snapshot.mark_upload_failed()
    return 'The backup is kept and retried after the next successful upload'


def retry_uploads(ctx: Ctx, trigger: str):
    """Queue an upload for every backup not uploaded yet that no operation is uploading."""
    for snapshot in ctx.snapshots.pending_uploads():
        if not snapshot.uploading:
            upload_later(ctx, ctx.snapshots.acquire(snapshot), trigger)


def upload_later(ctx: Ctx, snapshot: Snapshot, trigger: str) -> Operation:
    """
    Queue the upload of a snapshot another operation took (an update or restore's "before" backup) without waiting
    for it. The backup takes over the caller's reference to the snapshot.
    """
    snapshot.uploading = True
    return ctx.submit('backup', trigger, snapshot=snapshot)


async def take_snapshot(op: Operation, ctx: Ctx, pending_upload: bool = False) -> Snapshot:
    """
    Copy the world and the files a backup includes into a new snapshot, which the caller then holds a reference
    to. The caller holds the world lane. Map renders use this too.

    With pending_upload, the snapshot is a backup the caller uploads (or hands to upload_later): it is marked
    uploading from the start, so retry_uploads never queues it a second time meanwhile.
    """
    assert ctx.lanes.world.holder is op, 'a snapshot needs the world lane'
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
