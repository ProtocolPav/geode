import asyncio
import threading
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from src.operations.steps.threads import Stopped
from src.operations.steps.world_files import copy_world
from src.operations.activity import ActivityTracker
from src.operations.context import Limits
from src.operations.models import Operation, OperationRefused
from src.operations.runner import OperationRunner
from src.operations.snapshots import SnapshotStore
from src.operations.steps import Steps, server_life
from src.updates import UpdateResult
from src.server import BedrockServer
from tests.test_lifecycle import FakeRuntime, wait_for

# A stand-in for BDS that answers the save commands like BDS does. The first save query reports a save still
# running, as BDS often does. A stop during a save hold never exits, like on BDS. Files in its folder change its
# answers: no-hold / no-resume ignore those commands, refuse-resume refuses the next save resume (BDS does until it
# has finished saving).
FAKE_BDS = r'''
echo "Server started."
queries=0
held=0
while read -r line; do
  echo "$line" >> commands.log
  case "$line" in
    "save hold") held=1; [ -f no-hold ] || echo "Saving..." ;;
    "save query")
      queries=$((queries + 1))
      if [ $queries -eq 1 ]; then echo "A previous save has not been completed."
      else echo "Data saved. Files are now ready to be copied."; echo "Test/db/000005.ldb:4, Test/level.dat:3"; fi ;;
    "save resume")
      if [ -f refuse-resume ]; then rm refuse-resume; echo "A previous save has not been completed."
      elif [ ! -f no-resume ]; then held=0; echo "Changes to the world are resumed."; fi ;;
    stop) [ $held -eq 1 ] || exit 0 ;;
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
                                 activity=ActivityTracker(server), steps=Steps(upload=Uploads()))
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
            files = runner.steps.upload.seen[0]
            assert files['worlds/Test/db/000005.ldb'] == 'abcd'  # truncated to what save query listed
            assert files['worlds/Test/level.dat'] == 'xyz'
            assert files['server.properties'] == 'level-name=Test\n'
            assert commands(live.dir) == ['save hold', 'save query', 'save query', 'save resume']
            assert not server.saving
            assert not runner.snapshots.latest().pending_upload
            assert op.result['path'] == 'hourly/Test_1.zip'
        finally:
            await server.kill()

    run(scenario())


def test_unconfirmed_resume_is_sent_again_then_fails_and_alerts(live, alerts):
    async def scenario():
        runner, server = await live.make()
        (live.dir / 'no-resume').touch()
        # Resume must be confirmed 0.3s after the hold (a negative margin cancels out the other limits)
        runner.limits = Limits(hold=5, query=5, copy=5, resume_margin=-14.7, resume_min=0.2)
        try:
            op = await runner.submit('backup', 'test').wait()
            assert op.state == 'failed'
            assert 'save resume' in op.error
            assert commands(live.dir).count('save resume') == 2
            assert not server.saving
            assert runner.lanes.world.holder is None
            assert runner.snapshots.latest() is None  # the copy is thrown away
            alerts.assert_awaited_once()
        finally:
            await server.kill()

    run(scenario())


def test_unacknowledged_hold_times_out_and_still_resumes(live):
    async def scenario():
        runner, server = await live.make()
        (live.dir / 'no-hold').touch()
        runner.limits = Limits(hold=0.3)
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
        assert runner.lanes.world.holder is None

        # Nothing is stuck: the server starts again through the runner
        assert (await runner.submit('start', 'test').wait()).state == 'succeeded'
        await server.kill()

    run(scenario())


def test_a_copy_over_its_time_limit_is_stopped_and_the_hold_released(live, tmp_path):
    async def scenario():
        runner, server = await live.make()
        finished = []

        def slow_copy(file_list, dst, server_path, stop):
            while not stop.wait(0.01):  # a huge world on a slow disk
                pass
            finished.append(True)
            raise Stopped('stopped')

        runner.limits = Limits(copy=0.3)
        try:
            with mock.patch('src.operations.steps.world_files.copy_world', slow_copy):
                op = await runner.submit('backup', 'test').wait()
            assert op.state == 'failed'
            assert 'Copying the world took longer than' in op.error
            assert finished == [True]  # the thread was stopped, not left running
            assert commands(live.dir)[-1] == 'save resume'
            assert not server.saving
            assert list((tmp_path / 'snapshots').iterdir()) == []
        finally:
            await server.kill()

    run(scenario())


def test_a_cancelled_hold_sends_save_resume_once_without_waiting_long(live):
    async def scenario():
        runner, server = await live.make()
        (live.dir / 'no-hold').touch()
        (live.dir / 'no-resume').touch()
        try:
            op = runner.submit('backup', 'test')
            await wait_for(lambda: 'save hold' in commands(live.dir))
            started = asyncio.get_running_loop().time()
            op.task.cancel()
            await op.wait()
            assert op.state == 'cancelled'
            assert asyncio.get_running_loop().time() - started < runner.limits.cancelled_resume + 1
            assert commands(live.dir) == ['save hold', 'save resume']
            assert not server.saving
            assert runner.lanes.world.holder is None
        finally:
            await server.kill()

    run(scenario())

def test_an_urgent_stop_during_a_refused_resume_releases_the_hold_and_stops_cleanly(live):
    async def scenario():
        runner, server = await live.make()
        (live.dir / 'no-hold').touch()  # Keeps the backup waiting right after save hold
        (live.dir / 'refuse-resume').touch()
        runner.limits = Limits(urgent_stop=2)
        try:
            backup = runner.submit('backup', 'test')
            await wait_for(lambda: 'save hold' in commands(live.dir))
            stop = await runner.submit('stop', 'test', urgent=True).wait()
            assert backup.state == 'cancelled'
            assert stop.state == 'succeeded', stop.error
            assert stop.result['killed'] is False  # A hold left active would make the stop hang
            assert commands(live.dir) == ['save hold', 'save resume', 'save resume', 'stop']
        finally:
            if server.running:
                await server.kill()

    run(scenario())


def test_a_refused_resume_is_sent_again_without_waiting_for_the_time_limit(live):
    async def scenario():
        runner, server = await live.make()
        (live.dir / 'refuse-resume').touch()
        try:
            op = await asyncio.wait_for(runner.submit('backup', 'test').wait(), 5)
            assert op.state == 'succeeded', op.error
            assert commands(live.dir)[-2:] == ['save resume', 'save resume']
            assert not server.saving
        finally:
            await server.kill()

    run(scenario())


def test_copy_world_stops_when_asked(tmp_path):
    server_dir = make_server_dir(tmp_path / 'server')
    stop = threading.Event()
    stop.set()
    with pytest.raises(Stopped):
        copy_world((('Test/level.dat', 4),), tmp_path / 'copy', server_dir, stop)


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

    async def kill(self):
        self.log.append('kill')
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

    def world_changed(self):
        self.changed = True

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

        @asynccontextmanager
        async def hold_world(srv, limits):
            runner.copies += 1
            server.log.append('copy')
            yield (('Test/db/000005.ldb', 8), ('Test/level.dat', 4))
        @asynccontextmanager
        async def download_backup(path):
            server.log.append(f'download {path}')
            yield path
        runner.steps = Steps(
            hold_world=hold_world,
            upload=Uploads(),
            render=mock.AsyncMock(return_value={'completed': ['overworld'], 'failed': []}),
            download_backup=download_backup,
            put_backup_in_place=mock.AsyncMock(side_effect=lambda folder, path: server.log.append(f'restore {folder}')),
        )
        return runner, server

    return make


def test_requests_join_a_queued_operation(stub):
    async def scenario():
        runner, server = stub()
        runner.steps.upload.release.clear()
        first = runner.submit('backup', 'schedule')
        await runner.steps.upload.started.wait()  # first holds the upload lane

        second = runner.submit('backup', 'API')
        third = runner.submit('backup', 'player left')
        await wait_for(lambda: runner.lanes.upload.waiting())  # second has its snapshot and waits to upload
        fourth = runner.submit('backup', 'API')
        assert second is not first and third is second
        assert fourth is not second and fourth.state == 'queued'

        render = runner.submit('map_render', 'schedule')
        assert runner.submit('map_render', 'API') is render
        assert render.triggers == ['schedule', 'API']

        runner.steps.upload.release.set()
        for op in (first, second, fourth, render):
            assert (await op.wait()).state == 'succeeded', op.error
        assert second.triggers == ['API', 'player left']

    run(scenario())


def test_stop_waits_for_the_world_step_but_not_for_an_upload(stub):
    async def scenario():
        runner, server = stub()
        runner.steps.upload.release.clear()
        backup = runner.submit('backup', 'schedule')
        await runner.steps.upload.started.wait()

        stop = await asyncio.wait_for(runner.submit('stop', 'API').wait(), 2)
        assert stop.state == 'succeeded'
        assert backup.state == 'running' and backup.step == 'uploading'

        runner.steps.upload.release.set()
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
        runner.steps.render.return_value = {'completed': [], 'failed': ['overworld']}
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
        assert runner.steps.upload.seen[0]['worlds/Test/db/000005.ldb'] == 'abcdefgh'

    run(scenario())


def test_restore_backs_up_first_then_stops_restores_and_starts(stub):
    async def scenario():
        runner, server = stub()
        runner.steps.upload.release.clear()
        op = await runner.submit('restore', 'API', path='daily/Test_old.zip').wait()
        assert op.state == 'succeeded', op.error
        assert server.log == ['copy', 'download daily/Test_old.zip', 'stop', 'restore daily/Test_old.zip', 'start']

        # The restore did not wait for the "before" backup's upload: it is a backup operation of its own
        upload = runner.get(op.result['backup_before_restore'])
        assert upload.kind == 'backup' and upload.triggers == ['before restore'] and upload.state != 'succeeded'
        runner.steps.upload.release.set()
        assert (await upload.wait()).state == 'succeeded', upload.error
        assert runner.steps.upload.seen[0]['worlds/Test/level.dat'] == 'xyzw'
        assert runner.snapshots.pending_uploads() == []

    run(scenario())


def test_preemption_cancels_an_upload_and_it_is_retried_after_the_next_start(stub, tmp_path):
    async def scenario():
        runner, server = stub()
        runner.steps.upload.release.clear()
        op = runner.submit('backup', 'schedule')
        await runner.steps.upload.started.wait()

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

        with pytest.raises(OperationRefused, match='not running'):
            runner.submit('stop', 'API')  # already stopped: refused at once, not queued to fail
        assert runner.get(stop.id) is stop
        assert [op['id'] for op in runner.describe()['recent']][0] == stop.id

        start = runner.submit('start', 'API')
        stop_after = runner.submit('stop', 'API')  # stopped now, but the queued start comes first: accepted
        assert (await start.wait()).state == 'succeeded'
        assert (await stop_after.wait()).state == 'succeeded'

        assert (await runner.submit('start', 'API').wait()).state == 'succeeded'
        with pytest.raises(OperationRefused, match='already running'):
            runner.submit('start', 'API')

    run(scenario())


# Urgent stop


def blocking_copy(runner, server):
    """A world copy that never finishes on its own, like one stuck on save query."""
    @asynccontextmanager
    async def hold_world(srv, limits):
        server.log.append('copy')
        await asyncio.Event().wait()
        yield ()
    runner.steps.hold_world = hold_world


def test_urgent_stop_cancels_the_world_step_and_goes_first(stub):
    async def scenario():
        runner, server = stub()
        blocking_copy(runner, server)
        backup = runner.submit('backup', 'schedule')
        await wait_for(lambda: 'copy' in server.log)
        restart = runner.submit('restart', 'API')  # queued before the urgent stop

        stop = runner.submit('stop', 'API', urgent=True)
        assert (await asyncio.wait_for(stop.wait(), 2)).state == 'succeeded', stop.error
        assert stop.result == {'killed': False, 'cancelled': [backup.id, restart.id]}
        assert (await backup.wait()).state == 'cancelled'
        assert (await restart.wait()).state == 'cancelled'  # it would have started the server again
        assert server.log == ['copy', 'stop'] and not server.running

    run(scenario())


def test_urgent_stop_kills_a_server_that_does_not_exit(stub):
    async def scenario():
        runner, server = stub()
        runner.limits = Limits(urgent_stop=0.2)

        async def ignored():
            server.log.append('stop')
        server.stop = ignored

        op = await runner.submit('stop', 'API', urgent=True).wait()
        assert op.state == 'succeeded', op.error
        assert op.result == {'killed': True, 'cancelled': []}
        assert server.log == ['stop', 'kill'] and not server.running

    run(scenario())


def test_urgent_stop_kills_a_server_that_is_still_starting(stub):
    async def scenario():
        runner, server = stub()
        server.status = 'starting'
        op = await runner.submit('stop', 'API', urgent=True).wait()
        assert op.result == {'killed': True, 'cancelled': []}
        assert server.log == ['kill']

    run(scenario())


def test_urgent_stop_is_refused_during_an_update(stub):
    async def scenario():
        runner, server = stub()
        release = asyncio.Event()

        async def apply(back_up, restore_world):
            await release.wait()
            return UpdateResult(started_at=datetime.now(), outcome='up_to_date')
        runner.updates = SimpleNamespace(apply=apply)
        update = runner.submit('update', 'API')
        await wait_for(lambda: runner.lanes.world.holder is update)
        with pytest.raises(OperationRefused, match='update'):
            runner.submit('stop', 'API', urgent=True)
        assert not update.task.cancelled()
        release.set()
        assert (await update.wait()).state == 'succeeded', update.error

    run(scenario())


def test_stop_route_takes_urgent_and_answers_409_when_refused():
    from sanic.exceptions import SanicException
    from src.routes.controls import stop

    calls = []

    def submit(kind, trigger, **params):
        calls.append(params)
        if params.get('urgent'):
            raise OperationRefused('An update is changing the server files')
        return Operation(kind, params=params, triggers=[trigger])

    geode = SimpleNamespace(operations=SimpleNamespace(submit=submit))
    assert run(stop(SimpleNamespace(args={}), geode)).status == 202
    with pytest.raises(SanicException) as error:
        run(stop(SimpleNamespace(args={'urgent': 'true'}), geode))
    assert error.value.status_code == 409
    assert calls == [{}, {'urgent': True}]


def test_stop_server_urgently_stops_a_real_server_cleanly(live):
    async def scenario():
        runner, server = await live.make()
        assert await server_life.stop_urgently(server, 5) is False
        assert server.status == 'stopped' and not server.running
        assert commands(live.dir) == ['stop']

    run(scenario())


def test_an_update_backs_up_locally_rolls_back_from_it_and_uploads_it_after(stub):
    async def scenario():
        runner, server = stub()
        runner.steps.upload.release.clear()
        runner.steps.restore_snapshot = mock.AsyncMock(side_effect=lambda snapshot, path: server.log.append('put back'))

        async def apply(back_up, restore_world):
            backup = await back_up()
            await restore_world()  # the new version did not start
            return UpdateResult(started_at=datetime.now(), outcome='rolled_back', backup=backup, error='did not start')
        runner.updates = SimpleNamespace(apply=apply)

        update = await runner.submit('update', 'API').wait()
        assert update.state == 'failed' and 'rolled_back' in update.error
        assert server.log == ['copy', 'put back']  # from the local copy: nothing was downloaded

        upload = runner.find('backup')  # the update did not wait for its upload
        assert upload.triggers == ['before update'] and not upload.done.is_set()
        runner.steps.upload.release.set()
        assert (await upload.wait()).state == 'succeeded', upload.error

    run(scenario())


def test_a_failed_upload_is_kept_and_retried_after_the_next_successful_one(stub, alerts):
    async def scenario():
        runner, server = stub()
        uploads = runner.steps.upload
        down = {'network': True}

        async def upload(snapshot):
            if down['network']:
                raise OSError('network unreachable')
            return await uploads(snapshot)
        runner.steps.upload = upload

        failed = await runner.submit('backup', 'schedule').wait()
        assert failed.state == 'failed' and 'kept' in failed.error
        kept = runner.snapshots.pending_uploads()
        assert len(kept) == 1 and kept[0].upload_failed

        # A newer failure replaces it: at most one failed backup is kept
        await runner.submit('backup', 'schedule').wait()
        assert runner.snapshots.pending_uploads() != kept and len(runner.snapshots.pending_uploads()) == 1
        assert not kept[0].path.exists()
        kept = runner.snapshots.pending_uploads()

        # The network is back: the next backup succeeds and queues the kept one
        down['network'] = False
        assert (await runner.submit('backup', 'schedule').wait()).state == 'succeeded'
        retry = next(op for op in [*runner.active, *runner.history] if op.triggers == ['retrying a failed upload'])
        assert retry.params['snapshot'] is kept[0]
        assert (await retry.wait()).state == 'succeeded', retry.error
        assert runner.snapshots.pending_uploads() == []
        assert len(uploads.seen) == 2

    run(scenario())


def test_a_kept_backup_that_fails_again_is_dropped(stub, alerts):
    async def scenario():
        runner, server = stub()

        async def upload(snapshot):
            raise OSError('bucket gone')
        runner.steps.upload = upload

        await runner.submit('backup', 'schedule').wait()
        kept = runner.snapshots.pending_uploads()[0]

        # Geode restarts: the kept backup is retried at start, fails again, and is dropped
        runner, server = stub()
        runner.steps.upload = upload
        runner.retry_pending_uploads()
        retry = runner.find('backup')
        assert (await retry.wait()).state == 'failed' and 'dropped' in retry.error
        assert runner.snapshots.pending_uploads() == []
        assert kept.path.exists()  # still the latest snapshot

        runner.steps.upload = Uploads()
        assert (await runner.submit('backup', 'schedule').wait()).state == 'succeeded'
        assert not kept.path.exists()  # deleted once a newer snapshot exists

    run(scenario())


def test_an_operation_cancelled_before_it_starts_is_closed_and_releases_its_snapshot(stub):
    async def scenario():
        runner, server = stub()
        runner.steps.upload.release.clear()
        first = runner.submit('backup', 'schedule')
        await runner.steps.upload.started.wait()
        await runner.cancel_all()
        snapshot = runner.snapshots.pending_uploads()[0]
        assert snapshot.refs == 0 and not snapshot.uploading

        runner.retry_pending_uploads()
        retry = runner.find('backup')
        assert snapshot.refs == 1 and snapshot.uploading
        retry.task.cancel()  # before its task ever ran
        await asyncio.sleep(0)
        assert (await asyncio.wait_for(retry.wait(), 1)).state == 'cancelled'
        assert runner.active == [] and runner.history[-1] is retry
        assert snapshot.refs == 0 and not snapshot.uploading and snapshot.pending_upload
        assert first.state == 'cancelled'

    run(scenario())


def test_an_upload_finishing_during_a_restore_does_not_take_its_before_backup(stub):
    async def scenario():
        runner, server = stub()
        uploads = runner.steps.upload
        uploads.release.clear()
        first = runner.submit('backup', 'schedule')
        await uploads.started.wait()  # holds the upload lane

        restore_started = asyncio.Event()
        finish_restore = asyncio.Event()

        async def put_backup_in_place(folder, server_path):
            restore_started.set()
            await finish_restore.wait()
        runner.steps.put_backup_in_place = put_backup_in_place

        restore = runner.submit('restore', 'API', path='daily/Test_old.zip')
        await restore_started.wait()  # its "before" backup exists and is not uploaded yet
        uploads.release.set()
        assert (await first.wait()).state == 'succeeded'
        await asyncio.sleep(0.05)
        assert runner.find('backup') is None  # the finished upload did not queue the restore's backup

        finish_restore.set()
        assert (await restore.wait()).state == 'succeeded', restore.error
        upload = runner.get(restore.result['backup_before_restore'])
        assert (await upload.wait()).state == 'succeeded', upload.error
        assert len(uploads.seen) == 2
        assert all(s.refs == 0 for s in runner.snapshots.snapshots)

    run(scenario())


def test_a_cancelled_restore_releases_its_before_backup_for_the_next_start(stub):
    async def scenario():
        runner, server = stub()
        restoring = asyncio.Event()

        async def put_backup_in_place(folder, server_path):
            restoring.set()
            await asyncio.Event().wait()
        runner.steps.put_backup_in_place = put_backup_in_place
        restore = runner.submit('restore', 'API', path='daily/Test_old.zip')
        await restoring.wait()
        await runner.cancel_all()
        assert restore.state == 'cancelled'
        before = runner.snapshots.latest()
        assert before.refs == 0 and not before.uploading and before.pending_upload
        assert runner.find('backup') is None  # uploaded after the next start instead

    run(scenario())


def test_a_failed_restore_still_uploads_its_before_backup(stub, alerts):
    async def scenario():
        runner, server = stub()
        @asynccontextmanager
        async def missing(path):
            raise OSError('backup not found')
            yield
        runner.steps.download_backup = missing
        restore = await runner.submit('restore', 'API', path='daily/missing.zip').wait()
        assert restore.state == 'failed'
        assert server.log == ['copy'] and server.running  # a missing backup changed nothing: never stopped
        upload = next(op for op in [*runner.active, *runner.history] if op.triggers == ['before restore'])
        assert (await upload.wait()).state == 'succeeded', upload.error
        assert all(s.refs == 0 for s in runner.snapshots.snapshots)

    run(scenario())


def test_a_render_after_a_restore_takes_a_new_snapshot(stub):
    async def scenario():
        runner, server = stub(changed=False)  # nobody plays
        assert (await runner.submit('restore', 'API', path='daily/Test_old.zip').wait()).state == 'succeeded'
        assert runner.copies == 1  # the "before" backup: the world as it was before the restore
        assert (await runner.submit('map_render', 'schedule').wait()).state == 'succeeded'
        assert runner.copies == 2  # not the pre-restore snapshot

    run(scenario())


def test_a_slow_failure_alert_does_not_hold_the_operation_open(stub, alerts):
    async def scenario():
        runner, server = stub()
        runner.limits = Limits(alert=0.2)

        async def hang(*args):
            await asyncio.sleep(60)
        alerts.side_effect = hang
        runner.steps.render.return_value = {'completed': [], 'failed': ['overworld']}
        op = runner.submit('map_render', 'API')  # fails
        await asyncio.wait_for(op.wait(), 1)
        assert op.state == 'failed' and op not in runner.active
        await asyncio.wait_for(op.task, 1)  # and the alert gives up after limits.alert

    run(scenario())


def test_the_last_lifecycle_request_wins(stub):
    async def scenario():
        runner, server = stub()
        blocking_copy(runner, server)
        backup = runner.submit('backup', 'schedule')  # holds the world lane, so the next ones queue
        await wait_for(lambda: 'copy' in server.log)
        stop = runner.submit('stop', 'API')
        start = runner.submit('start', 'API')
        again = runner.submit('stop', 'API')
        assert again is not stop  # joining the first stop would leave the server started
        assert runner.submit('stop', 'API') is again  # nothing queued after it: joins

        backup.task.cancel()
        for op in (stop, start, again):
            await op.wait()
        assert not server.running

    run(scenario())
