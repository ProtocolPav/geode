import asyncio
import heapq
import itertools
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

OperationKind = Literal['backup', 'map_render', 'restore', 'update', 'start', 'stop', 'restart']
OperationState = Literal['queued', 'running', 'succeeded', 'failed', 'cancelled']

# Lower runs first. Lifecycle operations only wait for the world lane step in progress, never for an upload or render.
PRIORITY: dict[str, int] = {
    'stop': 0, 'restart': 0, 'start': 0, 'restore': 0, 'update': 0,
    'backup': 1,
    'map_render': 2,
}
URGENT = -1  # An urgent stop goes before everything


class OperationRefused(Exception):
    """The operation cannot be queued now; the message says why and what to do instead."""


class OperationFailed(Exception):
    pass


@dataclass(eq=False)
class Operation:
    kind: OperationKind
    params: dict[str, Any] = field(default_factory=dict)
    triggers: list[str] = field(default_factory=list)
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    state: OperationState = 'queued'
    step: str | None = None  # What the operation is doing or waiting for, for people watching it
    error: str | None = None
    result: dict[str, Any] = field(default_factory=dict)
    created_at: datetime = field(default_factory=datetime.now)
    started_at: datetime | None = None
    finished_at: datetime | None = None
    task: asyncio.Task | None = field(default=None, repr=False)
    done: asyncio.Event = field(default_factory=asyncio.Event, repr=False)

    @property
    def priority(self) -> int:
        return URGENT if self.params.get('urgent') else PRIORITY[self.kind]

    @property
    def finished(self) -> bool:
        return self.state in ('succeeded', 'failed', 'cancelled')

    async def wait(self) -> 'Operation':
        await self.done.wait()
        return self

    def describe(self) -> dict[str, Any]:
        return {
            'id': self.id,
            'kind': self.kind,
            'state': self.state,
            'step': self.step,
            'triggers': list(self.triggers),
            'error': self.error,
            'result': self.result,
            'created_at': self.created_at,
            'started_at': self.started_at,
            'finished_at': self.finished_at,
        }


class Lane:
    """
    A lock that one operation holds at a time. Waiters are served by priority, then in the order they arrived.
    An operation becomes 'running' when it first gets a lane.
    """

    def __init__(self, name: str):
        self.name = name
        self.holder: Operation | None = None
        self._waiters: list[tuple[int, int, asyncio.Future, Operation]] = []
        self._order = itertools.count()

    def waiting(self) -> list[Operation]:
        return [op for _, _, future, op in sorted(self._waiters) if not future.done()]

    @asynccontextmanager
    async def hold(self, op: Operation, step: str | None = None):
        if self.holder is None and not self.waiting():
            self.holder = op
        else:
            future = asyncio.get_running_loop().create_future()
            heapq.heappush(self._waiters, (op.priority, next(self._order), future, op))
            op.step = f'waiting for the {self.name} lane'
            try:
                await future
            except asyncio.CancelledError:
                if self.holder is op:  # Granted just as it was cancelled: pass the lane on
                    self._release()
                raise

        if op.state == 'queued':
            op.state = 'running'
            op.started_at = datetime.now()
        op.step = step
        try:
            yield
        finally:
            self._release()

    def _release(self):
        self.holder = None
        while self._waiters:
            _, _, future, op = heapq.heappop(self._waiters)
            if not future.done():
                self.holder = op
                future.set_result(True)
                return


@dataclass
class Lanes:
    """The three lanes: world (the live world or the whole server), upload, render."""
    world: Lane = field(default_factory=lambda: Lane('world'))
    upload: Lane = field(default_factory=lambda: Lane('upload'))
    render: Lane = field(default_factory=lambda: Lane('render'))

    def all(self) -> tuple[Lane, Lane, Lane]:
        return self.world, self.upload, self.render


class ServerStopped(OperationFailed):
    """The server process exited while an operation was waiting for its output."""
