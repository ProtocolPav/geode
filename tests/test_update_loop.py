import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

import pytest

from src.geode import Geode
from src.operations.context import Limits


class Operations:
    """Stand-in for OperationRunner: records what is submitted."""

    def __init__(self):
        self.activity = SimpleNamespace(start=lambda: None, empty_since=None)
        self.limits = Limits()
        self.submitted = []
        self.retried = False

    def submit(self, kind, trigger, **params):
        self.submitted.append(kind)
        return SimpleNamespace(kind=kind)

    def find(self, kind):
        return None

    def retry_pending_uploads(self):
        self.retried = True


@pytest.fixture
def geode():
    async def make():
        server = SimpleNamespace(status='started', running=True, emit=mock.Mock())
        return Geode(server=server, operations=Operations())

    g = asyncio.run(make())
    g.updates.available_update = mock.AsyncMock(return_value={'minecraft': '1.26.80.1'})
    return g


def run(coro):
    return asyncio.run(coro)


def test_not_empty_does_not_update(geode):
    geode.operations.activity.empty_since = None
    run(geode.update_if_empty_loop())
    assert geode.operations.submitted == []


def test_waits_twenty_minutes(geode):
    geode.operations.activity.empty_since = datetime.now() - timedelta(minutes=5)
    run(geode.update_if_empty_loop())
    assert geode.operations.submitted == []


def test_updates_after_twenty_empty_minutes(geode):
    geode.operations.activity.empty_since = datetime.now() - timedelta(minutes=21)
    run(geode.update_if_empty_loop())
    assert geode.operations.submitted == ['update']


def test_no_update_available(geode):
    geode.operations.activity.empty_since = datetime.now() - timedelta(minutes=21)
    geode.updates.available_update.return_value = None
    run(geode.update_if_empty_loop())
    assert geode.operations.submitted == []


def test_not_while_an_update_is_queued(geode):
    geode.operations.activity.empty_since = datetime.now() - timedelta(minutes=21)
    geode.operations.find = lambda kind: object() if kind == 'update' else None
    run(geode.update_if_empty_loop())
    assert geode.operations.submitted == []


def test_only_while_started(geode):
    geode.server.status = 'stopping'
    geode.operations.activity.empty_since = datetime.now() - timedelta(minutes=21)
    run(geode.update_if_empty_loop())
    assert geode.operations.submitted == []


@pytest.fixture
def starting(geode):
    geode.server.status = 'stopped'
    geode.server.running = False
    geode.config['updates'] = {'auto_update_on_start': True}
    return geode


def test_start_queues_a_pending_update_before_the_start(starting):
    run(starting.start_server())
    assert starting.operations.submitted == ['update', 'start']
    assert starting.operations.retried


def test_start_without_auto_update_only_starts(starting):
    starting.config['updates']['auto_update_on_start'] = False
    run(starting.start_server())
    starting.updates.available_update.assert_not_called()
    assert starting.operations.submitted == ['start']


def test_start_still_starts_when_the_update_check_fails(starting):
    starting.updates.available_update.side_effect = OSError('offline')
    run(starting.start_server())
    assert starting.operations.submitted == ['start']


def test_scheduled_backups_and_renders_only_while_started(geode):
    run(geode.backup_loop())
    run(geode.map_render_loop())
    assert geode.operations.submitted == ['backup', 'map_render']

    geode.operations.submitted.clear()
    geode.server.status = 'stopped'
    run(geode.backup_loop())
    run(geode.map_render_loop())
    assert geode.operations.submitted == []


def test_preemption_cancels_announces_then_stops(geode):
    order = []
    geode.operations.cancel_all = mock.AsyncMock(side_effect=lambda: order.append('cancel'))
    geode.server.announce_preemption = mock.AsyncMock(side_effect=lambda: order.append('announce'))

    async def stop(server, timeout):
        order.append(f'stop {timeout}s')
        return True  # had to kill

    with mock.patch('src.geode.server_life.stop_urgently', stop):
        run(geode.preempt())
    assert order == ['cancel', 'announce', 'stop 15s']
