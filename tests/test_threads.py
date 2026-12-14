import asyncio
import threading
import time

from src.operations.steps import threads
from src.operations.steps.threads import Stopped, check, run_stoppable, run_to_end


def test_a_cancelled_stoppable_thread_is_stopped_and_waited_for():
    seen = []

    def work(stop: threading.Event):
        for i in range(200):
            check(stop, 'working')
            seen.append(i)
            time.sleep(0.01)

    async def scenario():
        task = asyncio.create_task(run_stoppable(work))
        await asyncio.sleep(0.05)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        count = len(seen)
        await asyncio.sleep(0.05)
        assert len(seen) == count < 200  # it stopped, and before the cancellation went on

    asyncio.run(scenario())


def test_a_time_limit_stops_the_thread_too():
    stopped = threading.Event()

    def work(stop: threading.Event):
        while not stop.is_set():
            time.sleep(0.01)
        stopped.set()
        raise Stopped('stopped')

    async def scenario():
        try:
            await asyncio.wait_for(run_stoppable(work), 0.05)
        except asyncio.TimeoutError:
            pass
        assert stopped.is_set()

    asyncio.run(scenario())


def test_a_thread_that_cannot_stop_is_left_after_stop_wait(monkeypatch):
    monkeypatch.setattr(threads, 'STOP_WAIT', 0.05)
    release = threading.Event()

    async def scenario():
        task = asyncio.create_task(run_stoppable(lambda stop: release.wait()))
        await asyncio.sleep(0.02)
        task.cancel()
        try:
            await asyncio.wait_for(task, 1)
        except asyncio.CancelledError:
            pass
        release.set()

    asyncio.run(scenario())


def test_run_to_end_finishes_before_a_cancellation_goes_on():
    finished = threading.Event()

    def put_in_place():
        time.sleep(0.1)
        finished.set()

    async def scenario():
        task = asyncio.create_task(run_to_end(put_in_place))
        await asyncio.sleep(0.02)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        assert finished.is_set()

    asyncio.run(scenario())


def test_copying_the_extra_files_stops_when_asked(tmp_path):
    from src.operations.steps import world_files
    server = tmp_path / 'server'
    (server / 'worlds' / 'Test' / 'behavior_packs').mkdir(parents=True)
    (server / 'server.properties').write_text('level-name=Test\n')
    stop = threading.Event()
    stop.set()
    config = {'backup': {'include_addons': True, 'include_server_files': True}}
    try:
        world_files.copy_extras(tmp_path / 'dst', server, stop, config)
        assert False, 'not stopped'
    except Stopped:
        pass
    assert not (tmp_path / 'dst' / 'server.properties').exists()
