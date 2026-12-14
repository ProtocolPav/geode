import asyncio
import json
import zipfile
from pathlib import Path
from unittest import mock

import httpx
import pytest

from src.extensions import ExtensionError, ExtensionManager, sources
from src.extensions.sources import Release
from src.models.settings import server_settings
from src.runtimes.base import ServerRuntime
from tests.test_addons import BP, RP, release as addon_release


def run(coro):
    return asyncio.run(coro)


class PluginRuntime(ServerRuntime):
    """Stand-in for Endstone's environment: a dict of installed plugin distributions."""
    name = 'endstone'
    supports_plugins = True

    def __init__(self, server_dir, supports_plugins=True):
        super().__init__(server_dir)
        self.supports_plugins = supports_plugins
        self.installed = {}
        self.calls = []
        self.fail = None

    async def plugins(self):
        return [{'distribution': d, 'version': v, 'plugins': [d.split('-')[-1]]} for d, v in self.installed.items()]

    async def change_plugins(self, install, uninstall):
        self.calls.append((list(install), list(uninstall)))
        if self.fail:
            raise RuntimeError(self.fail)
        for d in uninstall:
            self.installed.pop(d)
        for requirement in install:
            if ' @ ' in requirement:
                d, url = requirement.split(' @ ')
                self.installed[d] = url.rsplit('/', 1)[-1].split('-')[1]
            else:
                d, v = requirement.split('==')
                self.installed[d] = v

    async def prepare(self): pass
    def command(self): return []
    def version(self): return '1.26.70.3'
    def message(self, raw): return raw
    async def installed_versions(self): return {}
    def pinned_versions(self): return {}
    async def available_update(self): return None
    async def install_versions(self, versions): pass


ENDWEAVE = {'name': 'endweave', 'kind': 'plugin', 'source': {'pypi': 'endstone-endweave'}}
SPARK = {'name': 'spark', 'kind': 'plugin', 'source': {'github': 'o/spark', 'asset': '*.whl'}}
AMETHYST = {'name': 'amethyst', 'kind': 'addon', 'source': {'github': 'o/amethyst', 'asset': 'amethyst-v*.zip'}}

LATEST = {'endweave': '0.7.1', 'spark': '0.6.3', 'amethyst': '2.20.1'}


@pytest.fixture
def server(tmp_path):
    server = tmp_path / 'server'
    (server / 'worlds' / 'Everthorn').mkdir(parents=True)
    (server / 'server.properties').write_text('level-name=Everthorn\n')
    return server


@pytest.fixture
def fake_sources(tmp_path):
    """PyPI and GitHub, offline. GitHub wheels are named endstone_<name>-<version>-...whl."""
    def name_of(source):
        return getattr(source, 'pypi', None) or source.github.split('/')[1]

    def make(source, version):
        name = name_of(source)
        if hasattr(source, 'pypi'):
            return Release(version=version, requirement=f'{source.pypi}=={version}')
        if name == 'amethyst':
            return Release(version=version, url=f'https://x/amethyst-v{version}.zip', filename=f'amethyst-v{version}.zip')
        return Release(version=version, url=f'https://x/endstone_{name}-{version}-py3-none-any.whl',
                       filename=f'endstone_{name}-{version}-py3-none-any.whl')

    async def latest(source, minecraft=None):
        return make(source, LATEST[name_of(source).replace('endstone-', '')])

    async def release(source, version):
        return make(source, version)

    async def download(url, destination):
        version = url.rsplit('-v', 1)[1].removesuffix('.zip')
        addon_release(Path(destination), tuple(int(p) for p in version.split('.')))

    with mock.patch.object(sources, 'latest', side_effect=latest) as l, \
         mock.patch.object(sources, 'release', side_effect=release), \
         mock.patch.object(sources, 'download', side_effect=download):
        yield l


