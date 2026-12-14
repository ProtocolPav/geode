import asyncio
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from src.handlers.backup import copy_world
from src.operations import world
from src.operations.activity import ActivityTracker
from src.operations.models import Lane, Operation
from src.operations.runner import OperationRunner
from src.operations.snapshots import SnapshotStore
from src.server import BedrockServer
from tests.test_lifecycle import FakeRuntime, wait_for

# A stand-in for BDS that answers the save commands like BDS does. The first save query reports a save still
# running, as BDS often does. Files no-hold / no-resume in its folder make it ignore those commands.
FAKE_BDS = r'''
echo "Server started."
queries=0
while read -r line; do
  echo "$line" >> commands.log
  case "$line" in
    "save hold") [ -f no-hold ] || echo "Saving..." ;;
    "save query")
      queries=$((queries + 1))
      if [ $queries -eq 1 ]; then echo "A previous save has not been completed."
      else echo "Data saved. Files are now ready to be copied."; echo "Test/db/000005.ldb:4, Test/level.dat:3"; fi ;;
    "save resume") [ -f no-resume ] || echo "Changes to the world are resumed." ;;
    stop) exit 0 ;;
  esac
done
'''


class SavingRuntime(FakeRuntime):
    def command(self) -> list[str]:
        return ['sh', '-c', FAKE_BDS]


def make_server_dir(path: Path) -> Path:
    path.mkdir(exist_ok=True)
    (path / 'server.properties').write_text('level-name=Test\n')
    (path / 'worlds' / 'Test' / 'db').mkdir(parents=True)
    (path / 'worlds' / 'Test' / 'db' / '000005.ldb').write_text('abcdefgh')  # BDS reports 4 bytes: written after
    (path / 'worlds' / 'Test' / 'level.dat').write_text('xyzw')
    return path


class Uploads:
    """Records what each upload saw in its snapshot; can be held until released."""

    def __init__(self):
        self.seen = []
        self.release = asyncio.Event()
        self.release.set()
        self.started = asyncio.Event()

    async def __call__(self, snapshot):
        self.started.set()
        self.seen.append({f.relative_to(snapshot.path).as_posix(): f.read_text() for f in snapshot.files()})
        await self.release.wait()
        return f'hourly/Test_{len(self.seen)}.zip'


@pytest.fixture(autouse=True)
def alerts():
    with mock.patch('src.operations.runner.RelayHandler') as relay:
        relay.relay_operation_failed = mock.AsyncMock()
        yield relay.relay_operation_failed


def commands(server_dir: Path) -> list[str]:
    log = server_dir / 'commands.log'
    return log.read_text().splitlines() if log.exists() else []


# A real server process


@pytest.fixture
def live(tmp_path, relay):
    server_dir = make_server_dir(tmp_path / 'server')

    async def make():
        server = BedrockServer(SavingRuntime(server_dir))
        server.status = 'stopped'
        runner = OperationRunner(server, updates=None, snapshots=SnapshotStore(tmp_path / 'snapshots'),
                                 activity=ActivityTracker(server))
        runner.upload_snapshot = Uploads()
        await runner.submit('start', 'test').wait()
        assert server.status == 'started'
        return runner, server

    return SimpleNamespace(make=make, dir=server_dir)


def run(coro):
    return asyncio.run(coro)


def test_live_backup_copies_the_held_world_and_releases_the_hold(live):
    async def scenario():
        runner, server = await live.make()
        try:
            op = await runner.submit('backup', 'test').wait()
            assert op.state == 'succeeded', op.error
            assert op.result['path'] == 'hourly/Test_1.zip'
            files = runner.upload_snapshot.seen[0]
            assert files['worlds/Test/db/000005.ldb'] == 'abcd'  # truncated to what save query listed
            assert files['worlds/Test/level.dat'] == 'xyz'
            assert files['server.properties'] == 'level-name=Test\n'
            assert commands(live.dir) == ['save hold', 'save query', 'save query', 'save resume']
            assert not server.saving
            assert not runner.snapshots.latest().pending_upload
            assert runner.last_backup == 'hourly/Test_1.zip'
        finally:
            await server.kill()

    run(scenario())


def test_unconfirmed_resume_is_sent_again_then_fails_and_alerts(live, alerts):
    async def scenario():
        runner, server = await live.make()
        (live.dir / 'no-resume').touch()
        runner.copy_live_world = partial(world.copy_live_world, resume_timeout=0.3)
        try:
            with mock.patch('src.operations.world.RESUME_MIN_WAIT', 0.2):
                op = await runner.submit('backup', 'test').wait()
            assert op.state == 'failed'
            assert 'save resume' in op.error
            assert commands(live.dir).count('save resume') == 2
            assert not server.saving
            assert runner.world.holder is None
            assert runner.snapshots.latest() is None  # the copy is thrown away
            alerts.assert_awaited_once()
        finally:
            await server.kill()

    run(scenario())


