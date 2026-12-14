"""
A map render, from start to finish:

    world lane   1. take a snapshot (the same copy as a backup, without the upload marker), unless nobody has played
                    since the latest snapshot: then that one is reused and the world lane is not needed at all.
    render lane  2. announce it in game, run unmined on the snapshot (steps.unmined), within limits.render.
                 3. announce the result; fail if no layer rendered.
"""
import asyncio

from src.operations.context import Ctx
from src.operations.steps.world_snapshot import take_snapshot
from src.operations.models import Operation, OperationFailed


async def run(op: Operation, ctx: Ctx) -> dict:
    latest = ctx.snapshots.latest()
    if latest and not ctx.activity.changed_since(latest.created_at):
        snapshot = ctx.snapshots.acquire(latest)
    else:
        async with ctx.lanes.world.hold(op):
            snapshot = await take_snapshot(op, ctx)

    with ctx.snapshots.using(snapshot):
        async with ctx.lanes.render.hold(op, 'rendering'):
            if ctx.server.status == 'started':
                ctx.server.emit('broadcast.announcement', 'A Map Update is in progress. Expect reduced server performance.')
            try:
                layers = await asyncio.wait_for(ctx.steps.render(snapshot), ctx.limits.render)
            except asyncio.TimeoutError:
                raise OperationFailed(f'The map render took longer than {ctx.limits.render:.0f}s')

    if not layers.get('completed'):
        raise OperationFailed(f'No map layer rendered ({", ".join(layers.get("failed", []))} failed)')
    if ctx.server.status == 'started':
        ctx.server.emit('broadcast.message', 'Map Update complete!')
    return {**layers, 'snapshot': snapshot.created_at.isoformat()}
