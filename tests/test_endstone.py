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


@pytest.mark.parametrize('pinned, installed, update, expect_install', [
    ('0.11.17', None, False, True),       # fresh
    ('0.11.17', '0.11.17', True, False),  # pinned and installed
    ('0.11.17', '0.11.16', False, True),  # pin changed: applied even without auto update
    (None, '0.11.16', False, False),      # latest, but updates off
    (None, '0.11.16', True, True),        # latest, updates on
])
def test_prepare_install_decision(tmp_path, pinned, installed, update, expect_install):
    r = runtime(tmp_path, pinned)
    r.venv.joinpath('bin').mkdir(parents=True)
    r.python.touch()
    check = mock.AsyncMock(return_value='26.70')

    with mock.patch('src.runtimes.endstone.shutil.which', return_value='/usr/bin/uv'), \
         mock.patch.object(EndstoneRuntime, 'installed_endstone', mock.AsyncMock(return_value=installed)), \
         mock.patch.object(EndstoneRuntime, '_check', check):
        asyncio.run(r.prepare(update=update))

    installs = [c for c in check.await_args_list if 'install' in c.args]
    assert bool(installs) == expect_install
    if installs:
        assert installs[0].args[-1] == (f'endstone=={pinned}' if pinned else 'endstone')


def test_real_launcher_lines(tmp_path):
    # Captured from endstone 0.11.17's launcher (download blocked); the server's own log is still to capture
    r = runtime(tmp_path)
    lines = (Path(__file__).parent / 'fixtures' / 'endstone-launcher.log').read_text().splitlines()
    assert [r.message(line).split(' ')[0] for line in lines] == ['Loading', 'Downloading', 'HTTPSConnectionPool(host=\'www.minecraft.net\',']