def test_unacknowledged_hold_times_out_and_still_resumes(live):
    async def scenario():
        runner, server = await live.make()
        (live.dir / 'no-hold').touch()
        runner.copy_live_world = partial(world.copy_live_world, hold_timeout=0.3)
        try:
            op = await runner.submit('backup', 'test').wait()
            assert op.state == 'failed'
            assert 'save hold was not acknowledged' in op.error
            assert commands(live.dir) == ['save hold', 'save resume']
            assert not server.saving
        finally:
            await server.kill()

    run(scenario())


def test_server_exit_during_a_hold_fails_the_operation_instead_of_hanging(live):
    async def scenario():
        runner, server = await live.make()
        (live.dir / 'no-hold').touch()
        op = runner.submit('backup', 'test')
        await wait_for(lambda: 'save hold' in commands(live.dir))
        await server.kill()

        await asyncio.wait_for(op.wait(), 5)
        assert op.state == 'failed'
        assert 'exited' in op.error
        assert not server.saving
        assert runner.world.holder is None

        # Nothing is stuck: the server starts again through the runner
        assert (await runner.submit('start', 'test').wait()).state == 'succeeded'
        await server.kill()

    run(scenario())


# Lanes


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


# The runner with stand-in steps


class StubServer:
    def __init__(self, server_dir: Path):
        self.status = 'started'
        self.running = True
        self.runtime = SimpleNamespace(server_dir=server_dir)
        self.api = SimpleNamespace(get=mock.AsyncMock())
        self.log = []

    async def stop(self):
        if not self.running:
            raise RuntimeError('Cannot stop the server because it is not running')
        self.log.append('stop')
        self.running = False
        self.status = 'stopped'

    async def start(self):
        self.log.append('start')
        self.running = True
        self.status = 'started'

    def emit(self, name, *args):
        self.log.append(name)


class Activity:
    def __init__(self, changed=True):
        self.changed = changed

    def changed_since(self, moment):
        return self.changed

    def describe(self):
        return {}


@pytest.fixture
def stub(tmp_path):
    server_dir = make_server_dir(tmp_path / 'server')

    def make(changed=True, snapshot_root=tmp_path / 'snapshots'):
        server = StubServer(server_dir)
        runner = OperationRunner(server, updates=None, snapshots=SnapshotStore(snapshot_root),
                                 activity=Activity(changed))
        runner.copies = 0

        async def copy(srv, dst):
            runner.copies += 1
            server.log.append('copy')
            files = (('Test/db/000005.ldb', 8), ('Test/level.dat', 4))
            await asyncio.to_thread(copy_world, files, dst, server_dir)
            return files
        runner.copy_live_world = copy
        runner.upload_snapshot = Uploads()
        runner.render_snapshot = mock.AsyncMock(return_value={'completed': ['overworld'], 'failed': []})
        runner.restore_files = mock.AsyncMock(side_effect=lambda path: server.log.append(f'restore {path}'))
        return runner, server

    return make


def test_requests_join_a_queued_operation(stub):
    async def scenario():
        runner, server = stub()
        runner.upload_snapshot.release.clear()
        first = runner.submit('backup', 'schedule')
        await runner.upload_snapshot.started.wait()  # first holds the upload lane

        second = runner.submit('backup', 'API')
        third = runner.submit('backup', 'player left')
        await wait_for(lambda: runner.upload.waiting())  # second has its snapshot and waits to upload
        fourth = runner.submit('backup', 'API')
        assert second is not first and third is second
        assert fourth is not second and fourth.state == 'queued'

        render = runner.submit('map_render', 'schedule')
        assert runner.submit('map_render', 'API') is render
        assert render.triggers == ['schedule', 'API']

        runner.upload_snapshot.release.set()
        for op in (first, second, fourth, render):
            assert (await op.wait()).state == 'succeeded', op.error
        assert second.triggers == ['API', 'player left']

    run(scenario())


def test_stop_waits_for_the_world_step_but_not_for_an_upload(stub):
    async def scenario():
        runner, server = stub()
        runner.upload_snapshot.release.clear()
        backup = runner.submit('backup', 'schedule')
        await runner.upload_snapshot.started.wait()

        stop = await asyncio.wait_for(runner.submit('stop', 'API').wait(), 2)
        assert stop.state == 'succeeded'
        assert backup.state == 'running' and backup.step == 'uploading'

        runner.upload_snapshot.release.set()
        assert (await backup.wait()).state == 'succeeded'
        assert server.log == ['copy', 'stop']

    run(scenario())


def test_render_reuses_the_latest_snapshot_when_nobody_played(stub):
    async def scenario():
        runner, server = stub(changed=False)
        await runner.submit('backup', 'test').wait()
        render = await runner.submit('map_render', 'test').wait()
        assert render.state == 'succeeded', render.error
        assert runner.copies == 1
        assert render.result['snapshot'] == runner.snapshots.latest().created_at.isoformat()

        runner.activity.changed = True
        await runner.submit('map_render', 'test').wait()
        assert runner.copies == 2
        assert 'broadcast.announcement' in server.log and 'broadcast.message' in server.log

    run(scenario())


