import asyncio
from pathlib import Path
from unittest import mock

import pytest

from src.models.settings import EndstoneSettings
from src.parsing import default_parsers, parse_line
from src.runtimes import get_runtime
from src.runtimes.endstone import EndstoneRuntime, minecraft_key


def runtime(tmp_path: Path, version: str | None = '0.11.17') -> EndstoneRuntime:
    server = tmp_path / 'server'
    server.mkdir(exist_ok=True)
    return EndstoneRuntime(EndstoneSettings(version=version, path=str(tmp_path / 'endstone')), server)


def test_selected_from_config():
    r = get_runtime({'server': {'runtime': 'endstone', 'endstone': {'version': '0.11.16', 'path': '/es'}}})
    assert isinstance(r, EndstoneRuntime)
    assert r.settings.version == '0.11.16'
    assert r.launcher == Path('/es/venv/bin/endstone')


def test_command_and_env(tmp_path, monkeypatch):
    monkeypatch.setenv('VIRTUAL_ENV', '/geode/.venv')
    monkeypatch.setenv('PYTHONPATH', '/geode/')
    r = runtime(tmp_path)
    assert r.command() == [str(r.launcher), '-s', str((tmp_path / 'server').resolve()), '-y', '--no-interactive']
    env = r.env()
    assert 'VIRTUAL_ENV' not in env and 'PYTHONPATH' not in env
    assert env['NO_COLOR'] == '1'


@pytest.mark.parametrize('raw, message', [
    ('[12:00:01 I]: Server started.', 'Server started.'),
    ('[12:00:01 I]: [Server] Server started.', '[Server] Server started.'),
    ('[12:00:01] [Server thread/INFO]: Saving...', 'Saving...'),
    ('\x1b[32m[12:00:01 INFO]: Loading index from the remote server...\x1b[0m', 'Loading index from the remote server...'),
    ('[2026-12-10 12:00:01:123 INFO] Version: 1.26.70.3', 'Version: 1.26.70.3'),
    ('Everthorn/level.dat:3000, Everthorn/db/CURRENT:16', 'Everthorn/level.dat:3000, Everthorn/db/CURRENT:16'),
    ('[12:00:01 I]: [Scripting] [Amethyst] Loaded 14 features', '[Scripting] [Amethyst] Loaded 14 features'),
])
def test_message_strips_prefix(tmp_path, raw, message):
    assert runtime(tmp_path).message(raw) == message


@pytest.mark.parametrize('raw', ['[12:00:01 I]: Server started.', '[12:00:01 I]: [Server] Server started.'])
def test_server_start_is_detected(tmp_path, raw):
    parsed = parse_line(default_parsers(), runtime(tmp_path).message(raw), 'stopped')
    assert parsed and parsed.name == 'server.start'


def test_version_reads_version_txt(tmp_path):
    r = runtime(tmp_path)
    assert r.version() is None
    (tmp_path / 'server' / 'version.txt').write_text('26.70')
    assert r.version() == '26.70'


@pytest.mark.parametrize('a, b, cmp', [
    ('1.26.70.3', '26.70', 0),
    ('1.26.80.1', '26.70', 1),
    ('1.21.124.2', '26.70', -1),
    ('1.21.124.2', '1.21.124', 0),
    ('1.21.130.4', '1.21.124', 1),
])
def test_minecraft_key(a, b, cmp):
    ka, kb = minecraft_key(a), minecraft_key(b)
    assert (ka > kb) - (ka < kb) == cmp


def test_refuses_to_downgrade_a_bds_world(tmp_path):
    r = runtime(tmp_path)
    (tmp_path / 'server' / 'version.geode').write_text('1.26.80.1')
    with pytest.raises(RuntimeError, match='downgrade'):
        r._guard_downgrade('26.70')
    assert r.version() is None


def test_same_version_skips_redownload(tmp_path):
    r = runtime(tmp_path)
    (tmp_path / 'server' / 'version.geode').write_text('1.26.70.3')
    r._guard_downgrade('26.70')
    assert r.version() == '26.70'


def test_older_bds_is_left_to_the_launcher(tmp_path):
    r = runtime(tmp_path)
    (tmp_path / 'server' / 'version.geode').write_text('1.26.60.2')
    r._guard_downgrade('26.70')
    assert r.version() is None


def test_existing_version_txt_is_left_alone(tmp_path):
    r = runtime(tmp_path)
    (tmp_path / 'server' / 'version.geode').write_text('1.26.80.1')
    (tmp_path / 'server' / 'version.txt').write_text('26.70')
    r._guard_downgrade('26.70')


def versions(endstone=None, endweave=None):
    return {'minecraft': '26.70', 'endstone': endstone, 'endweave': endweave}


