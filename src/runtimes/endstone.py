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

PYPI_URL = 'https://pypi.org/pypi/endstone/json'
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


# Prints the installed distributions that provide Endstone plugins (entry point group "endstone")
PLUGINS_SCRIPT = """
import json, importlib.metadata as m
found = {}
for d in m.distributions():
    names = [e.name for e in d.entry_points if e.group == 'endstone']
    if names:
        found[d.metadata['Name']] = {'distribution': d.metadata['Name'], 'version': d.version, 'plugins': names}
print(json.dumps(list(found.values())))
"""

class EndstoneRuntime(ServerRuntime):
    """
    BDS run through Endstone's launcher. Endstone lives in its own virtual environment (settings.path),
    apart from Geode's environment and from server/. Its launcher downloads the BDS version that
    Endstone release supports, checks its SHA256, and writes version.txt. It never downgrades BDS,
    so rollback puts the previous BDS files back from a snapshot (rollback_files).
    """
    name = 'endstone'
    rollback_files = BDS_FILES
    supports_plugins = True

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

    async def installed_endstone(self) -> str | None:
        if not self.python.exists():
            return None
        code, output = await self._run(str(self.python), '-c', 'import importlib.metadata as m; print(m.version("endstone"))')
        return output.splitlines()[-1] if code == 0 and output else None

    async def installed_versions(self) -> dict[str, str | None]:
        return {'minecraft': self.version(), 'endstone': await self.installed_endstone()}

    def pinned_versions(self) -> dict[str, str]:
        return {'endstone': self.settings.version} if self.settings.version else {}

    @staticmethod
    async def latest_release() -> str:
        async with httpx.AsyncClient() as client:
            response = await client.get(PYPI_URL, timeout=30)
            response.raise_for_status()
            return response.json()['info']['version']

    async def available_update(self) -> dict[str, str] | None:
        installed = await self.installed_endstone()
        if self.settings.version or installed is None:
            return None

        latest = await self.latest_release()
        return {'endstone': latest} if Version(latest) > Version(installed) else None

    async def plugins(self) -> list[dict]:
        if not self.python.exists():
            return []
        output = await self._check(str(self.python), '-c', PLUGINS_SCRIPT)
        return json.loads(output.splitlines()[-1])

    async def change_plugins(self, install: list[str], uninstall: list[str]) -> None:
        uv = shutil.which('uv')
        if uv is None or not self.python.exists():
            raise RuntimeError('Endstone must be installed before its plugins')

        if uninstall:
            logger.info(f'Removing {", ".join(uninstall)} from Endstone...')
            await self._check(uv, 'pip', 'uninstall', '--python', str(self.python), *uninstall)
        if install:
            # Endstone stays at its version: a plugin that needs another one fails here, before anything starts
            endstone = f'endstone=={await self.installed_endstone()}'
            logger.info(f'Installing {", ".join(install)} into Endstone...')
            await self._check(uv, 'pip', 'install', '--python', str(self.python), endstone, *install)
        await self._check(uv, 'pip', 'check', '--python', str(self.python))

    async def supported_minecraft(self) -> str:
        return await self._check(str(self.python), '-c', 'import endstone; print(endstone.__minecraft_version__)')

    async def install_versions(self, versions: dict[str, str]) -> None:
        uv = shutil.which('uv')
        if uv is None:
            raise RuntimeError('The endstone runtime needs uv to install Endstone')

        if not self.python.exists():
            logger.info(f'Creating the Endstone environment in {self.venv}...')
            await self._check(uv, 'venv', str(self.venv), '--python', sys.executable)

        spec = f'endstone=={versions["endstone"]}'
        logger.info(f'{Colors.BOLD}{Colors.BLUE}Installing {spec}...{Colors.END}')
        await self._check(uv, 'pip', 'install', '--python', str(self.python), spec)

    async def prepare(self) -> None:
        self.server_dir.mkdir(parents=True, exist_ok=True)
        installed = await self.installed_endstone()
        pinned = self.settings.version

        if pinned and installed != pinned:
            await self.install_versions({'endstone': pinned})
        elif installed is None:
            await self.install_versions({'endstone': await self.latest_release()})

        supported = await self.supported_minecraft()
        logger.info(f'Endstone {Colors.CYAN}{await self.installed_endstone()}{Colors.END} '
                    f'runs Minecraft {Colors.CYAN}{supported}{Colors.END}')

        try:
            self._check_bds(supported)
        except RuntimeError:
            if installed and pinned and installed != pinned:
                # The pin cannot run this world: leave the Endstone that could
                await self.install_versions({'endstone': installed})
            raise

    def _check_bds(self, supported: str) -> None:
        """
        Fail clearly before the launcher would. Endstone's launcher never downgrades BDS: with a newer BDS installed
        it refuses to start. And a server installed by the bds runtime has version.geode but no version.txt, which
        the launcher would treat as unknown and overwrite, even with an older BDS. A world opened by a newer BDS may
        not load on an older one.
        """
        installed = self.version()
        if installed is None:
            bds_version_file = self.server_dir / 'version.geode'
            if not bds_version_file.exists():
                return
            installed = bds_version_file.read_text().strip()
            if minecraft_key(installed) == minecraft_key(supported):
                self.version_file.write_text(supported)  # The same BDS: skip the launcher's re-download
                return

        if minecraft_key(installed) > minecraft_key(supported):
            raise RuntimeError(
                f'The server has BDS {installed}, newer than the {supported} that Endstone '
                f'{self.settings.version or "(latest)"} runs. A world opened by {installed} may not load on {supported}, '
                f'so the server will not start. Pin an Endstone release that runs {installed} or newer; to go back to '
                f'{supported}, restore a backup taken on it.')
