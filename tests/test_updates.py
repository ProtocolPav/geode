import os
import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from src.operations.context import Limits

from src.runtimes.base import ServerRuntime
from src.server import BedrockServer
from src.updates import UpdateInProgress, UpdateManager

RUNNING_SERVER = 'echo "Server started."; while read -r line; do [ "$line" = stop ] && exit 0; done'
BROKEN_SERVER = 'echo "Segmentation fault"; exit 3'


class VersionedRuntime(ServerRuntime):
    """A stand-in for Endstone: its 'install' rewrites the server files; version 'broken' does not start."""
    name = 'versioned'
    rollback_files = ('bedrock_server', 'version.txt', 'behavior_packs')

    def __init__(self, server_dir: Path, update: dict | None):
        super().__init__(server_dir)
        self.installed = {'endstone': '1.0'}
        self.update = update
        self.installs = []
        self.write_files('1.0')

    def write_files(self, version: str):
        (self.server_dir / 'bedrock_server').write_text(f'binary {version}')
        (self.server_dir / 'version.txt').write_text(version)
        (self.server_dir / 'behavior_packs').mkdir(exist_ok=True)
        (self.server_dir / 'behavior_packs' / 'vanilla.json').write_text(version)

    async def prepare(self) -> None:
        pass

    def command(self) -> list[str]:
        return ['sh', '-c', BROKEN_SERVER if self.installed['endstone'] == 'broken' else RUNNING_SERVER]

    def version(self) -> str | None:
        return (self.server_dir / 'version.txt').read_text()

    def message(self, raw: str) -> str:
        return raw

    async def installed_versions(self):
        return {'minecraft': self.version(), **self.installed}

    async def available_update(self):
        return self.update

    def pinned_versions(self):
        return {}

    async def install_versions(self, versions):
        self.installs.append(dict(versions))
        self.installed.update(versions)
        if 'endstone' in versions:
            self.write_files(versions['endstone'])  # like the launcher installing another BDS


class ReinstallRuntime(VersionedRuntime):
    """A stand-in for BDS: no snapshot, rollback reinstalls the previous version."""
    rollback_files = ()


class Extensions:
    """Stand-in for ExtensionManager: one addon, 'amethyst', at version 1."""

    def __init__(self, update=None, problems=None, strict=False, configured=False):
        self.settings = [SimpleNamespace(name='amethyst', strict=strict)] if configured or update or problems else []
        self.version = '1'
        self.update = update
        self.problems = problems or {}
        self.installs = []
        self.checked_lines = None

    def active(self):
        return self.settings

    def get(self, name):
        return next(e for e in self.settings if e.name == name)

    async def prepare(self):
        pass

    async def installed_versions(self):
        return {'amethyst': self.version} if self.settings else {}

    def pinned_versions(self):
        return {}

    async def available_update(self):
        return self.update

    async def install_versions(self, versions, best_effort=False):
        self.installs.append(dict(versions))
        self.version = versions.get('amethyst', self.version)
        return []

    async def load_problems(self, lines):
        self.checked_lines = list(lines)
        return self.problems if self.version != '1' else {}


@pytest.fixture
def setup(tmp_path, relay):
    server_dir = tmp_path / 'server'
    server_dir.mkdir()
    (server_dir / 'server.properties').write_text('level-name=Test\n')

    def make(update, cls=VersionedRuntime, extensions=None):
        runtime = cls(server_dir, update)
        server = BedrockServer(runtime, extensions or Extensions())
        server.status = 'stopped'
        geode = SimpleNamespace(server=server)
        manager = UpdateManager(geode, snapshot_dir=tmp_path / 'snapshot', limits=Limits(start=5), load_check_delay=0)
        return manager, runtime, server

    backup = SimpleNamespace(error=None, server_running=None)

    async def back_up():
        # The update operation backs up through save hold or from disk; here only the order matters
        backup.server_running = backup.server.running
        if backup.error:
            raise backup.error
        return '../server/backups/hourly/Test_before_update.zip'

    def make_and_track(*args, **kwargs):
        manager, runtime, server = make(*args, **kwargs)
        backup.server = server
        return manager, runtime, server

    back_up_mock = mock.AsyncMock(side_effect=back_up)
    restoration = mock.AsyncMock()  # puts the backup's world back

    async def apply(manager):
        return await manager.apply(back_up_mock, restoration)

    yield SimpleNamespace(make=make_and_track, apply=apply, backup=backup, back_up=back_up_mock,
                          restoration=restoration, dir=server_dir)


async def finish(server):
    if server.running:
        await server.kill()


def test_nothing_to_update(setup):
    manager, runtime, server = setup.make(None)
    result = asyncio.run(setup.apply(manager))
    assert result.outcome == 'up_to_date'
    assert runtime.installs == []


