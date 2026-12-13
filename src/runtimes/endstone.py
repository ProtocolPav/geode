import os
import re
import shutil
import sys
from pathlib import Path

import asyncio
import json

import httpx
from packaging.version import Version
from sanic.log import logger, Colors

from src.models.settings import EndstoneSettings
from src.runtimes.base import ServerRuntime, SERVER_DIR

PACKAGES = {'endstone': 'endstone', 'endweave': 'endstone-endweave'}
PYPI_URL = 'https://pypi.org/pypi/{package}/json'
# What Endstone's launcher overwrites when it installs another BDS version (endstone/cli/base.py)
BDS_FILES = ('bedrock_server', 'behavior_packs', 'resource_packs', 'definitions', 'bedrock_server_how_to.html',
             'profanity_filter.wlist', 'release-notes.txt', 'server.properties', 'version.txt')

ANSI = re.compile(r'\x1b\[[0-9;?]*[A-Za-z]')
# Endstone (spdlog):  [12:00:01 I]: msg   [12:00:01] [Server thread/INFO]: msg
# Endstone launcher:  [12:00:01 INFO]: msg
# Plain BDS, in case the binary logs before Endstone hooks it: [2026-12-10 12:00:01:123 INFO] msg
PREFIX = re.compile(
    r'^\[\d{2}:\d{2}:\d{2}(?: \w+)?\](?: \[[^\]]*/\w+\])?: '
    r'|^\[\d{4}-\d{2}-\d{2} [\d:.]+ \w+\] '
)


def minecraft_key(version: str) -> tuple[int, ...]:
    """
    Comparable form of a Minecraft version. Endstone names BDS 1.26.70.3 as 26.70; older releases
    as 1.21.124. Build numbers are dropped, since Endstone supports a release, not a build.
    """
    parts = [int(p) for p in re.findall(r'\d+', version)]
    if len(parts) > 1 and parts[0] == 1 and parts[1] >= 26:
        parts = parts[1:]
    return tuple(parts[:2] if parts and parts[0] >= 26 else parts[:3])


