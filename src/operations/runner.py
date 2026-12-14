import asyncio
from collections import deque
from datetime import datetime
from dataclasses import asdict
from typing import TYPE_CHECKING, Awaitable, Callable

from sanic.log import logger

from src.handlers import backup as backup_steps
from src.handlers.relay import RelayHandler
from src.handlers.restoration import RestorationHandler
from src.operations import world
from src.operations.activity import ActivityTracker
from src.operations.models import Lane, Operation, OperationFailed, OperationKind, OperationRefused
from src.operations.snapshots import Snapshot, SnapshotStore

if TYPE_CHECKING:
    from src.server import BedrockServer
    from src.updates import UpdateManager

UPLOAD_TIMEOUT = 60 * 60  # seconds a backup's zip and upload may take
RENDER_TIMEOUT = 3 * 60 * 60  # seconds a map render may take
STOP_TIMEOUT = 2 * 60  # seconds for the server to stop
URGENT_STOP_TIMEOUT = 30  # seconds an urgent stop waits for the server to exit before killing it
# Operations an urgent stop must not cut off: they are part-way through changing the server's files
NOT_INTERRUPTIBLE = ('update', 'restore')
START_TIMEOUT = 15 * 60  # seconds for the server to report started (Endstone may download BDS first)
HISTORY = 100  # finished operations kept for GET /operations
CANCEL_GRACE = 10  # seconds cancelled operations get to clean up (send save resume) on preemption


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

    def __init__(self, server: 'BedrockServer', updates: 'UpdateManager', snapshots: SnapshotStore | None = None,
                 activity: ActivityTracker | None = None):
        self.server = server
        self.updates = updates
        self.snapshots = snapshots or SnapshotStore()
        self.activity = activity or ActivityTracker(server)
        self.world = Lane('world')
        self.upload = Lane('upload')
        self.render = Lane('render')
        self.active: list[Operation] = []
        self.history: deque[Operation] = deque(maxlen=HISTORY)
        self.last_backup: str | None = None

        # The steps, replaceable in tests
        self.copy_live_world: Callable[..., Awaitable[tuple]] = world.copy_live_world
        self.upload_snapshot: Callable[[Snapshot], Awaitable[str]] = backup_steps.upload_snapshot
        self.render_snapshot: Callable[[Snapshot], Awaitable[dict]] = backup_steps.render_snapshot
        self.restore_files: Callable[[str], Awaitable[None]] = lambda path: RestorationHandler(path).restore_backup()
        self.copy_timeout = world.COPY_TIMEOUT
        self.upload_timeout = UPLOAD_TIMEOUT
        self.render_timeout = RENDER_TIMEOUT
        self.stop_timeout = STOP_TIMEOUT
        self.urgent_stop_timeout = URGENT_STOP_TIMEOUT
        self.start_timeout = START_TIMEOUT

    @property
    def server_path(self):
        return self.server.runtime.server_dir

    # Queue

    def submit(self, kind: OperationKind, trigger: str, **params) -> Operation:
        """
        Queue an operation and return it. If one of the same kind (and the same backup, for a restore) is already
        queued, the request joins it and gets its id; an update also joins one that is running.

        An urgent stop (urgent=True) goes before everything queued and cancels the operation holding the world lane,
        so it waits seconds at most. It is refused while an update or restore is changing the server's files.
        """
        holder = self.world.holder
        if kind == 'stop' and params.get('urgent') and holder and holder.kind in NOT_INTERRUPTIBLE:
            raise OperationRefused(f'A {holder.kind} ({holder.id}) is changing the server files and cannot be cut off. '
                                   f'Wait for it, or kill the server.')

        for op in self.active:
            if op.kind != kind or op.params != params:
                continue
            if op.state == 'queued' or (kind == 'update' and op.state == 'running'):
                op.triggers.append(trigger)
                return op

        op = Operation(kind, params=params, triggers=[trigger])
        self.active.append(op)
        op.task = asyncio.create_task(self._run(op), name=f'Operation {kind} {op.id}')
        logger.info(f'Queued {kind} {op.id} ({trigger})')

        if op.priority < 0 and holder and holder.task and not holder.task.done():
            logger.warning(f'Urgent stop: cancelling {holder.kind} {holder.id}')
            holder.task.cancel()
        return op

    def get(self, op_id: str) -> Operation | None:
        return next((op for op in [*self.active, *self.history] if op.id == op_id), None)

    def find(self, kind: OperationKind) -> Operation | None:
        """The queued or running operation of this kind, if any."""
        return next((op for op in self.active if op.kind == kind), None)

    def describe(self) -> dict:
        lanes = {lane.name: {'holder': lane.holder.id if lane.holder else None,
                             'waiting': [op.id for op in lane.waiting()]}
                 for lane in (self.world, self.upload, self.render)}
        return {
            'active': [op.describe() for op in self.active],
            'recent': [op.describe() for op in reversed(self.history)],
            'lanes': lanes,
            'activity': self.activity.describe(),
        }

    async def _run(self, op: Operation):
        try:
            result = await getattr(self, f'_{op.kind}')(op)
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
            await self._alert(op)
        finally:
            op.step = None
            op.finished_at = datetime.now()
            if op in self.active:
                self.active.remove(op)
            self.history.append(op)
            op.done.set()

    async def _alert(self, op: Operation):
        try:
            await RelayHandler.relay_operation_failed(await self.server.api.get(), op.kind, op.error)
        except Exception as e:
            logger.error(f'Could not send the failure alert to Discord: {e}')

    async def cancel_all(self, grace: float = CANCEL_GRACE):
        """
        Cancel every queued and running operation, giving them `grace` seconds to clean up (a world step sends save
        resume). For preemption: the remaining time goes to stopping the server. A backup whose upload is cancelled
        keeps its snapshot and is uploaded after the next start (retry_pending_uploads).
        """
        tasks = [op.task for op in self.active if op.task and not op.task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=grace)

    def retry_pending_uploads(self):
        for snapshot in self.snapshots.pending_uploads():
            if not any(op.params.get('snapshot') is snapshot for op in self.active):
                self.submit('backup', 'upload interrupted before', snapshot=self.snapshots.acquire(snapshot))

    # World lane

    async def _take_snapshot(self, op: Operation) -> Snapshot:
        """Copy the world and the files a backup includes into a new snapshot. The caller holds the world lane."""
        assert self.world.holder is op, 'a snapshot needs the world lane'
        status = self.server.status
        if status not in ('started', 'stopped') or (status == 'stopped' and self.server.running):
            raise OperationFailed(f'Cannot copy the world while the server is {status}')

        snapshot = self.snapshots.create(backup_steps.level_name(self.server_path))
        try:
            if status == 'started':
                op.step = 'copying the world (save hold)'
                await self.copy_live_world(self.server, snapshot.path)
            else:
                op.step = 'copying the world from disk'
                files = await asyncio.to_thread(backup_steps.world_files_on_disk, snapshot.level_name, self.server_path)
                await world.copy_files(files, snapshot.path, self.server_path, self.copy_timeout)
            await asyncio.to_thread(backup_steps.copy_extras, snapshot.path, self.server_path)
        except BaseException:
            self.snapshots.discard(snapshot)
            raise
        self.snapshots.complete(snapshot)
        return snapshot

    async def backup_now(self) -> str:
        """
        For an operation that holds the world lane (update, restore): back up right away, skipping the queue, and
        return the backup's path.
        """
        op = self.world.holder
        assert op is not None, 'backup_now needs the world lane'
        snapshot = await self._take_snapshot(op)
        try:
            async with self.upload.hold(op, 'uploading the backup'):
                path = await asyncio.wait_for(self.upload_snapshot(snapshot), self.upload_timeout)
            self.last_backup = path
            return path
        finally:
            op.step = None
            self.snapshots.release(snapshot)

    # Operations

    async def _backup(self, op: Operation) -> dict:
        snapshot: Snapshot | None = op.params.get('snapshot')  # Retrying an interrupted upload
        if snapshot is None:
            async with self.world.hold(op):
                snapshot = await self._take_snapshot(op)
                snapshot.mark_pending_upload(True)

        try:
            async with self.upload.hold(op, 'uploading'):
                path = await asyncio.wait_for(self.upload_snapshot(snapshot), self.upload_timeout)
        except asyncio.CancelledError:
            raise  # Keeps the pending-upload marker: uploaded after the next start
        except asyncio.TimeoutError:
            snapshot.mark_pending_upload(False)
            raise OperationFailed(f'The upload took longer than {self.upload_timeout}s')
        except BaseException:
            snapshot.mark_pending_upload(False)
            raise
        finally:
            self.snapshots.release(snapshot)

        snapshot.mark_pending_upload(False)
        self.snapshots.cleanup()
        self.last_backup = path
        return {'path': path, 'snapshot': snapshot.created_at.isoformat()}

    async def _map_render(self, op: Operation) -> dict:
        latest = self.snapshots.latest()
        if latest and not self.activity.changed_since(latest.created_at):
            snapshot = self.snapshots.acquire(latest)
        else:
            async with self.world.hold(op):
                snapshot = await self._take_snapshot(op)

        try:
            async with self.render.hold(op, 'rendering'):
                if self.server.status == 'started':
                    self.server.emit('broadcast.announcement', 'A Map Update is in progress. Expect reduced server performance.')
                try:
                    layers = await asyncio.wait_for(self.render_snapshot(snapshot), self.render_timeout)
                except asyncio.TimeoutError:
                    raise OperationFailed(f'The map render took longer than {self.render_timeout}s')
        finally:
            self.snapshots.release(snapshot)

        if layers.get('completed') and self.server.status == 'started':
            self.server.emit('broadcast.message', 'Map Update complete!')
        if not layers.get('completed'):
            raise OperationFailed(f'No map layer rendered ({", ".join(layers.get("failed", []))} failed)')
        return {**layers, 'snapshot': snapshot.created_at.isoformat()}

    async def _start(self, op: Operation) -> dict:
        async with self.world.hold(op, 'starting the server'):
            await self._start_server()
        return {}

    async def _stop(self, op: Operation) -> dict:
        async with self.world.hold(op, 'stopping the server'):
            if op.params.get('urgent'):
                if not self.server.running:
                    raise OperationFailed('The server is not running')
                return {'killed': await self.stop_server_urgently(self.urgent_stop_timeout)}
            await self._stop_server()
        return {}

    async def _restart(self, op: Operation) -> dict:
        async with self.world.hold(op, 'stopping the server'):
            await self._stop_server()
            op.step = 'starting the server'
            await self._start_server()
        return {}

    async def _restore(self, op: Operation) -> dict:
        path = op.params['path']
        async with self.world.hold(op, 'backing up the current world'):
            before = await self.backup_now()
            if self.server.running:
                op.step = 'stopping the server'
                await self._stop_server()
            op.step = 'restoring the backup'
            await self.restore_files(path)
            op.step = 'starting the server'
            await self._start_server()
        return {'restored': path, 'backup_before_restore': before}

    async def _update(self, op: Operation) -> dict:
        async with self.world.hold(op, 'updating'):
            result = await self.updates.apply()
        details = asdict(result)
        if result.outcome in ('failed', 'rolled_back'):
            raise OperationFailed(f'Update {result.outcome}: {result.error}')
        return details

    # Server lifecycle

    async def _start_server(self):
        if self.server.running and self.server.status == 'started':
            return
        await self.server.start()
        await self._wait_for(lambda: self.server.status == 'started', self.start_timeout,
                             'The server did not start', fail_if=lambda: not self.server.running)

    async def _stop_server(self):
        await self.server.stop()
        await self._wait_for(lambda: not self.server.running and self.server.status == 'stopped', self.stop_timeout,
                             'The server did not stop')

    async def stop_server_urgently(self, timeout: float) -> bool:
        """
        Stop the server now: ask it to stop, and kill it if it has not exited within `timeout` seconds. A server that
        is still starting is killed at once (nobody has played on it yet). Returns whether it was killed. For urgent
        stops and preemption, which do not wait in the queue.
        """
        if not self.server.running:
            return False
        if self.server.status == 'started':
            try:
                await self.server.stop()
            except Exception as e:
                logger.warning(f'Could not ask the server to stop: {e}')
            try:
                await self._wait_for(lambda: not self.server.running and self.server.status == 'stopped', timeout,
                                     'The server did not stop')
                return False
            except OperationFailed as e:
                logger.warning(f'{e}. Killing it')
        elif self.server.status == 'stopping':
            try:
                await self._wait_for(lambda: not self.server.running, timeout, 'The server did not stop')
                return False
            except OperationFailed as e:
                logger.warning(f'{e}. Killing it')
        if not self.server.running:  # Exited just now
            return False
        await self.server.kill()
        return True

    @staticmethod
    async def _wait_for(condition, timeout: float, message: str, fail_if=None):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while not condition():
            if fail_if and fail_if():
                raise OperationFailed(f'{message}: its process exited')
            if loop.time() > deadline:
                raise OperationFailed(f'{message} within {timeout:.0f}s')
            await asyncio.sleep(0.1)
