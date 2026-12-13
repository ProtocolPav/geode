import asyncio
from unittest import mock

import pytest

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


def test_bds_version_and_command(tmp_path):
    runtime = BdsRuntime(tmp_path)
    assert runtime.version() is None
    (tmp_path / 'version.geode').write_text('1.26.70.3\n')
    assert runtime.version() == '1.26.70.3'
    assert runtime.command() == ['./bedrock_server']


def test_bds_message_strips_prefix():
    runtime = BdsRuntime()
    assert runtime.message('[2026-12-10 18:02:13:500 INFO] Server started.') == 'Server started.'
    assert runtime.message('Quit correctly') == 'Quit correctly'


def test_bds_prepare_skips_update_when_installed(tmp_path):
    (tmp_path / 'bedrock_server').touch()
    runtime = BdsRuntime(tmp_path)
    with mock.patch.object(BdsRuntime, 'latest_version', mock.AsyncMock()) as latest:
        run(runtime.prepare(update=False))
    assert not latest.called


def test_bds_prepare_installs_missing_server(tmp_path):
    runtime = BdsRuntime(tmp_path)
    with mock.patch.object(BdsRuntime, 'latest_version', mock.AsyncMock(return_value='1.26.70.3')), \
         mock.patch.object(BdsRuntime, 'install', mock.AsyncMock()) as install:
        run(runtime.prepare(update=False))
    install.assert_called_once()


def test_bds_prepare_updates_only_when_newer(tmp_path):
    (tmp_path / 'bedrock_server').touch()
    (tmp_path / 'version.geode').write_text('1.26.70.3')
    runtime = BdsRuntime(tmp_path)
    for latest, expect_install in [('1.26.70.3', False), ('1.26.80.1', True)]:
        with mock.patch.object(BdsRuntime, 'latest_version', mock.AsyncMock(return_value=latest)), \
             mock.patch.object(BdsRuntime, 'install', mock.AsyncMock()) as install:
            run(runtime.prepare(update=True))
        assert install.called == expect_install


def test_bds_available_update(tmp_path):
    (tmp_path / 'version.geode').write_text('1.26.70.3')
    runtime = BdsRuntime(tmp_path)
    with mock.patch.object(BdsRuntime, 'latest_version', mock.AsyncMock(return_value='1.26.70.3')):
        assert run(runtime.available_update()) is None
    with mock.patch.object(BdsRuntime, 'latest_version', mock.AsyncMock(return_value='1.26.80.1')):
        assert run(runtime.available_update()) == {'minecraft': '1.26.80.1'}
