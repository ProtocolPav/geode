"""
Running blocking work (file copies, zips, uploads) in a thread. asyncio cannot interrupt a thread, so a cancelled
operation would end while its thread kept going: reading a snapshot that is then deleted, or writing server files
while the next operation starts the server. These helpers make the operation wait for its thread instead.
"""
import asyncio
import threading
from typing import Callable, TypeVar

from sanic.log import logger

T = TypeVar('T')
STOP_WAIT = 30  # seconds a stopped thread gets to finish the step it is in (an upload call cannot be cut off)


class Stopped(Exception):
    """Raised inside a thread that saw its stop flag."""


async def run_stoppable(fn: Callable[..., T], *args) -> T:
    """
    Run fn(*args, stop) in a thread. When the caller is cancelled (or its time limit runs out), `stop` is set and
    the thread gets STOP_WAIT seconds to notice it and end, before the cancellation goes on. fn checks the flag
    between steps (raise Stopped).
    """
    stop = threading.Event()
    work = asyncio.ensure_future(asyncio.to_thread(fn, *args, stop))
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        stop.set()
        done, _ = await asyncio.wait({work}, timeout=STOP_WAIT)
        if not done:
            logger.warning(f'{getattr(fn, "__name__", fn)} did not stop within {STOP_WAIT}s; it is left to finish')
        elif not work.cancelled() and work.exception() is not None and not isinstance(work.exception(), Stopped):
            logger.warning(f'{getattr(fn, "__name__", fn)} failed while stopping: {work.exception()}')
        raise


async def run_to_end(fn: Callable[..., T], *args) -> T:
    """
    Run fn(*args) in a thread that must not stop halfway (putting a backup's files in place). A cancellation waits
    for it to finish, then goes on.
    """
    work = asyncio.ensure_future(asyncio.to_thread(fn, *args))
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        logger.warning(f'Cancelled: waiting for {getattr(fn, "__name__", fn)} to finish first')
        await asyncio.wait({work})
        raise


async def finish_first(awaitable):
    """
    Await something that must not stop halfway (installing the server or its plugins). A cancellation waits for it
    to finish, then goes on.
    """
    task = asyncio.ensure_future(awaitable)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        logger.warning('Cancelled: finishing the install in progress first')
        await asyncio.wait({task})
        raise


def check(stop: threading.Event | None, what: str):
    if stop is not None and stop.is_set():
        raise Stopped(f'Stopped while {what}')
