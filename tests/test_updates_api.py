import asyncio
import json
from datetime import datetime
from types import SimpleNamespace
from unittest import mock

import pytest
from sanic.exceptions import SanicException

from src.models.updates import UpdateStatus
from src.routes.updates import apply_update, update_status
from src.updates import UpdateManager, UpdateResult


def make_geode(available=None):
    runtime = SimpleNamespace(
        name='endstone', supports_rollback=True,
        installed_versions=mock.AsyncMock(return_value={'minecraft': '26.70', 'endstone': '0.11.17', 'endweave': '0.7.0'}),
        available_update=mock.AsyncMock(return_value=available),
        pinned_versions=lambda: {'endweave': '0.7.0'},
    )
    geode = SimpleNamespace(server=SimpleNamespace(runtime=runtime))
    geode.updates = UpdateManager(geode)
    return geode


def test_status():
    geode = make_geode({'endstone': '0.11.18'})
    geode.updates.last_result = UpdateResult(started_at=datetime(2026, 12, 13), outcome='rolled_back',
                                             target={'endstone': '0.11.18'}, error='did not start')
    body = json.loads(asyncio.run(update_status(None, geode)).body)
    assert body['available'] == {'endstone': '0.11.18'}
    assert body['pinned'] == {'endweave': '0.7.0'}
    assert body['installed']['endstone'] == '0.11.17'
    assert body['last_result']['outcome'] == 'rolled_back'
    assert body['in_progress'] is False


def test_apply_runs_in_background_and_refuses_a_second():
    async def scenario():
        geode = make_geode()
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_apply():
            async with geode.updates.lock:
                started.set()
                await release.wait()
        geode.updates.apply = slow_apply

        response = await apply_update(None, geode)
        assert response.status == 202
        await started.wait()

        with pytest.raises(SanicException) as error:
            await apply_update(None, geode)
        assert error.value.status_code == 409
        release.set()

    asyncio.run(scenario())


def test_schema_builds():
    assert 'application/json' in UpdateStatus.doc_schema()
