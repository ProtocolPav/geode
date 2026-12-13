from typing import Literal

from pydantic import BaseModel, ConfigDict


class EndstoneSettings(BaseModel):
    model_config = ConfigDict(extra='forbid')

    # Pins. A version holds that package on purpose; None follows the latest release through Geode's
    # update flow (backup, install, start, roll back if the server does not start).
    version: str | None = None
    endweave: bool = True  # Install Endweave, so clients on other protocol versions can join
    endweave_version: str | None = None
    path: str = '/endstone'  # Holds the Endstone virtual environment, apart from Geode's and from server/


class ServerSettings(BaseModel):
    model_config = ConfigDict(extra='forbid')

    runtime: Literal['bds', 'endstone'] = 'bds'
    endstone: EndstoneSettings = EndstoneSettings()


def server_settings(config) -> ServerSettings:
    """
    The `server:` section of the config, validated. A typo in a key or the runtime name fails loudly.
    """
    return ServerSettings.model_validate(config.get('server') or {})