def test_render_with_no_layer_rendered_fails(stub, alerts):
    async def scenario():
        runner, server = stub()
        runner.render_snapshot.return_value = {'completed': [], 'failed': ['overworld']}
        op = await runner.submit('map_render', 'test').wait()
        assert op.state == 'failed' and 'overworld' in op.error
        alerts.assert_awaited_once()

    run(scenario())


def test_stopped_server_is_backed_up_from_disk(stub):
    async def scenario():
        runner, server = stub()
        server.status, server.running = 'stopped', False
        op = await runner.submit('backup', 'API').wait()
        assert op.state == 'succeeded', op.error
        assert runner.copies == 0
        assert runner.upload_snapshot.seen[0]['worlds/Test/db/000005.ldb'] == 'abcdefgh'

    run(scenario())


def test_restore_backs_up_first_then_stops_restores_and_starts(stub):
    async def scenario():
        runner, server = stub()
        op = await runner.submit('restore', 'API', path='daily/Test_old.zip').wait()
        assert op.state == 'succeeded', op.error
        assert server.log == ['copy', 'stop', 'restore daily/Test_old.zip', 'start']
        assert op.result == {'restored': 'daily/Test_old.zip', 'backup_before_restore': 'hourly/Test_1.zip'}

    run(scenario())


def test_preemption_cancels_an_upload_and_it_is_retried_after_the_next_start(stub, tmp_path):
    async def scenario():
        runner, server = stub()
        runner.upload_snapshot.release.clear()
        op = runner.submit('backup', 'schedule')
        await runner.upload_snapshot.started.wait()

        await runner.cancel_all()
        assert op.state == 'cancelled'
        assert runner.snapshots.latest().pending_upload

        # Geode restarts: a new runner finds the snapshot on disk and uploads it without copying the world again
        runner, server = stub()
        assert len(runner.snapshots.pending_uploads()) == 1
        runner.retry_pending_uploads()
        retry = runner.find('backup')
        assert (await retry.wait()).state == 'succeeded', retry.error
        assert runner.copies == 0
        assert runner.snapshots.pending_uploads() == []

    run(scenario())


def test_lifecycle_operations_run_in_turn(stub):
    async def scenario():
        runner, server = stub()
        restart = runner.submit('restart', 'API')
        stop = runner.submit('stop', 'API')
        assert (await restart.wait()).state == 'succeeded'
        assert (await stop.wait()).state == 'succeeded'
        assert server.log == ['stop', 'start', 'stop']

        failed = await runner.submit('stop', 'API').wait()  # already stopped
        assert failed.state == 'failed'
        assert runner.get(failed.id) is failed
        assert [op['id'] for op in runner.describe()['recent']][0] == failed.id

    run(scenario())


# Snapshots


def test_snapshots_keep_the_latest_and_those_in_use(tmp_path):
    store = SnapshotStore(tmp_path)
    first = store.create('Test')
    store.complete(first)
    second = store.create('Test')
    store.complete(second)
    assert first.path.exists()  # still referenced by its creator

    store.release(first)
    assert not first.path.exists()
    store.release(second)
    assert second.path.exists() and store.latest() is second  # the latest is kept

    broken = store.create('Test')
    store.release(broken)  # never completed
    assert not broken.path.exists()


def test_incomplete_snapshots_are_removed_on_load(tmp_path):
    store = SnapshotStore(tmp_path)
    done = store.create('Test')
    store.complete(done)
    store.create('Test')  # a copy cut off by a crash

    reloaded = SnapshotStore(tmp_path)
    assert [s.path for s in reloaded.snapshots] == [done.path]
    assert [p for p in tmp_path.iterdir()] == [done.path]


# Activity


def test_activity_tracker():
    async def scenario():
        now = [datetime(2026, 12, 14, 12, 0)]
        server = SimpleNamespace(status='started', online_players=mock.AsyncMock(return_value=[]), emit=mock.Mock())
        tracker = ActivityTracker(server, clock=lambda: now[0])
        snapshot_time = now[0] + timedelta(seconds=1)

        now[0] += timedelta(minutes=1)
        await tracker.check()
        assert tracker.online == 0 and tracker.empty_since == now[0]
        assert not tracker.changed_since(snapshot_time)

        now[0] += timedelta(minutes=1)
        server.online_players.return_value = ['someone']
        await tracker.check()
        assert tracker.empty_since is None and tracker.changed_since(snapshot_time)
        server.emit.assert_called_with('players.joined_empty_server', 1)

        now[0] += timedelta(minutes=1)
        server.online_players.return_value = []
        await tracker.check()
        server.emit.assert_called_with('players.server_became_empty')
        assert tracker.empty_since == now[0] and tracker.last_active == now[0]

        now[0] += timedelta(minutes=1)
        server.online_players.side_effect = OSError('Nexuscore down')
        await tracker.check()
        assert tracker.online is None and not tracker.reachable
        assert tracker.changed_since(now[0])  # unreachable counts as changed

        server.status = 'stopping'
        await tracker.check()
        assert tracker.empty_since is None

    run(scenario())
