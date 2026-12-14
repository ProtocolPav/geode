"""
A backup, from start to finish:

    world lane   1. take_snapshot (steps.world_snapshot): copy the world and the extra files into a new snapshot, marked pending-upload.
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
from src.operations.steps.world_snapshot import take_snapshot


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
