from unittest import mock

import pytest

from src.server import BedrockServer


@pytest.fixture
def relay():
    """Stub out Nexuscore and Discord relays and the Unmined install for tests that run a server process."""
    with mock.patch('src.server.RelayHandler') as relay, \
         mock.patch.object(BedrockServer, 'disconnect_all', mock.AsyncMock()), \
         mock.patch('src.server.installation.ensure_unmined', mock.AsyncMock()), \
         mock.patch.object(BedrockServer, 'api') as api:
        api.get = mock.AsyncMock()
        relay.relay_start = mock.AsyncMock()
        relay.relay_stop = mock.AsyncMock()
        relay.relay_crash = mock.AsyncMock()
        yield relay
