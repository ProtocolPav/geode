"""
Starting and stopping the server process, each with a time limit. Used by the lifecycle operations, restores,
updates and preemption.
"""
import asyncio
from typing import TYPE_CHECKING, Callable

from sanic.log import logger

from src.operations.models import OperationFailed

if TYPE_CHECKING:
    from src.server import BedrockServer


async def start(server: 'BedrockServer', timeout: float):
    """Start the server and wait until it reports started. Fails if its process exits first or it takes too long."""
    if server.running and server.status == 'started':
        return
    await server.start()
    await wait_for(lambda: server.status == 'started', timeout, 'The server did not start',
                   fail_if=lambda: not server.running)


async def stop(server: 'BedrockServer', timeout: float):
    """Send stop and wait until the process has exited."""
    await server.stop()
    await wait_for(lambda: not server.running and server.status == 'stopped', timeout, 'The server did not stop')


async def stop_urgently(server: 'BedrockServer', timeout: float) -> bool:
    """
    Stop the server now: ask it to stop, and kill it if it has not exited within `timeout` seconds. A server that is
    still starting is killed at once (nobody has played on it yet). Returns whether it was killed. For urgent stops
    and preemption, which do not wait in the queue.
    """
    if not server.running:
        return False
    if server.status == 'started':
        try:
            await server.stop()
        except Exception as e:
            logger.warning(f'Could not ask the server to stop: {e}')
        try:
            await wait_for(lambda: not server.running and server.status == 'stopped', timeout, 'The server did not stop')
            return False
        except OperationFailed as e:
            logger.warning(f'{e}. Killing it')
    elif server.status == 'stopping':
        try:
            await wait_for(lambda: not server.running, timeout, 'The server did not stop')
            return False
        except OperationFailed as e:
            logger.warning(f'{e}. Killing it')
    if not server.running:  # Exited just now
        return False
    await server.kill()
    return True


async def wait_for(condition: Callable[[], bool], timeout: float, message: str,
                   fail_if: Callable[[], bool] | None = None):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not condition():
        if fail_if and fail_if():
            raise OperationFailed(f'{message}: its process exited')
        if loop.time() > deadline:
            raise OperationFailed(f'{message} within {timeout:.0f}s')
        await asyncio.sleep(0.1)
