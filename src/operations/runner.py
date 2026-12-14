import asyncio
from collections import deque
from datetime import datetime
from typing import TYPE_CHECKING

from sanic.log import logger

from src.handlers.relay import RelayHandler
from src.operations.activity import ActivityTracker
from src.operations.context import Ctx, Limits
from src.operations.kinds import RUN, backup
from src.operations.models import Lanes, Operation, OperationKind, OperationRefused
from src.operations.snapshots import SnapshotStore
from src.operations.steps import Steps

if TYPE_CHECKING:
    from src.server import BedrockServer
    from src.updates import UpdateManager

# Operations an urgent stop must not cut off: they are part-way through changing the server's files
NOT_INTERRUPTIBLE = ('update', 'restore')
# Operations an urgent stop cancels while they are queued: they would start the server again
STARTS_SERVER = ('start', 'restart', 'update', 'restore')
LIFECYCLE = ('start', 'stop', 'restart')  # The last of these requests wins
HISTORY = 100  # finished operations kept for GET /operations


class OperationRunner:
    """
    Runs every operation that needs the world or the server: backups, map renders, restores, updates, starts, stops
    and restarts. Work is split into three lanes by the resource it needs, so a slow step never blocks a fast one:

    - world: save hold -> save query -> copy to a snapshot -> save resume (seconds), or a whole lifecycle operation
      (start, stop, restart, restore, update), which needs the server to itself.
    - upload: zip and upload a backup from its snapshot.
    - render: unmined, from a snapshot.

    A backup is world lane then upload lane; a map render is world lane (skipped if nobody played since the latest
    snapshot) then render lane. Waiters get a lane by priority (lifecycle, then backups, then renders), so a stop
    waits only for the world step in progress, never for an upload or a render. A new request joins a queued
    operation of the same kind instead of adding another; backups are never dropped.
    """

    def __init__(self, server: 'BedrockServer', updates: 'UpdateManager', activity: ActivityTracker,
                 snapshots: SnapshotStore | None = None, limits: Limits = Limits(), steps: Steps | None = None):
        self.server = server
        self.updates = updates
        self.snapshots = snapshots or SnapshotStore()
        self.activity = activity  # Owned by Geode; map renders and GET /operations read it
        self.lanes = Lanes()
        self.active: list[Operation] = []
        self.history: deque[Operation] = deque(maxlen=HISTORY)
        self.last_backup: str | None = None
        self.limits = limits
        self.steps = steps or Steps()

    @property
    def server_path(self):
        return self.server.runtime.server_dir

    def ctx(self) -> Ctx:
        return Ctx(self.server, self.snapshots, self.activity, self.updates, self.steps, self.lanes, self.limits,
                   self.submit)

    # Queue

    def submit(self, kind: OperationKind, trigger: str, **params) -> Operation:
        """
        Queue an operation and return it. If one of the same kind (and the same backup, for a restore) is already
        queued, the request joins it and gets its id; an update also joins one that is running. A start, stop or
        restart joins only if no other of them is queued after it, so the last request wins: stop, start, stop ends
        stopped.

        An urgent stop (urgent=True) goes before everything queued and cancels the operation holding the world lane,
        so it waits seconds at most, and every start, restart, update and restore still queued, which would start the
        server again. It is refused while an update or restore is changing the server's files.
        """
        self._refuse_pointless(kind)
        holder = self.lanes.world.holder
        if kind == 'stop' and params.get('urgent') and holder and holder.kind in NOT_INTERRUPTIBLE:
            raise OperationRefused(f'A {holder.kind} ({holder.id}) is changing the server files and cannot be cut off. '
                                   f'Wait for it, or kill the server.')

        for i, op in enumerate(self.active):
            if op.kind != kind or op.params != params:
                continue
            if kind in LIFECYCLE and any(later.kind in LIFECYCLE and later.kind != kind for later in self.active[i + 1:]):
                continue  # Joining would undo the request queued after it
            if op.state == 'queued' or (kind == 'update' and op.state == 'running'):
                op.triggers.append(trigger)
                return op

        op = Operation(kind, params=params, triggers=[trigger])
        self.active.append(op)
        op.task = asyncio.create_task(self._run(op), name=f'Operation {kind} {op.id}')
        op.task.add_done_callback(lambda _: self._never_ran(op))
        logger.info(f'Queued {kind} {op.id} ({trigger})')

        if op.priority < 0:
            if holder and holder.task and not holder.task.done():
                logger.warning(f'Urgent stop: cancelling {holder.kind} {holder.id}')
                holder.task.cancel()
            undone = [queued for queued in self.active
                      if queued.kind in STARTS_SERVER and queued.state == 'queued' and queued.task]
            for queued in undone:
                logger.warning(f'Urgent stop: cancelling the queued {queued.kind} {queued.id}')
                queued.task.cancel()
            op.result = {'cancelled': [o.id for o in ([holder] if holder else []) + undone]}
        return op

    def _refuse_pointless(self, kind: OperationKind):
        """
        Stopping a stopped server or starting a running one is refused at once, rather than queued to fail and alert
        Discord. Unless an operation in the queue will change that first.
        """
        pending = {op.kind for op in self.active}
        if kind == 'stop' and not self.server.running and not pending & set(STARTS_SERVER):
            raise OperationRefused('The server is not running')
        if kind == 'start' and self.server.running and not pending & {'stop', 'restart'}:
            raise OperationRefused(f'The server is already running ({self.server.status})')

    def get(self, op_id: str) -> Operation | None:
        return next((op for op in [*self.active, *self.history] if op.id == op_id), None)

    def find(self, kind: OperationKind) -> Operation | None:
        """The queued or running operation of this kind, if any."""
        return next((op for op in self.active if op.kind == kind), None)

    def describe(self) -> dict:
        lanes = {lane.name: {'holder': lane.holder.id if lane.holder else None,
                             'waiting': [op.id for op in lane.waiting()]}
                 for lane in self.lanes.all()}
        return {
            'active': [op.describe() for op in self.active],
            'recent': [op.describe() for op in reversed(self.history)],
            'lanes': lanes,
            'activity': self.activity.describe(),
        }

    async def _run(self, op: Operation):
        try:
            result = await RUN[op.kind](op, self.ctx())
            if op.kind == 'backup':
                self.last_backup = result['path']
            op.result = result or {}
            op.state = 'succeeded'
            logger.info(f'{op.kind} {op.id} succeeded')
        except asyncio.CancelledError:
            op.state = 'cancelled'
            logger.warning(f'{op.kind} {op.id} was cancelled')
        except Exception as e:
            op.state = 'failed'
            op.error = str(e) or e.__class__.__name__
            logger.error(f'{op.kind} {op.id} failed: {op.error}')
        finally:
            op.step = None
            op.finished_at = datetime.now()
            if op in self.active:
                self.active.remove(op)
            self.history.append(op)
            op.done.set()
        if op.state == 'failed':
            await self._alert(op)  # After the operation is closed: a slow Discord never holds it open

    def _never_ran(self, op: Operation):
        """
        A task cancelled before its first step (preemption right after a submit) never runs _run, so nothing would
        close the operation or release the snapshot it was given: do both here.
        """
        if op.done.is_set():
            return
        op.state = 'cancelled'
        op.finished_at = datetime.now()
        if op in self.active:
            self.active.remove(op)
        self.history.append(op)
        snapshot = op.params.get('snapshot')
        if snapshot is not None:
            snapshot.uploading = False
            self.snapshots.release(snapshot)  # Keeps its pending-upload marker: uploaded after the next start
        op.done.set()
        logger.warning(f'{op.kind} {op.id} was cancelled before it started')

    async def _alert(self, op: Operation):
        async def relay():
            await RelayHandler.relay_operation_failed(await self.server.api.get(), op.kind, op.error)
        try:
            await asyncio.wait_for(relay(), self.limits.alert)
        except Exception as e:
            logger.error(f'Could not send the failure alert to Discord: {e}')

    async def cancel_all(self):
        """
        Cancel every queued and running operation, giving them limits.cancel_grace seconds to clean up (a world step sends save
        resume). For preemption: the remaining time goes to stopping the server. A backup whose upload is cancelled
        keeps its snapshot and is uploaded after the next start (retry_pending_uploads).
        """
        tasks = [op.task for op in self.active if op.task and not op.task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=self.limits.cancel_grace)

    def retry_pending_uploads(self):
        """At start: upload the backups an earlier run did not (cut off, or failed)."""
        backup.retry_uploads(self.ctx(), 'not uploaded before')
