from abc import ABC, abstractmethod
from pathlib import Path

SERVER_DIR = Path('../server/')


class ServerRuntime(ABC):
    """
    Everything that differs between running plain BDS and running it through another launcher.
    BedrockServer and UpdateManager only talk to the server through this interface; if a runtime difference
    shows up outside src/runtimes/, this class is missing a method.

    Versions are dicts of component -> version, e.g. {'minecraft': '1.26.70.3'} or {'endstone': '0.11.17'}.
    """
    name: str

    # Files in server_dir that an install overwrites and that rollback must put back from a snapshot. Empty when
    # install_versions() can reinstall an earlier version by itself.
    rollback_files: tuple[str, ...] = ()

    # Whether the runtime loads Python plugins (extensions of kind "plugin")
    supports_plugins: bool = False

    def __init__(self, server_dir: Path = SERVER_DIR):
        self.server_dir = server_dir

    @abstractmethod
    async def prepare(self) -> None:
        """
        Before a start: install the server if it is missing and apply the pins. Never upgrades an unpinned
        install; upgrades go through UpdateManager, which backs up first and can roll back.
        """

    @abstractmethod
    def command(self) -> list[str]:
        """The command line that starts the server, run from server_dir."""

    def env(self) -> dict[str, str] | None:
        """Environment for the server process. None inherits Geode's."""
        return None

    @abstractmethod
    def version(self) -> str | None:
        """The installed Minecraft version, or None if unknown."""

    @abstractmethod
    def message(self, raw: str) -> str:
        """Strip the runtime's log prefix (timestamp, level) from a console line."""

    @abstractmethod
    async def installed_versions(self) -> dict[str, str | None]:
        """Installed version of each component."""

    @abstractmethod
    def pinned_versions(self) -> dict[str, str]:
        """Components held at a version on purpose."""

    @abstractmethod
    async def available_update(self) -> dict[str, str] | None:
        """Newer versions of the unpinned components, or None if there is nothing to update."""

    @abstractmethod
    async def install_versions(self, versions: dict[str, str]) -> None:
        """Install exactly these versions, newer or older."""

    async def plugins(self) -> list[dict]:
        """
        Installed plugin packages: [{'distribution', 'version', 'plugins': [plugin names]}]. Empty when the runtime
        has no plugins.
        """
        return []

    async def change_plugins(self, install: list[str], uninstall: list[str]) -> None:
        """
        Install requirements (e.g. "endstone-endweave==0.7.0" or a wheel URL) and uninstall distributions, keeping
        the runtime's own version, then check that everything installed is compatible. Raises on a conflict.
        """
        raise NotImplementedError(f'The {self.name} runtime does not load plugins')
