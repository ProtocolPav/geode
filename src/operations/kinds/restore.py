"""
A restore, from start to finish, all on the world lane:

    1. back up the current world into a local snapshot (as a backup's first step)
    2. download and unzip the chosen backup, while the server keeps running: a missing or broken backup fails here,
       having changed nothing
    3. stop the server
    4. put the backup's files in place (steps.server_files); older snapshots are now out of date, so the next map
       render takes a new one
    5. start the server
    6. queue the upload of the "before" backup (step 1) as a normal backup, without waiting for it

The upload is queued even if the restore fails: that backup is the way back.
"""
import asyncio

from src.operations.context import Ctx
from src.operations.kinds.backup import upload_later
from src.operations.steps.world_snapshot import take_snapshot
from src.operations.models import Operation
from src.operations.steps import server_life


async def run(op: Operation, ctx: Ctx) -> dict:
    path = op.params['path']
    before = None
    try:
        async with ctx.lanes.world.hold(op, 'backing up the current world'):
            before = await take_snapshot(op, ctx, pending_upload=True)
            op.step = 'downloading the backup'
            async with ctx.steps.download_backup(path) as folder:
                if ctx.server.running:
                    op.step = 'stopping the server'
                    await server_life.stop(ctx.server, ctx.limits.stop)
                op.step = 'putting the backup in place'
                try:
                    await ctx.steps.put_backup_in_place(folder, ctx.server_path)
                finally:
                    ctx.activity.world_changed()  # The latest snapshot is the world before the restore
            op.step = 'starting the server'
            await server_life.start(ctx.server, ctx.limits.start)
    except asyncio.CancelledError:
        if before:
            before.uploading = False
            ctx.snapshots.release(before)  # Keeps its pending-upload marker: uploaded after the next start
        raise
    except BaseException:
        if before:
            upload_later(ctx, before, 'before restore')
        raise
    upload = upload_later(ctx, before, 'before restore') if before else None
    return {'restored': path, 'backup_before_restore': upload.id if upload else None}
