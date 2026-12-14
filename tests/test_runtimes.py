import asyncio
from unittest import mock

import pytest

from src.models.settings import BdsSettings
from src.runtimes import get_runtime
from src.runtimes.bds import BdsRuntime


def run(coro):
    return asyncio.run(coro)


def test_default_runtime_is_bds():
    assert isinstance(get_runtime({}), BdsRuntime)
    assert isinstance(get_runtime({'server': None}), BdsRuntime)


def test_runtime_typo_fails_loudly():
    with pytest.raises(ValueError):
        get_runtime({'server': {'runtime': 'endsone'}})
    with pytest.raises(ValueError):
        get_runtime({'server': {'runtim': 'bds'}})


def bds(tmp_path, version=None, installed=None):
    if installed:
        (tmp_path / 'bedrock_server').touch()
        (tmp_path / 'version.geode').write_text(installed)
    return BdsRuntime(BdsSettings(version=version), tmp_path)


def test_bds_pin_from_config():
    runtime = get_runtime({'server': {'runtime': 'bds', 'bds': {'version': '1.26.70.3'}}})
    assert runtime.pinned_versions() == {'minecraft': '1.26.70.3'}
    assert get_runtime({}).pinned_versions() == {}


def test_bds_version_and_command(tmp_path):
    runtime = bds(tmp_path)
    assert runtime.version() is None
    assert run(runtime.installed_versions()) == {'minecraft': None}
    runtime = bds(tmp_path, installed='1.26.70.3\n')
    assert runtime.version() == '1.26.70.3'
    assert run(runtime.installed_versions()) == {'minecraft': '1.26.70.3'}
    assert runtime.command() == ['./bedrock_server']
    assert runtime.rollback_files == ()


def test_bds_message_strips_prefix():
    runtime = BdsRuntime()
    assert runtime.message('[2026-12-10 18:02:13:500 INFO] Server started.') == 'Server started.'
    assert runtime.message('Quit correctly') == 'Quit correctly'


@pytest.mark.parametrize('pin, installed, expect', [
    (None, '1.26.70.3', None),              # installed, unpinned: never upgrades on start
    (None, None, '1.26.80.1'),              # missing: installs the latest
    ('1.26.70.3', None, '1.26.70.3'),       # missing, pinned: installs the pin
    ('1.26.70.3', '1.26.70.3', None),       # already on the pin
    ('1.26.80.1', '1.26.70.3', '1.26.80.1'),  # pin newer than installed: installs it
])
def test_bds_prepare(tmp_path, pin, installed, expect):
    runtime = bds(tmp_path, pin, installed)
    with mock.patch.object(BdsRuntime, 'latest_version', mock.AsyncMock(return_value='1.26.80.1')), \
         mock.patch.object(BdsRuntime, 'install', mock.AsyncMock()) as install:
        run(runtime.prepare())
    if expect:
        install.assert_called_once_with(expect)
    else:
        assert not install.called


def test_bds_prepare_refuses_older_pin(tmp_path):
    runtime = bds(tmp_path, '1.26.60.1', '1.26.70.3')
    with mock.patch.object(BdsRuntime, 'install', mock.AsyncMock()) as install:
        with pytest.raises(RuntimeError, match='older than the installed 1.26.70.3'):
            run(runtime.prepare())
    assert not install.called


@pytest.mark.parametrize('pin, installed, latest, expect', [
    (None, '1.26.70.3', '1.26.70.3', None),
    (None, '1.26.70.3', '1.26.80.1', {'minecraft': '1.26.80.1'}),
    (None, '1.26.70.10', '1.26.70.9', None),   # compared as versions, not strings
    (None, '1.26.70.9', '1.26.70.10', {'minecraft': '1.26.70.10'}),
    ('1.26.70.3', '1.26.70.3', '1.26.80.1', None),  # pinned: no update offered
    (None, None, '1.26.80.1', None),  # not installed: prepare() installs it
])
def test_bds_available_update(tmp_path, pin, installed, latest, expect):
    runtime = bds(tmp_path, pin, installed)
    with mock.patch.object(BdsRuntime, 'latest_version', mock.AsyncMock(return_value=latest)):
        assert run(runtime.available_update()) == expect


def test_bds_install_versions(tmp_path):
    runtime = bds(tmp_path)
    with mock.patch.object(BdsRuntime, 'install', mock.AsyncMock()) as install:
        run(runtime.install_versions({'minecraft': '1.26.70.3'}))
    install.assert_called_once_with('1.26.70.3')
