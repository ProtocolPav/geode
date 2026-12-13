import asyncio
from datetime import datetime, timedelta
from unittest import mock

import pytest

from src.geode import Geode


@pytest.fixture
def geode():
    async def make():
        return Geode()

    g = asyncio.run(make())
    g.server.status = 'started'
    g.updates.apply = mock.AsyncMock()
    g.server.online_players = mock.AsyncMock(return_value=[])
    g.server.runtime.available_update = mock.AsyncMock(return_value={'minecraft': '1.26.80.1'})
    return g


def run(coro):
    return asyncio.run(coro)


def test_players_online_reset_the_timer(geode):
    geode.empty_since = datetime.now() - timedelta(hours=1)
    geode.server.online_players.return_value = ['someone']
    run(geode.update_if_empty_loop())
    assert geode.empty_since is None
    geode.updates.apply.assert_not_called()


def test_waits_twenty_minutes(geode):
    run(geode.update_if_empty_loop())
    assert geode.empty_since is not None
    run(geode.update_if_empty_loop())
    geode.updates.apply.assert_not_called()


def test_updates_after_twenty_empty_minutes(geode):
    geode.empty_since = datetime.now() - timedelta(minutes=21)
    run(geode.update_if_empty_loop())
    geode.updates.apply.assert_called_once()
    assert geode.empty_since is None


def test_no_update_available(geode):
    geode.empty_since = datetime.now() - timedelta(minutes=21)
    geode.server.runtime.available_update.return_value = None
    run(geode.update_if_empty_loop())
    geode.updates.apply.assert_not_called()


def test_only_while_started(geode):
    geode.server.status = 'backup'
    geode.empty_since = datetime.now() - timedelta(minutes=21)
    run(geode.update_if_empty_loop())
    assert geode.empty_since is None
    geode.updates.apply.assert_not_called()


@pytest.fixture
def starting(geode):
    geode.server.status = 'stopped'
    geode.server.start = mock.AsyncMock()
    geode.config['updates'] = {'auto_update_on_start': True}
    return geode


def test_start_applies_a_pending_update_through_the_manager(starting):
    async def apply():
        starting.server.status = 'started'
    starting.updates.apply.side_effect = apply
    with mock.patch.object(type(starting.server), 'running', new_callable=mock.PropertyMock,
                           side_effect=lambda: starting.server.status == 'started'):
        run(starting.start_server())
    starting.updates.apply.assert_called_once()
    starting.server.start.assert_not_called()


def test_start_without_auto_update_only_starts(starting):
    starting.config['updates']['auto_update_on_start'] = False
    run(starting.start_server())
    starting.server.runtime.available_update.assert_not_called()
    starting.server.start.assert_called_once()


def test_start_still_starts_when_the_update_check_fails(starting):
    starting.server.runtime.available_update.side_effect = OSError('offline')
    run(starting.start_server())
    starting.server.start.assert_called_once()


def test_a_failed_start_is_logged_not_raised(starting):
    starting.server.start.side_effect = RuntimeError('pin older than installed')
    run(starting.start_server())