class EndstoneRuntime(ServerRuntime):
    """
    BDS run through Endstone's launcher. Endstone lives in its own virtual environment (settings.path),
    apart from Geode's environment and from server/. Its launcher downloads the BDS version that
    Endstone release supports, checks its SHA256, and writes version.txt.
    """
    name = 'endstone'
    supports_rollback = True
    rollback_files = BDS_FILES

    def __init__(self, settings: EndstoneSettings, server_dir: Path = SERVER_DIR):
        super().__init__(server_dir)
        self.settings = settings
        self.venv = Path(settings.path) / 'venv'

    @property
    def python(self) -> Path:
        return self.venv / 'bin' / 'python'

    @property
    def launcher(self) -> Path:
        return self.venv / 'bin' / 'endstone'

    @property
    def version_file(self) -> Path:
        return self.server_dir / 'version.txt'

    def command(self) -> list[str]:
        # -y: never block on an install or update prompt
        return [str(self.launcher), '-s', str(self.server_dir.resolve()), '-y', '--no-interactive']

    def env(self) -> dict[str, str]:
        env = dict(os.environ)
        # Geode's own environment must not leak into Endstone's
        env.pop('VIRTUAL_ENV', None)
        env.pop('PYTHONPATH', None)
        env['NO_COLOR'] = '1'
        return env

    def version(self) -> str | None:
        return self.version_file.read_text().strip() if self.version_file.exists() else None

    def message(self, raw: str) -> str:
        return PREFIX.sub('', ANSI.sub('', raw), count=1)

    @staticmethod
    async def _run(*command: str) -> tuple[int, str]:
        process = await asyncio.subprocess.create_subprocess_exec(
            *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        output, _ = await process.communicate()
        return process.returncode, output.decode(errors='replace').strip()

    async def _check(self, *command: str) -> str:
        code, output = await self._run(*command)
        if code != 0:
            raise RuntimeError(f'{" ".join(command)} failed with code {code}: {output[-2000:]}')
        return output

    async def installed_versions(self) -> dict[str, str | None]:
        """
        Minecraft (from version.txt), Endstone and Endweave (from the Endstone environment).
        """
        versions: dict[str, str | None] = {'minecraft': self.version(), **{c: None for c in PACKAGES}}
        if not self.python.exists():
            return versions

        script = ('import importlib.metadata as m, json\n'
                  'v = {}\n'
                  f'for c, p in {PACKAGES!r}.items():\n'
                  '    try: v[c] = m.version(p)\n'
                  '    except m.PackageNotFoundError: v[c] = None\n'
                  'print(json.dumps(v))')
        code, output = await self._run(str(self.python), '-c', script)
        if code == 0:
            versions.update(json.loads(output.splitlines()[-1]))
        return versions

    async def installed_endstone(self) -> str | None:
        return (await self.installed_versions())['endstone']

    def pinned_versions(self) -> dict[str, str]:
        pins = {'endstone': self.settings.version, 'endweave': self.settings.endweave_version}
        return {component: version for component, version in pins.items() if version and self.wanted(component)}

    def wanted(self, component: str) -> bool:
        return component != 'endweave' or self.settings.endweave

    @staticmethod
    async def latest_release(package: str) -> str:
        async with httpx.AsyncClient() as client:
            response = await client.get(PYPI_URL.format(package=package), timeout=30)
            response.raise_for_status()
            return response.json()['info']['version']

    async def available_update(self) -> dict[str, str] | None:
        """
        Newer releases of the components that are installed, wanted and not pinned.
        """
        installed = await self.installed_versions()
        pinned = self.pinned_versions()
        update = {}

        for component, package in PACKAGES.items():
            if not self.wanted(component) or component in pinned or installed[component] is None:
                continue

            latest = await self.latest_release(package)
            if Version(latest) > Version(installed[component]):
                update[component] = latest

        return update or None

    async def supported_minecraft(self) -> str:
        return await self._check(str(self.python), '-c', 'import endstone; print(endstone.__minecraft_version__)')

    def _uv(self) -> str:
        uv = shutil.which('uv')
        if uv is None:
            raise RuntimeError('The endstone runtime needs uv to install Endstone')
        return uv

    async def install_versions(self, versions: dict[str, str | None]) -> None:
        """
        Install these exact versions (None: latest for Endstone, removed for Endweave), in one resolve,
        so Endstone and Endweave are always a compatible set.
        """
        uv = self._uv()
        if not self.python.exists():
            logger.info(f'Creating the Endstone environment in {self.venv}...')
            await self._check(uv, 'venv', str(self.venv), '--python', sys.executable)

        install = []
        remove = []
        for component, version in versions.items():
            package = PACKAGES[component]
            if version:
                install.append(f'{package}=={version}')
            elif component == 'endstone':
                install.append(package)
            else:
                remove.append(package)

        if install:
            logger.info(f'{Colors.BOLD}{Colors.BLUE}Installing {", ".join(install)}...{Colors.END}')
            await self._check(uv, 'pip', 'install', '--python', str(self.python), *install)
        if remove:
            code, output = await self._run(uv, 'pip', 'uninstall', '--python', str(self.python), *remove)
            if code == 0:
                logger.info(f'Removed {", ".join(remove)}')

    async def prepare(self, update: bool) -> None:
        """
        Installs what is missing and what the pins ask for. It never upgrades an unpinned package on its own:
        that goes through Geode's update flow, which backs up first and can roll back.
        """
        self.server_dir.mkdir(parents=True, exist_ok=True)

        installed = await self.installed_versions()
        pinned = self.pinned_versions()
        changes: dict[str, str | None] = {}

        for component in PACKAGES:
            if not self.wanted(component):
                if installed[component] is not None:
                    changes[component] = None
            elif component in pinned and installed[component] != pinned[component]:
                changes[component] = pinned[component]
            elif installed[component] is None:
                changes[component] = None if component == 'endstone' else await self.latest_release(PACKAGES[component])

        if changes:
            await self.install_versions(changes)
            installed = await self.installed_versions()

        supported = await self.supported_minecraft()
        extra = f', Endweave {Colors.CYAN}{installed["endweave"]}{Colors.END}' if installed['endweave'] else ''
        logger.info(f'Endstone {Colors.CYAN}{installed["endstone"]}{Colors.END} runs Minecraft '
                    f'{Colors.CYAN}{supported}{Colors.END}{extra}')

        self._guard_downgrade(supported)

    def _guard_downgrade(self, supported: str) -> None:
        """
        A server installed by the bds runtime has version.geode but no version.txt. Endstone's launcher would
        treat it as unknown and install its own BDS, even an older one, and a world opened by a newer BDS
        may not load on an older one. Refuse that, and skip the re-download when the versions match.
        """
        bds_version_file = self.server_dir / 'version.geode'
        if self.version_file.exists() or not bds_version_file.exists():
            return

        installed = bds_version_file.read_text().strip()
        if minecraft_key(installed) > minecraft_key(supported):
            raise RuntimeError(f'The server has BDS {installed}, newer than the {supported} that Endstone '
                               f'{self.settings.version or "(latest)"} runs. Starting would downgrade the world. '
                               f'Pin an Endstone release that supports {installed}, or wait for one.')

        if minecraft_key(installed) == minecraft_key(supported):
            self.version_file.write_text(supported)
