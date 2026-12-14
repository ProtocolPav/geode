import asyncio

from src.operations.models import Lane, Operation


def run(coro):
    return asyncio.run(coro)


def test_lane_serves_by_priority_then_arrival():
    async def scenario():
        lane = Lane('world')
        order = []
        holder = Operation('backup')
        release = asyncio.Event()

        async def use(op, wait=None):
            async with lane.hold(op):
                order.append(op.kind)
                if wait:
                    await wait.wait()

        first = asyncio.create_task(use(holder, release))
        await asyncio.sleep(0)
        waiters = [asyncio.create_task(use(Operation(kind))) for kind in ('map_render', 'backup', 'stop', 'restart')]
        await asyncio.sleep(0)
        assert holder.state == 'running' and waiters and all(op.state == 'queued' for op in lane.waiting())
        release.set()
        await asyncio.gather(first, *waiters)
        assert order == ['backup', 'stop', 'restart', 'backup', 'map_render']

    run(scenario())


def test_cancelled_waiter_is_skipped():
    async def scenario():
        lane = Lane('world')
        release = asyncio.Event()
        got = []

        async def use(op, wait=None):
            async with lane.hold(op):
                got.append(op.kind)
                if wait:
                    await wait.wait()

        first = asyncio.create_task(use(Operation('backup'), release))
        await asyncio.sleep(0)
        cancelled = asyncio.create_task(use(Operation('stop')))
        later = asyncio.create_task(use(Operation('map_render')))
        await asyncio.sleep(0)
        cancelled.cancel()
        release.set()
        await asyncio.gather(first, later, return_exceptions=True)
        assert got == ['backup', 'map_render']
        assert lane.holder is None

    run(scenario())
