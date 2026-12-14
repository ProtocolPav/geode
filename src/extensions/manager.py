import asyncio
import json
import re
import tempfile
from pathlib import Path

from sanic.log import logger, Colors

from src.extensions import sources
from src.extensions.addons import AddonError, AddonWorld
from src.models.settings import ExtensionSettings, GithubSource, PypiSource
from src.runtimes.base import ServerRuntime

STATE_FILE = 'extensions.geode.json'  # In server_dir: which distribution each GitHub-sourced plugin installed


def canonical(distribution: str) -> str:
    return re.sub(r'[-_.]+', '-', distribution).lower()


def wheel_distribution(filename: str) -> str:
    return canonical(filename.split('-')[0])


class ExtensionManager:
    """
    The extensions in server.extensions: Endstone plugins and world-level addons. Like the runtimes, it reports
    installed, pinned and available versions (keyed by extension name) for UpdateManager, and installs a version
    set. prepare() runs before every start and installs what is missing or pinned, and removes what is disabled.
    Extensions Geode did not install are listed (unmanaged) and never changed.
    """

    def __init__(self, settings: list[ExtensionSettings], runtime: ServerRuntime):
        self.settings = settings
        self.runtime = runtime
        self._warned: set[str] = set()

    # --- what is configured ---

    def usable(self, extension: ExtensionSettings) -> bool:
        return extension.kind == 'addon' or self.runtime.supports_plugins

    def active(self) -> list[ExtensionSettings]:
        """Enabled extensions this runtime can load. Plugins need runtime: endstone."""
        result = []
        for extension in self.settings:
            if not extension.enabled:
                continue
            if self.usable(extension):
                result.append(extension)
            elif extension.name not in self._warned:
                self._warned.add(extension.name)
                logger.warning(f'Extension {extension.name} is a plugin and needs runtime: endstone; skipping it')
        return result

    def get(self, name: str) -> ExtensionSettings:
        return next(e for e in self.settings if e.name == name)

    def world(self) -> AddonWorld | None:
        try:
            return AddonWorld(self.runtime.server_dir)
        except (OSError, KeyError):
            return None  # no server.properties yet

    # --- state ---

    @property
    def state_file(self) -> Path:
        return self.runtime.server_dir / STATE_FILE

    def _state(self) -> dict:
        try:
            return json.loads(self.state_file.read_text())
        except (OSError, ValueError):
            return {}

    def _save_state(self, state: dict):
        self.state_file.write_text(json.dumps(state, indent=2) + '\n')

    def _distribution(self, extension: ExtensionSettings) -> str | None:
        if isinstance(extension.source, PypiSource):
            return canonical(extension.source.pypi)
        entry = self._state().get(extension.name)
        return entry['distribution'] if entry else None

    # --- versions, for UpdateManager ---

    async def _installed(self, extension: ExtensionSettings, plugins: dict[str, dict]) -> str | None:
        if extension.kind == 'addon':
            world = self.world()
            return world.installed_version(extension.name) if world else None

        distribution = self._distribution(extension)
        installed = plugins.get(distribution) if distribution else None
        if installed is None:
            return None
        if isinstance(extension.source, PypiSource):
            return installed['version']
        return self._state()[extension.name]['version']  # the release, which may be numbered apart from the wheel

    async def _plugins(self) -> dict[str, dict]:
        return {canonical(p['distribution']): p for p in await self.runtime.plugins()}

    async def installed_versions(self) -> dict[str, str | None]:
        plugins = await self._plugins()
        return {e.name: await self._installed(e, plugins) for e in self.active()}

    def pinned_versions(self) -> dict[str, str]:
        return {e.name: e.version for e in self.active() if e.version}

    async def available_update(self) -> dict[str, str] | None:
        installed = await self.installed_versions()
        updates = {}
        for extension in self.active():
            current = installed.get(extension.name)
            if extension.version or current is None:
                continue  # pinned, or not installed yet (prepare() installs it)
            try:
                latest = await sources.latest(extension.source, self.runtime.version())
            except Exception as e:
                logger.warning(f'Could not check {extension.name} for updates: {e}')
                continue
            if sources.is_newer(latest.version, current):
                updates[extension.name] = latest.version
        return updates or None

    async def install_versions(self, versions: dict[str, str | None], best_effort: bool = False) -> list[str]:
        """
        Install each named extension at a version, or remove it (None). Plugins go in one install that keeps
        Endstone at its version and checks every installed package is compatible, which also runs after an Endstone
        update with no plugin changes. Returns the problems met; raises on the first one unless best_effort.
        """
        problems = []

        def fail(message: str):
            if not best_effort:
                raise ExtensionError(message)
            logger.error(message)
            problems.append(message)

        plugin_versions = {n: v for n, v in versions.items() if self.get(n).kind == 'plugin'}
        if self.runtime.supports_plugins and (plugin_versions or any(e.kind == 'plugin' for e in self.active())):
            try:
                await self._install_plugins(plugin_versions)
            except Exception as e:
                fail(f'Plugins {", ".join(plugin_versions) or "(check)"}: {e}')

        for name, version in versions.items():
            if self.get(name).kind == 'addon':
                try:
                    await self._install_addon(self.get(name), version)
                except Exception as e:
                    fail(f'Addon {name}: {e}')

        return problems

    async def _install_plugins(self, versions: dict[str, str | None]):
        state = self._state()
        install, uninstall, recorded = [], [], {}

        for name, version in versions.items():
            extension = self.get(name)
            if version is None:
                distribution = self._distribution(extension)
                if distribution:
                    uninstall.append(distribution)
                state.pop(name, None)
                continue

            release = await sources.release(extension.source, version)
            if release.requirement:
                install.append(release.requirement)
            else:
                install.append(f'{wheel_distribution(release.filename)} @ {release.url}')
                recorded[name] = {'distribution': wheel_distribution(release.filename), 'version': version}

        await self.runtime.change_plugins(install, uninstall)
        state.update(recorded)
        self._save_state(state)

    async def _install_addon(self, extension: ExtensionSettings, version: str | None):
        world = self.world()
        if world is None:
            raise AddonError('server.properties is missing; the world is not set up yet')

        if version is None:
            await asyncio.to_thread(world.remove, extension.name)
            logger.info(f'Removed addon {extension.name} from {world.level}')
            return

        release = await sources.release(extension.source, version)
        if not sources.runs_on(release, self.runtime.version()):
            raise AddonError(f'{extension.name} {version} needs BDS {release.target} or newer, and the server runs '
                             f'{self.runtime.version()}')
        with tempfile.TemporaryDirectory() as temp:
            archive = Path(temp) / release.filename
            logger.info(f'{Colors.BOLD}{Colors.BLUE}Downloading addon {extension.name} {version}...{Colors.END}')
            await sources.download(release.url, archive)
            world.world_dir.mkdir(parents=True, exist_ok=True)
            await asyncio.to_thread(world.install, extension.name, version, archive, self.runtime.version())
        logger.info(f'Installed addon {extension.name} {version} into {world.level}')

    # --- before every start ---

    async def prepare(self):
        """
        Install enabled extensions that are missing (latest, or the pin), switch to changed pins, and remove
        disabled ones Geode installed. Problems are logged, not raised: an extension never blocks the server.
        """
        changes = {}
        plugins = await self._plugins() if self.runtime.supports_plugins else {}

        for extension in self.settings:
            if not self.usable(extension):
                self.active()  # warns once
                continue
            try:
                installed = await self._installed(extension, plugins)
                if not extension.enabled:
                    if installed is not None:
                        changes[extension.name] = None
                elif extension.version and installed != extension.version:
                    changes[extension.name] = extension.version
                elif installed is None:
                    changes[extension.name] = (await sources.latest(extension.source, self.runtime.version())).version
            except Exception as e:
                logger.error(f'Extension {extension.name}: {e}')

        if changes:
            await self.install_versions(changes, best_effort=True)

    # --- after a start ---

    async def load_problems(self, lines: list[str]) -> dict[str, list[str]]:
        """
        Which active extensions did not load, read from the server's startup log. A plugin loaded if Endstone
        logged "Enabling <plugin> v..."; an addon's packs loaded if BDS did not report them missing and lists each
        behaviour pack in its pack stack.
        """
        problems: dict[str, list[str]] = {}
        plugins = await self._plugins() if self.runtime.supports_plugins else {}
        world = self.world()
        has_pack_stack = any('Pack Stack' in line for line in lines)

        for extension in self.active():
            found = []
            if extension.kind == 'plugin':
                installed = plugins.get(self._distribution(extension) or '')
                if installed is None:
                    found.append('not installed')
                for plugin in installed['plugins'] if installed else []:
                    name = re.escape(plugin)
                    errors = [l for l in lines if re.search(
                        rf"Error occurred when enabling {name}\b|Could not load plugin '{name}'|entry point '{name}'", l, re.I)]
                    found += errors
                    if not errors and not any(re.search(rf'\bEnabling {name} v', l, re.I) for l in lines):
                        found.append(f'plugin {plugin} was not enabled')
            elif world:
                packs = world.managed(extension.name)
                if not packs:
                    found.append('not installed')
                for pack in packs:
                    if any(f'(id: {pack.uuid}' in l and 'not found' in l for l in lines):
                        found.append(f'{pack.name} ({pack.uuid}) was not found by the server')
                    elif pack.type == 'behavior' and has_pack_stack and not any(
                            'Pack Stack' in l and pack.uuid in l for l in lines):
                        found.append(f'{pack.name} ({pack.uuid}) is not in the pack stack')
            found += self._log_check(extension, lines)
            if found:
                problems[extension.name] = found
        return problems

    @staticmethod
    def _log_check(extension: ExtensionSettings, lines: list[str]) -> list[str]:
        """The extension's own load_check patterns, e.g. Amethyst's "[Amethyst] Loaded" / "Error loading" lines."""
        check = extension.load_check
        if check is None:
            return []
        found = []
        if check.errors:
            found += [line for line in lines if re.search(check.errors, line)][:10]
        if check.expect and not any(re.search(check.expect, line) for line in lines):
            found.append(f'no log line matched {check.expect!r}')
        return found

    # --- listing ---

    async def describe(self) -> dict:
        plugins = await self._plugins() if self.runtime.supports_plugins else {}
        world = self.world()
        managed = []
        for extension in self.settings:
            installed = await self._installed(extension, plugins) if self.usable(extension) else None
            if not extension.enabled:
                state = 'disabled'
            elif not self.usable(extension):
                state = 'needs_endstone'
            else:
                state = 'installed' if installed else 'missing'
            managed.append({
                'name': extension.name,
                'kind': extension.kind,
                'source': extension.source.model_dump(),
                'enabled': extension.enabled,
                'strict': extension.strict,
                'pinned': extension.version,
                'installed': installed,
                'state': state,
            })

        known = {self._distribution(e) for e in self.settings if e.kind == 'plugin'}
        unmanaged = [{'kind': 'plugin', 'name': p['distribution'], 'version': p['version'], 'plugins': p['plugins'],
                      'location': 'endstone environment'}
                     for d, p in plugins.items() if d not in known and d != 'endstone']
        plugin_dir = self.runtime.server_dir / 'plugins'
        if self.runtime.supports_plugins and plugin_dir.is_dir():
            unmanaged += [{'kind': 'plugin', 'name': w.name, 'version': None, 'plugins': [],
                           'location': str(w.relative_to(self.runtime.server_dir))}
                          for w in sorted(plugin_dir.glob('*.whl'))]
        if world:
            unmanaged += await asyncio.to_thread(world.unmanaged)

        return {'level': world.level if world else None, 'managed': managed, 'unmanaged': unmanaged}


class ExtensionError(Exception):
    pass