def test_update_from_stopped(setup):
    async def scenario():
        manager, runtime, server = setup.make({'endstone': '2.0'})
        result = await setup.apply(manager)
        try:
            assert result.outcome == 'updated', result.error
            assert server.status == 'started'
            assert runtime.installed['endstone'] == '2.0'
            assert result.previous['endstone'] == '1.0'
            assert result.backup == '../server/backups/hourly/Test_before_update.zip'
            setup.back_up.assert_awaited_once()
        finally:
            await finish(server)

    asyncio.run(scenario())


def test_failed_start_rolls_back(setup):
    async def scenario():
        manager, runtime, server = setup.make({'endstone': 'broken'})
        result = await setup.apply(manager)
        try:
            assert result.outcome == 'rolled_back', result.error
            assert 'did not start' in result.error
            # previous versions reinstalled, server files restored from the snapshot, world restored
            assert runtime.installs == [{'endstone': 'broken'}, {'endstone': '1.0'}]
            assert (setup.dir / 'bedrock_server').read_text() == 'binary 1.0'
            assert (setup.dir / 'behavior_packs' / 'vanilla.json').read_text() == '1.0'
            setup.restoration.assert_awaited_once_with()
            assert server.status == 'started'
        finally:
            await finish(server)

    asyncio.run(scenario())


def test_runtime_without_snapshot_rolls_back_by_reinstalling(setup, tmp_path):
    async def scenario():
        manager, runtime, server = setup.make({'endstone': 'broken'}, ReinstallRuntime)
        result = await setup.apply(manager)
        try:
            assert result.outcome == 'rolled_back', result.error
            assert not (tmp_path / 'snapshot').exists()
            assert runtime.installs == [{'endstone': 'broken'}, {'endstone': '1.0'}]
            assert (setup.dir / 'bedrock_server').read_text() == 'binary 1.0'
            setup.restoration.assert_awaited_once_with()
            assert server.status == 'started'
        finally:
            await finish(server)

    asyncio.run(scenario())


def test_failed_backup_changes_nothing(setup):
    async def scenario():
        manager, runtime, server = setup.make({'endstone': '2.0'})
        setup.backup.error = OSError('disk full')
        result = await setup.apply(manager)
        assert result.outcome == 'failed'
        assert 'disk full' in result.error
        assert runtime.installs == []
        assert (setup.dir / 'bedrock_server').read_text() == 'binary 1.0'

    asyncio.run(scenario())


def test_running_server_is_backed_up_live_then_stopped(setup):
    async def scenario():
        manager, runtime, server = setup.make({'endstone': '2.0'})
        await server.start()
        for _ in range(50):
            if server.status == 'started':
                break
            await asyncio.sleep(0.1)

        result = await setup.apply(manager)
        try:
            assert result.outcome == 'updated', result.error
            assert setup.backup.server_running, 'backed up before the server was stopped'
            setup.back_up.assert_awaited_once()
            assert runtime.installed['endstone'] == '2.0'
            assert server.status == 'started'
        finally:
            await finish(server)

    asyncio.run(scenario())


def test_one_update_at_a_time(setup):
    async def scenario():
        manager, runtime, server = setup.make({'endstone': '2.0'})
        async with manager.lock:
            with pytest.raises(UpdateInProgress):
                await setup.apply(manager)

    asyncio.run(scenario())


def test_snapshot_and_restore_never_touch_a_mounted_pack(setup, tmp_path):
    """A pack bind-mounted into behavior_packs/ (as Amethyst is in docker compose) belongs to the host."""
    manager, runtime, server = setup.make(None)
    mounted = setup.dir / 'behavior_packs' / 'amethyst'
    mounted.mkdir()
    (mounted / 'manifest.json').write_text('host file')
    ismount = lambda p: os.fspath(p) == os.fspath(mounted)

    with mock.patch('src.operations.steps.server_files.is_mount', side_effect=ismount):
        manager._snapshot()
        assert not (tmp_path / 'snapshot' / 'behavior_packs' / 'amethyst').exists()
        assert (tmp_path / 'snapshot' / 'behavior_packs' / 'vanilla.json').exists()

        runtime.write_files('2.0')
        manager._restore_snapshot()

    assert (mounted / 'manifest.json').read_text() == 'host file'
    assert (setup.dir / 'behavior_packs' / 'vanilla.json').read_text() == '1.0'


def test_is_mount_reads_the_kernel_mount_table(tmp_path):
    from src.operations.steps.server_files import is_mount
    bind = tmp_path / 'with space'
    bind.mkdir()
    table = f'36 35 98:0 /pack {str(bind).replace(" ", chr(92) + "040")} rw - ext4 /dev/sda1 rw\n'
    with mock.patch('src.operations.steps.server_files.Path.read_text', return_value=table):
        assert is_mount(bind)  # same filesystem, so os.path.ismount alone would miss it
        assert not is_mount(tmp_path)


