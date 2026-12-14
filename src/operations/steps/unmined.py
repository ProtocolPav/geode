"""Rendering the map from a snapshot with unmined (render lane)."""
import asyncio
from datetime import datetime

from sanic.log import logger

from src.operations.snapshots import Snapshot


async def render_snapshot(snapshot: Snapshot) -> dict[str, list[str]]:
    """Render the map layers from a snapshot with unmined. Returns the layers that rendered and those that failed."""
    world = snapshot.world.resolve()
    base_cmd = f"../unmined/unmined-cli web render --world='{world}'"

    # Make dynamic area based on nexuscore border sizes
    common_params = ' '.join([
        "--imageformat=png",
        "--zoomin=2",
        "--area='b((2111, 2111), (-2112, -2112))'",
        "--log-level=error",
        "--shadows=3d",
        "--chunkprocessors=1"
    ])

    # Make dynamic parameterization, based on user configurations
    # allow people to pass in their own blockstyles.txt via docker, for custom block palletes
    render_tasks = {
        'overworld': f"{base_cmd} --output='../unmined/overworld' --dimension=overworld --mapsettings='./map/Everthorn.json' {common_params}",
        'nether': f"{base_cmd} --output='../unmined/nether' --dimension=nether --mapsettings='./map/Nether.json' {common_params}",
        'subway': f"{base_cmd} --output='../unmined/subway' --dimension=overworld --mapsettings='./map/Subway.json' {common_params}",
        'the_end': f"{base_cmd} --output='../unmined/the_end' --dimension=end --mapsettings='./map/End.json' {common_params}"
    }

    processes = {}
    try:
        for layer, cmd in render_tasks.items():
            processes[layer] = await asyncio.create_subprocess_shell(
                cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)

        logger.info(f'Starting {len(render_tasks)} map renders...')
        start_time = datetime.now()
        codes = await asyncio.gather(*[p.wait() for p in processes.values()])
    finally:
        for process in processes.values():  # Cancelled (time limit, preemption): stop unmined too
            if process.returncode is None:
                process.kill()

    completed = [layer for layer, code in zip(processes, codes) if code == 0]
    failed = [layer for layer in processes if layer not in completed]
    duration = datetime.now() - start_time
    logger.info(f'Map render finished in {duration.seconds // 60}m {duration.seconds % 60}s. '
                f'Completed: {", ".join(completed) or "none"}. Failed: {", ".join(failed) or "none"}')
    return {'completed': completed, 'failed': failed}
