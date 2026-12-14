"""Rendering the map from a snapshot with unmined (render lane)."""
import asyncio
from datetime import datetime

from sanic.log import logger

from src.operations.snapshots import Snapshot


UNMINED = '../unmined/unmined-cli'
COMMON_ARGS = [
    '--imageformat=png',
    '--zoomin=2',
    '--area=b((2111, 2111), (-2112, -2112))',  # TODO: from Nexuscore's border sizes
    '--log-level=error',
    '--shadows=3d',
    '--chunkprocessors=1',
]
# Layer -> (dimension, map settings). TODO: from the user's configuration (custom blockstyles.txt through docker)
LAYERS = {
    'overworld': ('overworld', './map/Everthorn.json'),
    'nether': ('nether', './map/Nether.json'),
    'subway': ('overworld', './map/Subway.json'),
    'the_end': ('end', './map/End.json'),
}


async def render_snapshot(snapshot: Snapshot) -> dict[str, list[str]]:
    """
    Render the map layers from a snapshot with unmined. Returns the layers that rendered and those that failed.
    Cancelled (time limit, preemption), every unmined is killed and waited for before the snapshot is let go.
    """
    world = snapshot.world.resolve()
    processes = {}
    try:
        for layer, (dimension, settings) in LAYERS.items():
            processes[layer] = await asyncio.create_subprocess_exec(
                UNMINED, 'web', 'render', f'--world={world}', f'--output=../unmined/{layer}',
                f'--dimension={dimension}', f'--mapsettings={settings}', *COMMON_ARGS,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)

        logger.info(f'Starting {len(LAYERS)} map renders...')
        start_time = datetime.now()
        codes = await asyncio.gather(*[p.wait() for p in processes.values()])
    finally:
        await _kill(processes.values())

    completed = [layer for layer, code in zip(processes, codes) if code == 0]
    failed = [layer for layer in processes if layer not in completed]
    duration = datetime.now() - start_time
    logger.info(f'Map render finished in {duration.seconds // 60}m {duration.seconds % 60}s. '
                f'Completed: {", ".join(completed) or "none"}. Failed: {", ".join(failed) or "none"}')
    return {'completed': completed, 'failed': failed}


async def _kill(processes):
    running = [p for p in processes if p.returncode is None]
    for process in running:
        try:
            process.kill()
        except ProcessLookupError:
            pass
    if running:
        await asyncio.shield(asyncio.gather(*[p.wait() for p in running]))