def manager(server, *extensions, supports_plugins=True):
    runtime = PluginRuntime(server, supports_plugins)
    return ExtensionManager(server_settings({'server': {'extensions': list(extensions)}}).extensions, runtime), runtime


def test_prepare_installs_missing_extensions(server, fake_sources):
    m, runtime = manager(server, ENDWEAVE, SPARK, AMETHYST)
    run(m.prepare())

    assert runtime.calls == [(['endstone-endweave==0.7.1', 'endstone-spark @ https://x/endstone_spark-0.6.3-py3-none-any.whl'], [])]
    assert run(m.installed_versions()) == {'endweave': '0.7.1', 'spark': '0.6.3', 'amethyst': '2.20.1'}
    world = server / 'worlds' / 'Everthorn'
    assert json.loads((world / 'world_behavior_packs.json').read_text())[0]['pack_id'] == BP
    assert json.loads((server / 'extensions.geode.json').read_text())['spark'] == {
        'distribution': 'endstone-spark', 'version': '0.6.3'}

    runtime.calls.clear()
    run(m.prepare())  # nothing to do the second time
    assert runtime.calls == []


def test_prepare_applies_pins_and_removes_disabled(server, fake_sources):
    m, runtime = manager(server, ENDWEAVE, AMETHYST)
    run(m.prepare())

    m, _ = manager(server, {**ENDWEAVE, 'version': '0.7.0'}, {**AMETHYST, 'enabled': False})
    m.runtime = runtime
    run(m.prepare())
    assert runtime.installed == {'endstone-endweave': '0.7.0'}
    assert run(m.installed_versions()) == {'endweave': '0.7.0'}
    assert m.world().installed_version('amethyst') is None


def test_plugins_are_skipped_on_bds(server, fake_sources):
    m, runtime = manager(server, ENDWEAVE, AMETHYST, supports_plugins=False)
    run(m.prepare())
    assert runtime.calls == []
    assert run(m.installed_versions()) == {'amethyst': '2.20.1'}
    described = run(m.describe())
    assert [e['state'] for e in described['managed']] == ['needs_endstone', 'installed']


def test_a_failing_extension_does_not_block_the_others(server, fake_sources):
    m, runtime = manager(server, ENDWEAVE, AMETHYST)
    runtime.fail = 'endstone-endweave needs endstone>=0.12'
    run(m.prepare())  # logged, not raised
    assert m.world().installed_version('amethyst') == '2.20.1'
    with pytest.raises(ExtensionError, match='needs endstone'):
        run(m.install_versions({'endweave': '0.7.1'}))


def test_available_update(server, fake_sources):
    m, runtime = manager(server, ENDWEAVE, {**SPARK, 'version': '0.6.0'}, AMETHYST)
    runtime.installed = {'endstone-endweave': '0.7.0'}
    # amethyst is not installed yet (prepare installs it); spark is pinned
    assert run(m.available_update()) == {'endweave': '0.7.1'}
    assert m.pinned_versions() == {'spark': '0.6.0'}

    fake_sources.side_effect = httpx.ConnectError('offline')
    assert run(m.available_update()) is None  # an unreachable source never blocks the server's own update


def test_plugin_check_runs_after_an_endstone_update(server, fake_sources):
    m, runtime = manager(server, ENDWEAVE)
    run(m.install_versions({}))
    assert runtime.calls == [([], [])]  # the compatibility check only


ENDSTONE_LOG = [
    'Pack Stack - [00] Amethyst BP (id: %s, version: 2.20.1) @ behavior_packs/amethyst' % BP,
    'Server started.',
    '[Endweave] Loading endweave v0.7.1',
    '[Endweave] Enabling endweave v0.7.1',
]


