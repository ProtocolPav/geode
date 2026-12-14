import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

from src.operations.activity import ActivityTracker


def run(coro):
    return asyncio.run(coro)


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


def test_a_world_change_without_players_counts_as_changed():
    from datetime import datetime, timedelta
    from types import SimpleNamespace
    from src.operations.activity import ActivityTracker

    now = [datetime(2026, 1, 1, 12)]
    tracker = ActivityTracker(SimpleNamespace(status='started'), clock=lambda: now[0])
    snapshot_time = now[0] + timedelta(minutes=1)
    now[0] += timedelta(minutes=5)
    assert not tracker.changed_since(snapshot_time)
    tracker.world_changed()
    assert tracker.changed_since(snapshot_time)
