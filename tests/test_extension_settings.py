import pytest
from pydantic import ValidationError

from src.extensions.sources import is_newer, tag_version
from src.models.settings import server_settings


def settings(*extensions):
    return server_settings({'server': {'extensions': list(extensions)}})


def test_valid():
    s = settings({'name': 'endweave', 'kind': 'plugin', 'source': {'pypi': 'endstone-endweave'}},
                 {'name': 'spark', 'kind': 'plugin', 'source': {'github': 'o/spark', 'asset': '*manylinux*.whl'}},
                 {'name': 'amethyst', 'kind': 'addon', 'source': {'github': 'o/amethyst', 'asset': '*.zip'},
                  'version': '2.20.1', 'strict': True})
    assert [e.name for e in s.extensions] == ['endweave', 'spark', 'amethyst']


@pytest.mark.parametrize('extension', [
    {'name': 'amethyst', 'kind': 'addon', 'source': {'pypi': 'amethyst'}},  # addons only from GitHub
    {'name': 'spark', 'kind': 'plugin', 'source': {'github': 'o/spark', 'asset': '*.zip'}},  # plugins are wheels
    {'name': 'endstone', 'kind': 'plugin', 'source': {'pypi': 'x'}},  # reserved
    {'name': 'Spark', 'kind': 'plugin', 'source': {'pypi': 'x'}},
    {'name': 'x', 'kind': 'plugin', 'source': {'github': 'not a repo', 'asset': '*.whl'}},
    {'name': 'x', 'kind': 'plugin', 'source': {'pypi': 'x'}, 'pin': '1.0'},  # typo
])
def test_invalid(extension):
    with pytest.raises(ValidationError):
        settings(extension)


def test_names_are_unique():
    e = {'name': 'x', 'kind': 'plugin', 'source': {'pypi': 'x'}}
    with pytest.raises(ValidationError, match='unique'):
        settings(e, e)


def test_versions():
    assert tag_version('v2.20.1') == '2.20.1'
    assert tag_version('2.20.1') == '2.20.1'
    assert tag_version('version-2') == 'version-2'
    assert is_newer('2.20.10', '2.20.9')
    assert not is_newer('2.20.1', '2.20.1')
    assert is_newer('nightly-b', 'nightly-a')  # not a version: any change counts
