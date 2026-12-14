"""
Start, stop and restart: each holds the world lane for its whole run, so no backup or render copies the world while
the server changes state.

    start    start the server, wait for "started" (limits.start)
    stop     send stop, wait for the process to exit (limits.stop)
    urgent stop (params urgent=True): queued first; the runner cancels whatever holds the world lane and any
             start, restart, update or restore still queued. Ask the server to stop, kill it after
             limits.urgent_stop. Result: {'killed': bool, 'cancelled': [operation ids]}
    restart  stop, then start
"""
from src.operations.context import Ctx
from src.operations.models import Operation, OperationFailed
from src.operations.steps import server_life


async def start(op: Operation, ctx: Ctx) -> dict:
    async with ctx.lanes.world.hold(op, 'starting the server'):
        await server_life.start(ctx.server, ctx.limits.start)
    return {}


async def stop(op: Operation, ctx: Ctx) -> dict:
    async with ctx.lanes.world.hold(op, 'stopping the server'):
        if op.params.get('urgent'):
            if not ctx.server.running:
                raise OperationFailed('The server is not running')
            return {**op.result, 'killed': await server_life.stop_urgently(ctx.server, ctx.limits.urgent_stop)}
        await server_life.stop(ctx.server, ctx.limits.stop)
    return {}


async def restart(op: Operation, ctx: Ctx) -> dict:
    async with ctx.lanes.world.hold(op, 'stopping the server'):
        await server_life.stop(ctx.server, ctx.limits.stop)
        op.step = 'starting the server'
        await server_life.start(ctx.server, ctx.limits.start)
    return {}
