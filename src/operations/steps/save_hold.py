"""
The world lane's one step that touches the live world: save hold -> save query -> copy -> save resume.
Every wait has a time limit, and the hold is always released, so a save hold can never outlive its operation.
"""
import asyncio
import time
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, AsyncIterator

from sanic.log import logger

from src.operations.context import Limits
from src.operations.models import OperationFailed

if TYPE_CHECKING:
    from src.server import BedrockServer

QUERY_RETRY = 1  # seconds between save queries while BDS reports "A previous save has not been completed"


@asynccontextmanager
async def held_world(server: 'BedrockServer', limits: Limits) -> AsyncIterator[tuple]:
    """
    Hold the running server's saves for the duration of the block, which gets the file list save query gave:
    (path relative to worlds/, length) pairs, the files as they are while the hold lasts.

        async with held_world(server, limits) as files:
            ...copy the files...

    Raises OperationFailed when a step overruns or the server stops. When the block ends, however it ends, save
    resume is sent and confirmed, so a hold never outlives its operation.
    """
    resume_deadline = time.monotonic() + limits.resume
    server.saving = True  # The backup parsers only run while this is set
    try:
        acknowledged = server.expect('backup.hold', 'backup.hold.error')
        await server.send_command('save hold')
        await _wait(acknowledged, limits.hold, 'save hold was not acknowledged')

        yield await _query(server, limits.query)
    finally:
        try:
            await _resume(server, resume_deadline, limits)
        finally:
            server.saving = False


async def _query(server: 'BedrockServer', timeout: float) -> tuple:
    deadline = time.monotonic() + timeout
    while True:
        answer = server.expect('backup.query', 'backup.error')
        await server.send_command('save query')
        name, args = await _wait(answer, deadline - time.monotonic(), 'save query did not list the files')
        if name == 'backup.query':
            return args
        await asyncio.sleep(QUERY_RETRY)  # "A previous save has not been completed": ask again


async def _resume(server: 'BedrockServer', deadline: float, limits: Limits):
    """
    Send save resume and wait for it to be confirmed; send it once more if it is not. When the operation is being
    cancelled (an urgent stop, preemption), send it once and wait briefly: what comes next stops the server, which
    ends any hold, and must not wait minutes for it.
    """
    task = asyncio.current_task()
    if task is not None and task.cancelling():
        await _resume_once(server, limits.cancelled_resume)
        return

    for attempt in range(2):
        if not server.running:
            return  # No process, no hold
        resumed = server.expect('backup.resume')
        try:
            await server.send_command('save resume')
            await _wait(resumed, max(deadline - time.monotonic(), limits.resume_min), 'save resume was not confirmed')
            return
        except OperationFailed as e:
            logger.error(f'{e}' + ('. Sending save resume again' if attempt == 0 else ''))
        except (OSError, RuntimeError) as e:  # stdin closed: the server is going away
            logger.error(f'Could not send save resume: {e}')
            return
    raise OperationFailed('save resume was not confirmed: the world may still be held')


async def _resume_once(server: 'BedrockServer', wait: float):
    if not server.running:
        return
    resumed = server.expect('backup.resume')
    try:
        await server.send_command('save resume')
        await _wait(resumed, wait, 'save resume was not confirmed')
    except (OperationFailed, OSError, RuntimeError) as e:
        logger.warning(f'{e} (operation cancelled)')


async def _wait(future: asyncio.Future, timeout: float, message: str):
    try:
        return await asyncio.wait_for(future, max(timeout, 0))
    except asyncio.TimeoutError:
        raise OperationFailed(f'{message} within the time limit')
