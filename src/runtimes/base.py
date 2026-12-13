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

    async def available_update(self) -> str | None:
        """The version an update would install, or None if there is nothing to update."""
        return None