def test_load_problems(server, fake_sources):
    m, runtime = manager(server, ENDWEAVE, AMETHYST, SPARK)
    run(m.prepare())

    problems = run(m.load_problems(ENDSTONE_LOG + [
        "[Spark] Error occurred when enabling spark v0.6.3.",
        'Configured pack (id: %s, version: 2.20.1) was not found and was ignored' % RP,
    ]))
    assert problems == {
        'amethyst': [f'Amethyst RP ({RP}) was not found by the server'],
        'spark': ['[Spark] Error occurred when enabling spark v0.6.3.'],
    }
    assert run(m.load_problems(ENDSTONE_LOG)) == {'spark': ['plugin spark was not enabled']}
    other_stack = ['Pack Stack - [00] Other BP (id: 33333333-3333-3333-3333-333333333333, version: 1.0.0)']
    assert run(m.load_problems(other_stack + ENDSTONE_LOG[1:])) == {
        'amethyst': [f'Amethyst BP ({BP}) is not in the pack stack'], 'spark': ['plugin spark was not enabled']}
    # a BDS that logs no pack stack at all: that check is skipped rather than failing every addon
    assert run(m.load_problems(ENDSTONE_LOG[1:])) == {'spark': ['plugin spark was not enabled']}


def test_describe_lists_unmanaged(server, fake_sources):
    m, runtime = manager(server, ENDWEAVE)
    run(m.prepare())
    runtime.installed['endstone-hand'] = '1.0'
    (server / 'plugins').mkdir()
    (server / 'plugins' / 'dropped-1.0-py3-none-any.whl').touch()

    described = run(m.describe())
    assert described['level'] == 'Everthorn'
    assert described['managed'][0] | {'source': None} == {
        'name': 'endweave', 'kind': 'plugin', 'source': None, 'enabled': True, 'strict': False, 'pinned': None,
        'installed': '0.7.1', 'state': 'installed'}
    assert [(u['name'], u['location']) for u in described['unmanaged']] == [
        ('endstone-hand', 'endstone environment'), ('dropped-1.0-py3-none-any.whl', 'plugins/dropped-1.0-py3-none-any.whl')]


def test_github_latest_skips_drafts_prereleases_and_missing_assets():
    from src.models.settings import GithubSource
    releases = [
        {'tag_name': 'v3.0.0', 'draft': True, 'prerelease': False, 'assets': [{'name': 'amethyst-v3.0.0.zip', 'browser_download_url': 'u3'}]},
        {'tag_name': 'v2.21.0-beta', 'draft': False, 'prerelease': True, 'assets': [{'name': 'amethyst-v2.21.0.zip', 'browser_download_url': 'ub'}]},
        {'tag_name': 'v2.20.2', 'draft': False, 'prerelease': False, 'assets': [{'name': 'notes.txt', 'browser_download_url': 'un'}]},
        {'tag_name': 'v2.20.1', 'draft': False, 'prerelease': False, 'assets': [{'name': 'amethyst-v2.20.1.zip', 'browser_download_url': 'u1'}]},
    ]
    with mock.patch.object(sources, '_get_json', mock.AsyncMock(return_value=releases)):
        found = run(sources.latest(GithubSource(github='o/amethyst', asset='amethyst-v*.zip')))
    assert (found.version, found.url, found.filename) == ('2.20.1', 'u1', 'amethyst-v2.20.1.zip')


def test_github_release_by_version_tries_v_prefix_then_bare():
    from src.models.settings import GithubSource
    not_found = httpx.HTTPStatusError('404', request=httpx.Request('GET', 'u'), response=httpx.Response(404))
    tagged = {'tag_name': '2.20.1', 'assets': [{'name': 'amethyst-v2.20.1.zip', 'browser_download_url': 'u'}]}
    get = mock.AsyncMock(side_effect=[not_found, tagged])
    with mock.patch.object(sources, '_get_json', get):
        found = run(sources.release(GithubSource(github='o/amethyst', asset='amethyst-v*.zip'), '2.20.1'))
    assert found.url == 'u'
    assert [c.args[0].rsplit('/', 1)[1] for c in get.await_args_list] == ['v2.20.1', '2.20.1']


