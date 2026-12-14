"""
Where extensions come from: a PyPI package, or an asset of a GitHub release matched by a file name pattern.
"""
import fnmatch
import os
import time
from dataclasses import dataclass

import httpx
from packaging.version import InvalidVersion, Version

from src.models.settings import GithubSource, PypiSource

GITHUB_API = 'https://api.github.com'
PYPI_API = 'https://pypi.org/pypi'
CACHE_SECONDS = 15 * 60  # Unauthenticated GitHub API calls are limited to 60 an hour


@dataclass
class Release:
    version: str
    requirement: str | None = None  # PyPI: what uv installs
    url: str | None = None  # GitHub: the asset's download URL
    filename: str | None = None


class ReleaseNotFound(Exception):
    pass


def is_newer(candidate: str, installed: str) -> bool:
    try:
        return Version(candidate) > Version(installed)
    except InvalidVersion:
        return candidate != installed


def tag_version(tag: str) -> str:
    return tag[1:] if tag[:1] in ('v', 'V') and tag[1:2].isdigit() else tag


_cache: dict[str, tuple[float, object]] = {}


async def _get_json(url: str):
    cached = _cache.get(url)
    if cached and time.monotonic() - cached[0] < CACHE_SECONDS:
        return cached[1]

    headers = {'Accept': 'application/vnd.github+json'} if url.startswith(GITHUB_API) else {}
    if url.startswith(GITHUB_API) and os.environ.get('GITHUB_TOKEN'):
        headers['Authorization'] = f'Bearer {os.environ["GITHUB_TOKEN"]}'

    async with httpx.AsyncClient(follow_redirects=True) as client:
        response = await client.get(url, headers=headers, timeout=30)
        response.raise_for_status()
        data = response.json()

    _cache[url] = (time.monotonic(), data)
    return data


def _asset(release: dict, pattern: str) -> dict | None:
    return next((a for a in release.get('assets', []) if fnmatch.fnmatch(a['name'], pattern)), None)


def _github_release(release: dict, source: GithubSource) -> Release:
    asset = _asset(release, source.asset)
    if asset is None:
        raise ReleaseNotFound(f'{source.github} {release["tag_name"]} has no asset matching {source.asset}')
    return Release(version=tag_version(release['tag_name']), url=asset['browser_download_url'], filename=asset['name'])


async def latest(source: PypiSource | GithubSource) -> Release:
    """The newest stable release: PyPI's current version, or the newest GitHub release with a matching asset."""
    if isinstance(source, PypiSource):
        data = await _get_json(f'{PYPI_API}/{source.pypi}/json')
        version = data['info']['version']
        return Release(version=version, requirement=f'{source.pypi}=={version}')

    releases = await _get_json(f'{GITHUB_API}/repos/{source.github}/releases?per_page=30')
    for release in releases:
        if not release['draft'] and not release['prerelease'] and _asset(release, source.asset):
            return _github_release(release, source)
    raise ReleaseNotFound(f'{source.github} has no release with an asset matching {source.asset}')


async def release(source: PypiSource | GithubSource, version: str) -> Release:
    """A given version: on GitHub, the release tagged "<version>" or "v<version>"."""
    if isinstance(source, PypiSource):
        return Release(version=version, requirement=f'{source.pypi}=={version}')

    for tag in (f'v{version}', version):
        try:
            data = await _get_json(f'{GITHUB_API}/repos/{source.github}/releases/tags/{tag}')
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 404:
                continue
            raise
        return _github_release(data, source)
    raise ReleaseNotFound(f'{source.github} has no release tagged {version} or v{version}')


async def download(url: str, destination) -> None:
    async with httpx.AsyncClient(follow_redirects=True) as client:
        async with client.stream('GET', url, timeout=120) as response:
            response.raise_for_status()
            with open(destination, 'wb') as file:
                async for chunk in response.aiter_bytes(64 * 1024):
                    file.write(chunk)
