"""
An update, from start to finish, all on the world lane (UpdateManager does steps 2 to 4):

    1. check for an update; nothing to do if there is none
    2. back up the world into a local snapshot (as a backup's first step), stop the server, copy the server files
       the install overwrites (runtime.rollback_files), install the new versions, start
    3. if the server does not start or a strict extension does not load: reinstall the previous versions, put back
       the server files, put back the world from the local snapshot, start
    4. queue the upload of the backup (step 2) as a normal backup, without waiting for it
"""
import asyncio
from dataclasses import asdict

from src.operations.context import Ctx
from src.operations.kinds.backup import upload_later
from src.operations.steps.world_snapshot import take_snapshot
from src.operations.models import Operation, OperationFailed
from src.operations.snapshots import Snapshot


async def run(op: Operation, ctx: Ctx) -> dict:
    before: Snapshot | None = None

    async def back_up() -> str:
        nonlocal before
        before = await take_snapshot(op, ctx, pending_upload=True)
        op.step = 'updating'
        return f'snapshot {before.created_at.isoformat()}'

    async def restore_world():
        await ctx.steps.restore_snapshot(before, ctx.server_path)

    try:
        async with ctx.lanes.world.hold(op, 'updating'):
            try:
                result = await ctx.updates.apply(back_up, restore_world)
            finally:
                if before:
                    ctx.activity.world_changed()  # A new BDS may convert the world; a rollback puts it back
    except asyncio.CancelledError:
        if before:
            before.uploading = False
            ctx.snapshots.release(before)  # Keeps its pending-upload marker: uploaded after the next start
        raise
    except BaseException:
        if before:
            upload_later(ctx, before, 'before update')
        raise
    upload = upload_later(ctx, before, 'before update') if before else None

    details = asdict(result)
    details['backup_upload'] = upload.id if upload else None
    if result.outcome in ('failed', 'rolled_back'):
        raise OperationFailed(f'Update {result.outcome}: {result.error}')
    return details
