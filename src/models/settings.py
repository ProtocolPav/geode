from typing import Literal

from pydantic import BaseModel, ConfigDict


class BdsSettings(BaseModel):
    model_config = ConfigDict(extra='forbid')

    # Pin. None follows the latest stable BDS through Geode's update flow; a version holds it on purpose.
    version: str | None = None


class EndstoneSettings(BaseModel):
    model_config = ConfigDict(extra='forbid')

    # Pin. None follows the latest Endstone release through Geode's update flow; a version holds it on purpose.
    # Endstone installs the BDS version it supports.
    version: str | None = None
    path: str = '/endstone'  # Holds the Endstone virtual environment, apart from Geode's and from server/


class ServerSettings(BaseModel):
    model_config = ConfigDict(extra='forbid')

    runtime: Literal['bds', 'endstone'] = 'bds'
    bds: BdsSettings = BdsSettings()
    endstone: EndstoneSettings = EndstoneSettings()


def server_settings(config) -> ServerSettings:
    """
    The `server:` section of the config, validated. A typo in a key or the runtime name fails loudly.
    """
    return ServerSettings.model_validate(config.get('server') or {})