@pytest.mark.parametrize('settings, installed, update, expected', [
    # fresh: Endstone latest, Endweave latest from PyPI
    ({}, versions(), True, {'endstone': None, 'endweave': '0.7.1'}),
    # installed and unpinned: start never upgrades, even with auto update on
    ({}, versions('0.11.16', '0.7.0'), True, None),
    # a changed pin is applied on start
    ({'version': '0.11.17'}, versions('0.11.16', '0.7.0'), False, {'endstone': '0.11.17'}),
    ({'endweave_version': '0.6.0'}, versions('0.11.17', '0.7.0'), False, {'endweave': '0.6.0'}),
    # Endweave turned off: removed
    ({'endweave': False}, versions('0.11.17', '0.7.0'), False, {'endweave': None}),
    ({'endweave': False}, versions('0.11.17'), False, None),
])
def test_prepare_installs_only_missing_and_pinned(tmp_path, settings, installed, update, expected):
    r = EndstoneRuntime(EndstoneSettings(path=str(tmp_path / 'endstone'), **settings), tmp_path)
    with mock.patch.object(EndstoneRuntime, 'installed_versions', mock.AsyncMock(return_value=installed)), \
         mock.patch.object(EndstoneRuntime, 'latest_release', mock.AsyncMock(return_value='0.7.1')), \
         mock.patch.object(EndstoneRuntime, 'supported_minecraft', mock.AsyncMock(return_value='26.70')), \
         mock.patch.object(EndstoneRuntime, 'install_versions', mock.AsyncMock()) as install:
        asyncio.run(r.prepare(update=update))

    if expected is None:
        install.assert_not_called()
    else:
        install.assert_awaited_once_with(expected)


@pytest.mark.parametrize('settings, installed, latest, expected', [
    ({}, versions('0.11.16', '0.7.0'), {'endstone': '0.11.17', 'endstone-endweave': '0.7.0'}, {'endstone': '0.11.17'}),
    ({}, versions('0.11.17', '0.7.0'), {'endstone': '0.11.17', 'endstone-endweave': '0.7.1'}, {'endweave': '0.7.1'}),
    ({}, versions('0.11.17', '0.7.0'), {'endstone': '0.11.17', 'endstone-endweave': '0.7.0'}, None),
    # pinned components are never offered
    ({'version': '0.11.16'}, versions('0.11.16', '0.7.0'), {'endstone': '0.11.17', 'endstone-endweave': '0.7.0'}, None),
    # Endweave off: not offered
    ({'endweave': False}, versions('0.11.17', '0.7.0'), {'endstone': '0.11.17', 'endstone-endweave': '0.7.1'}, None),
    # an older release on PyPI (yanked latest) is not an update
    ({}, versions('0.11.17', '0.7.0'), {'endstone': '0.11.16', 'endstone-endweave': '0.7.0'}, None),
])
def test_available_update(tmp_path, settings, installed, latest, expected):
    r = EndstoneRuntime(EndstoneSettings(path=str(tmp_path / 'endstone'), **settings), tmp_path)
    with mock.patch.object(EndstoneRuntime, 'installed_versions', mock.AsyncMock(return_value=installed)), \
         mock.patch.object(EndstoneRuntime, 'latest_release', mock.AsyncMock(side_effect=lambda p: latest[p])):
        assert asyncio.run(r.available_update()) == expected


def test_install_versions_is_one_resolve(tmp_path):
    r = runtime(tmp_path)
    r.venv.joinpath('bin').mkdir(parents=True)
    r.python.touch()
    check = mock.AsyncMock(return_value='')
    run_ = mock.AsyncMock(return_value=(0, ''))
    with mock.patch('src.runtimes.endstone.shutil.which', return_value='/usr/bin/uv'), \
         mock.patch.object(EndstoneRuntime, '_check', check), mock.patch.object(EndstoneRuntime, '_run', run_):
        asyncio.run(r.install_versions({'endstone': '0.11.17', 'endweave': '0.7.0'}))
        asyncio.run(r.install_versions({'endweave': None}))

    assert check.await_args_list[0].args[-2:] == ('endstone==0.11.17', 'endstone-endweave==0.7.0')
    assert run_.await_args_list[0].args[1:3] == ('pip', 'uninstall')
    assert run_.await_args_list[0].args[-1] == 'endstone-endweave'


def test_real_launcher_lines(tmp_path):
    # Captured from endstone 0.11.17's launcher (download blocked); the server's own log is still to capture
    r = runtime(tmp_path)
    lines = (Path(__file__).parent / 'fixtures' / 'endstone-launcher.log').read_text().splitlines()
    assert [r.message(line).split(' ')[0] for line in lines] == ['Loading', 'Downloading', 'HTTPSConnectionPool(host=\'www.minecraft.net\',']