def amethyst_release(tag, target=None):
    assets = [{'name': f'amethyst-v{tag}.zip', 'browser_download_url': f'zip-{tag}'}]
    if target:
        assets.append({'name': 'target.json', 'browser_download_url': f'target-{tag}'})
    return {'tag_name': f'v{tag}', 'draft': False, 'prerelease': False, 'assets': assets}


@pytest.mark.parametrize('minecraft, expected', [
    ('1.26.90.1', '2.22.0'),   # new enough for the newest
    ('26.80', '2.21.0'),       # Endstone's naming; the newest needs 1.26.90
    ('1.26.70.3', '2.20.0'),   # no target.json: assumed to run
    (None, '2.22.0'),          # BDS not installed yet: no filtering
])
def test_github_latest_passes_over_releases_for_a_newer_bds(minecraft, expected):
    from src.models.settings import GithubSource
    responses = {
        'releases': [amethyst_release('2.22.0', '1.26.90'), amethyst_release('2.21.0', '1.26.80'),
                     amethyst_release('2.20.0')],
        'target-2.22.0': {'minecraft': '1.26.90', 'amethyst': '2.22.0'},
        'target-2.21.0': {'minecraft': '1.26.80', 'amethyst': '2.21.0'},
    }
    get = mock.AsyncMock(side_effect=lambda url: responses['releases' if 'releases?' in url else url])
    with mock.patch.object(sources, '_get_json', get):
        found = run(sources.latest(GithubSource(github='o/amethyst', asset='amethyst-v*.zip'), minecraft))
    assert found.version == expected


def test_github_latest_with_no_release_for_this_bds():
    from src.models.settings import GithubSource
    get = mock.AsyncMock(side_effect=lambda url: [amethyst_release('2.22.0', '1.26.90')] if 'releases?' in url
                         else {'minecraft': '1.26.90'})
    with mock.patch.object(sources, '_get_json', get):
        with pytest.raises(sources.ReleaseNotFound, match='every release needs a newer BDS'):
            run(sources.latest(GithubSource(github='o/amethyst', asset='amethyst-v*.zip'), '1.26.70.3'))


def test_pinned_addon_for_a_newer_bds_is_not_downloaded(server, fake_sources):
    m, runtime = manager(server, {**AMETHYST, 'version': '2.22.0'})
    newer = Release(version='2.22.0', url='u', filename='amethyst-v2.22.0.zip', target='1.26.90')
    with mock.patch.object(sources, 'release', mock.AsyncMock(return_value=newer)):
        with pytest.raises(ExtensionError, match='needs BDS 1.26.90'):
            run(m.install_versions({'amethyst': '2.22.0'}))
    sources.download.assert_not_called()


def test_load_check_patterns(server, fake_sources):
    amethyst = {**AMETHYST, 'load_check': {'expect': r'\[Amethyst\] Loaded', 'errors': r'\[Amethyst\] Error loading'}}
    m, runtime = manager(server, amethyst)
    run(m.prepare())
    stack = ['Pack Stack - [00] Amethyst BP (id: %s, version: 2.20.1)' % BP]

    assert run(m.load_problems(stack + ['[Scripting] [Amethyst] Loaded Commands'])) == {}
    assert run(m.load_problems(stack + ['[Scripting] [Amethyst] Loaded Commands',
                                        '[Scripting] [Amethyst] Error loading Quests Feature: TypeError'])) == {
        'amethyst': ['[Scripting] [Amethyst] Error loading Quests Feature: TypeError']}
    assert run(m.load_problems(stack)) == {'amethyst': [r"no log line matched '\\[Amethyst\\] Loaded'"]}


def test_load_check_patterns_must_be_valid():
    from pydantic import ValidationError
    with pytest.raises(ValidationError, match='not a valid regular expression'):
        server_settings({'server': {'extensions': [{**AMETHYST, 'load_check': {'errors': '[Amethyst'}}]}})