def test_extension_updates_are_part_of_the_version_set(setup):
    async def scenario():
        extensions = Extensions(update={'amethyst': '2'})
        manager, runtime, server = setup.make(None, extensions=extensions)
        assert await manager.available_update() == {'amethyst': '2'}
        result = await setup.apply(manager)
        try:
            assert result.outcome == 'updated', result.error
            assert result.previous == {'minecraft': '1.0', 'endstone': '1.0', 'amethyst': '1'}
            assert runtime.installs == []  # the runtime is not touched
            assert extensions.installs == [{'amethyst': '2'}]
            assert 'Server started.' in extensions.checked_lines
            assert result.warnings == []
        finally:
            await finish(server)

    asyncio.run(scenario())


def test_runtime_update_still_runs_the_plugin_check(setup):
    async def scenario():
        extensions = Extensions(configured=True)
        manager, runtime, server = setup.make({'endstone': '2.0'}, extensions=extensions)
        result = await setup.apply(manager)
        try:
            assert result.outcome == 'updated', result.error
            assert extensions.installs == [{}]
        finally:
            await finish(server)

    asyncio.run(scenario())


def test_strict_extension_that_does_not_load_rolls_back(setup):
    async def scenario():
        extensions = Extensions(update={'amethyst': '2'}, problems={'amethyst': ['not in the pack stack']}, strict=True)
        manager, runtime, server = setup.make(None, extensions=extensions)
        result = await setup.apply(manager)
        try:
            assert result.outcome == 'rolled_back', result.error
            assert 'amethyst did not load' in result.error
            assert result.warnings == ['amethyst: not in the pack stack']
            assert extensions.installs == [{'amethyst': '2'}, {'amethyst': '1'}]
            setup.restoration.assert_awaited_once_with()
            assert server.status == 'started'
        finally:
            await finish(server)

    asyncio.run(scenario())


def test_extension_that_does_not_load_is_reported(setup):
    async def scenario():
        extensions = Extensions(update={'amethyst': '2'}, problems={'amethyst': ['not in the pack stack']})
        manager, runtime, server = setup.make(None, extensions=extensions)
        result = await setup.apply(manager)
        try:
            assert result.outcome == 'updated', result.error
            assert result.warnings == ['amethyst: not in the pack stack']
            assert extensions.installs == [{'amethyst': '2'}]
        finally:
            await finish(server)

    asyncio.run(scenario())


def test_restoring_never_writes_into_a_mounted_pack_and_keeps_what_the_backup_lacks(tmp_path):
    from src.operations.snapshots import SnapshotStore
    from src.operations.steps import server_files, world_files

    server = tmp_path / 'server'
    world = server / 'worlds' / 'Test'
    mounted = world / 'behavior_packs' / 'amethyst'
    mounted.mkdir(parents=True)
    (mounted / 'manifest.json').write_text('host v1')
    (world / 'behavior_packs' / 'old').mkdir()
    (world / 'level.dat').write_text('old world')
    (server / 'server.properties').write_text('level-name=Test\n')
    ismount = lambda p: os.fspath(p) == os.fspath(mounted)

    store = SnapshotStore(tmp_path / 'snapshots')
    with mock.patch('src.operations.steps.server_files.is_mount', side_effect=ismount):
        with store.new('Test', pending_upload=True) as snapshot:
            (snapshot.path / 'worlds' / 'Test').mkdir(parents=True)
            (snapshot.path / 'worlds' / 'Test' / 'level.dat').write_text('old world')
            world_files.copy_extras(snapshot.path, server)
        assert not (snapshot.path / 'worlds' / 'Test' / 'behavior_packs' / 'amethyst').exists()  # not backed up

        # Since the backup: the host updated its pack, the world changed, another world and a config file appeared
        (mounted / 'manifest.json').write_text('host v2')
        (world / 'level.dat').write_text('new world')
        (world / 'behavior_packs' / 'new').mkdir()
        (server / 'worlds' / 'Other').mkdir()
        (server / 'worlds' / 'Other' / 'level.dat').write_text('other world')
        (server / 'config' / 'pack-uuid').mkdir(parents=True)
        (server / 'config' / 'pack-uuid' / 'secrets.json').write_text('{}')
        (snapshot.path / 'config').mkdir()
        (snapshot.path / 'config' / 'variables.json').write_text('{}')
        # A backup made before this fix holds the mounted pack's files: they must not be written back
        (snapshot.path / 'worlds' / 'Test' / 'behavior_packs' / 'amethyst').mkdir(parents=True)
        (snapshot.path / 'worlds' / 'Test' / 'behavior_packs' / 'amethyst' / 'manifest.json').write_text('host v1')

        asyncio.run(server_files.restore_snapshot(snapshot, server))

    assert (world / 'level.dat').read_text() == 'old world'
    assert (mounted / 'manifest.json').read_text() == 'host v2'
    assert (world / 'behavior_packs' / 'old').exists() and not (world / 'behavior_packs' / 'new').exists()
    assert (server / 'worlds' / 'Other' / 'level.dat').read_text() == 'other world'
    assert (server / 'config' / 'pack-uuid' / 'secrets.json').exists()
    assert (server / 'config' / 'variables.json').exists()
    assert not (server / 'snapshot.json').exists() and not (server / 'pending-upload').exists()
