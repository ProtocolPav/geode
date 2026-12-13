from abc import ABC, abstractmethod
from pathlib import Path

SERVER_DIR = Path('../server/')


class ServerRuntime(ABC):
    """
    Everything that differs between running plain BDS and running it through another launcher.
    BedrockServer only talks to the server through this interface; if a runtime difference shows up
    outside src/runtimes/, this class is missing a method.
    """
    name: str

    def __init__(self, server_dir: Path = SERVER_DIR):
        self.server_dir = server_dir

    @abstractmethod
    async def prepare(self, update: bool) -> None:
        """
        Make sure the server is installed before a start.

        :param update: Whether to update an existing install. A missing server is always installed.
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

    # Whether Geode can roll an update back: install_versions() takes any earlier versions, and
    # rollback_files lists what the server install overwrites in server_dir.
    supports_rollback: bool = False
    rollback_files: tuple[str, ...] = ()

    async def installed_versions(self) -> dict[str, str | None]:
        """Installed version of each component, e.g. {'minecraft': '1.26.70.3'}."""
        return {'minecraft': self.version()}

    def pinned_versions(self) -> dict[str, str]:
        """Components held at a version on purpose."""
        return {}

    async def available_update(self) -> dict[str, str] | None:
        """The components an update would change, with their new versions, or None if there is nothing to update."""
        return None

    async def install_versions(self, versions: dict[str, str | None]) -> None:
        """Install exactly these component versions (None removes an optional component). Rollback runtimes only."""
        raise NotImplementedError
