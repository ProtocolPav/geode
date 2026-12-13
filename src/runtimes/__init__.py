from src.models.settings import server_settings
from src.runtimes.base import ServerRuntime
from src.runtimes.bds import BdsRuntime
from src.runtimes.endstone import EndstoneRuntime


def get_runtime(config) -> ServerRuntime:
    """
    The server runtime chosen by `server.runtime` in the config.
    """
    settings = server_settings(config)

    match settings.runtime:
        case 'bds':
            return BdsRuntime(settings.bds)
        case 'endstone':
            return EndstoneRuntime(settings.endstone)
        case _:
            raise ValueError(f'Unknown server runtime: {settings.runtime}')
