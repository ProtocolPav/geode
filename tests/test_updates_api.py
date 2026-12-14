import asyncio
import json
from datetime import datetime
from types import SimpleNamespace
from unittest import mock

import pytest

from src.models.updates import UpdateStatus
from src.routes.updates import apply_update, update_status
from src.updates import UpdateManager, UpdateResult


def make_geode(available=None):
    runtime = SimpleNamespace(
        name='endstone',
        installed_versions=mock.AsyncMock(return_value={'minecraft': '26.70', 'endstone': '0.11.17'}),
        available_update=mock.AsyncMock(return_value=available),
        pinned_versions=lambda: {},
    )
    extensions = SimpleNamespace(
        settings=[],
        installed_versions=mock.AsyncMock(return_value={'amethyst': '2.20.1'}),
        available_update=mock.AsyncMock(return_value=None),
        pinned_versions=lambda: {'amethyst': '2.20.1'},
    )
    geode = SimpleNamespace(server=SimpleNamespace(runtime=runtime, extensions=extensions),
                            operations=SimpleNamespace(find=lambda kind: None))
    geode.updates = UpdateManager(geode)
    return geode


def test_status():
    geode = make_geode({'endstone': '0.11.18'})
    geode.updates.last_result = UpdateResult(started_at=datetime(2026, 12, 13), outcome='rolled_back',
                                             target={'endstone': '0.11.18'}, error='did not start')
    body = json.loads(asyncio.run(update_status(None, geode)).body)
    assert body['available'] == {'endstone': '0.11.18'}
    assert body['pinned'] == {'amethyst': '2.20.1'}
    assert body['installed']['amethyst'] == '2.20.1'
    assert body['installed']['endstone'] == '0.11.17'
    assert body['last_result']['outcome'] == 'rolled_back'
    assert body['in_progress'] is False


def test_apply_queues_an_update_and_a_second_request_joins_it(tmp_path):
    async def scenario():
        from src.operations.runner import OperationRunner
        from src.operations.snapshots import SnapshotStore

        geode = make_geode()
        geode.operations = OperationRunner(geode.server, geode.updates, SimpleNamespace(describe=lambda: {}),
                                           SnapshotStore(tmp_path))
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_apply(back_up, restore_world):
            started.set()
            await release.wait()
            return UpdateResult(started_at=datetime.now(), outcome='updated')
        geode.updates.apply = slow_apply

        response = await apply_update(None, geode)
        assert response.status == 202
        first = json.loads(response.body)
        assert first['kind'] == 'update'
        await started.wait()

        second = json.loads((await apply_update(None, geode)).body)
        assert second['id'] == first['id']
        assert second['triggers'] == ['API', 'API']

        release.set()
        op = await geode.operations.get(first['id']).wait()
        assert op.state == 'succeeded'
        assert op.result['outcome'] == 'updated'

    asyncio.run(scenario())


def test_schema_builds():
    assert 'application/json' in UpdateStatus.doc_schema()


def test_extensions_list_adds_load_problems_once_the_startup_log_is_complete():
    from src.routes.extensions import list_extensions
    managed = [{'name': 'amethyst', 'kind': 'addon', 'source': {'github': 'o/a', 'asset': '*.zip'}, 'enabled': True,
                'strict': False, 'pinned': None, 'installed': '2.20.1', 'state': 'installed'}]
    extensions = SimpleNamespace(
        describe=mock.AsyncMock(side_effect=lambda: {'level': 'Everthorn', 'managed': [dict(m) for m in managed],
                                                       'unmanaged': []}),
        load_problems=mock.AsyncMock(return_value={'amethyst': ['not in the pack stack']}))
    server = SimpleNamespace(extensions=extensions, running=True, startup_log=['x'],
                             startup_log_complete=lambda: False)
    geode = SimpleNamespace(server=server)

    body = json.loads(asyncio.run(list_extensions(None, geode)).body)
    assert body['managed'][0]['load_problems'] is None  # still starting

    server.startup_log_complete = lambda: True
    body = json.loads(asyncio.run(list_extensions(None, geode)).body)
    assert body['managed'][0]['load_problems'] == ['not in the pack stack']
    assert body['level'] == 'Everthorn'


def test_a_queued_update_is_in_progress():
    geode = make_geode()
    geode.operations = SimpleNamespace(find=lambda kind: SimpleNamespace(kind=kind) if kind == 'update' else None)
    body = json.loads(asyncio.run(update_status(None, geode)).body)
    assert body['in_progress'] is True


def test_a_cancelled_update_says_so():
    async def scenario():
        geode = make_geode({'endstone': '0.11.18'})

        async def back_up():
            await asyncio.Event().wait()  # preempted while backing up
        task = asyncio.create_task(geode.updates.apply(back_up, mock.AsyncMock()))
        await asyncio.sleep(0.05)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        assert geode.updates.last_result.outcome == 'cancelled'

    asyncio.run(scenario())


def test_info_status_lists_running_operations():
    from src.routes.info import status
    geode = SimpleNamespace(server=SimpleNamespace(status='started'), operations=SimpleNamespace(active=[
        SimpleNamespace(kind='backup', state='running'), SimpleNamespace(kind='map_render', state='queued')]))
    body = json.loads(asyncio.run(status(None, geode)).body)
    assert body == {'status': 'started', 'running': ['backup']}
