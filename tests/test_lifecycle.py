import asyncio
from types import SimpleNamespace
import os
from pathlib import Path
from unittest import mock

import pytest

from src.runtimes.base import ServerRuntime
from src.server import BedrockServer

# A stand-in server: starts a child process (like Endstone's launcher starting bedrock_server),
# reports it started, then exits 0 on "stop" or 3 on "crash".
FAKE_SERVER = r'''
sleep 300 &
echo $! > child.pid
echo "Server started."
while read -r line; do
  case "$line" in
    stop) echo "Quit correctly"; kill $(cat child.pid); exit 0 ;;
    crash) echo "boom" >&2; exit 3 ;;
  esac
done
'''


class FakeRuntime(ServerRuntime):
    name = 'fake'

    async def prepare(self) -> None:
        pass

    def command(self) -> list[str]:
        return ['sh', '-c', FAKE_SERVER]

    def version(self) -> str | None:
        return '1.0.0'

    def message(self, raw: str) -> str:
        return raw

    async def installed_versions(self):
        return {'minecraft': '1.0.0'}

    def pinned_versions(self):
        return {}

    async def available_update(self):
        return None

    async def install_versions(self, versions):
        pass


async def wait_for(predicate, timeout=5):
    for _ in range(int(timeout / 0.05)):
        if predicate():
            return
        await asyncio.sleep(0.05)
    raise AssertionError('timed out')


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # A zombie still answers signal 0 until reaped by its (now gone) parent's init
    stat = Path(f'/proc/{pid}/stat')
    return stat.exists() and stat.read_text().split()[2] != 'Z'


def make_server(tmp_path) -> BedrockServer:
    (tmp_path / 'server.properties').write_text('level-name=Test\n')
    server = BedrockServer(FakeRuntime(tmp_path))
    server.status = 'stopped'
    return server


def test_stop_is_not_a_crash(tmp_path, relay):
    async def scenario():
        server = make_server(tmp_path)
        await server.start()
        await wait_for(lambda: server.status == 'started')
        relay.relay_start.assert_awaited_with(mock.ANY, '1.0.0')

        await server.stop()
        await wait_for(lambda: server.status == 'stopped' and relay.relay_stop.await_count)
        relay.relay_crash.assert_not_awaited()

    asyncio.run(scenario())


def test_unexpected_non_zero_exit_is_a_crash(tmp_path, relay):
    async def scenario():
        server = make_server(tmp_path)
        await server.start()
        await wait_for(lambda: server.status == 'started')

        await server.send_command('crash')
        await wait_for(lambda: relay.relay_crash.await_count)
        assert server.status == 'stopped'
        assert not server.running

    asyncio.run(scenario())


def test_kill_takes_the_whole_process_group(tmp_path, relay):
    async def scenario():
        server = make_server(tmp_path)
        await server.start()
        await wait_for(lambda: (tmp_path / 'child.pid').exists() and server.status == 'started')
        child = int((tmp_path / 'child.pid').read_text())
        assert alive(child)

        await server.kill()
        assert server.status == 'stopped'
        await wait_for(lambda: not alive(child))
        await wait_for(lambda: relay.relay_stop.await_count)
        relay.relay_crash.assert_not_awaited()

    asyncio.run(scenario())


def test_can_start_again_after_crash(tmp_path, relay):
    async def scenario():
        server = make_server(tmp_path)
        await server.start()
        await wait_for(lambda: server.status == 'started')
        await server.send_command('crash')
        await wait_for(lambda: server.status == 'stopped' and not server.running)

        await server.start()
        await wait_for(lambda: server.status == 'started')
        await server.kill()

    asyncio.run(scenario())


def test_preemption_announcement_cannot_hang_on_nexuscore(tmp_path, relay):
    async def scenario():
        server = make_server(tmp_path)
        await server.start()
        await wait_for(lambda: server.status == 'started')

        async def hang(*args, **kwargs):
            await asyncio.sleep(60)
        relay.relay_preemption = hang
        server.online_players = hang
        server.api = SimpleNamespace(get=hang)  # even fetching the Nexuscore token hangs

        await asyncio.wait_for(server.announce_preemption(timeout=0.2), 2)
        assert server.status == 'started'  # stopping is Geode.preempt's job
        await server.kill()

    asyncio.run(scenario())


def test_a_cancelled_start_finishes_the_install_first(tmp_path, relay):
    async def scenario():
        server = make_server(tmp_path)
        installing = asyncio.Event()
        installed = []

        async def prepare():
            installing.set()
            await asyncio.sleep(0.2)  # e.g. uv pip install
            installed.append(True)
        server.runtime.prepare = prepare

        start = asyncio.create_task(server.start())
        await installing.wait()
        start.cancel()
        try:
            await start
        except asyncio.CancelledError:
            pass
        assert installed == [True]  # not cut off halfway
        assert server.status == 'stopped' and not server.running

    asyncio.run(scenario())
