import json
import shutil
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterator

from sanic.log import logger

SNAPSHOT_ROOT = Path('../server/backups/snapshots/')
INFO_FILE = 'snapshot.json'  # Written when a snapshot is complete; a folder without it is a broken copy
PENDING_UPLOAD = 'pending-upload'  # Marks a backup whose upload has not finished, to retry after a restart
UPLOAD_FAILED = 'failed'  # The marker's content when the upload failed (rather than being cut off)
META_FILES = (INFO_FILE, PENDING_UPLOAD)


@dataclass(eq=False)
class Snapshot:
    path: Path
    created_at: datetime
    level_name: str
    refs: int = 0
    complete: bool = False
    uploading: bool = False  # A backup operation is queued or running for it (in memory: not after a restart)

    @property
    def world(self) -> Path:
        return self.path / 'worlds' / self.level_name

    @property
    def pending_upload(self) -> bool:
        return (self.path / PENDING_UPLOAD).exists()

    @property
    def upload_failed(self) -> bool:
        try:
            return (self.path / PENDING_UPLOAD).read_text() == UPLOAD_FAILED
        except OSError:
            return False

    def mark_pending_upload(self, pending: bool):
        marker = self.path / PENDING_UPLOAD
        if pending:
            marker.touch()
        else:
            marker.unlink(missing_ok=True)

    def mark_upload_failed(self):
        (self.path / PENDING_UPLOAD).write_text(UPLOAD_FAILED)

    def files(self) -> list[Path]:
        """The snapshot's content, without Geode's own marker files."""
        return [f for f in self.path.rglob('*') if f.is_file() and f.relative_to(self.path).as_posix() not in META_FILES]


class SnapshotStore:
    """
    Copies of the world (and the server files a backup includes), each in its own folder. The world lane writes them;
    uploads and map renders read them, so neither touches the live world. An operation holds a reference while it
    uses one. A snapshot is deleted once nothing references it and a newer one exists: the latest is always kept,
    for map renders, and so is one whose upload is still pending.
    """

    def __init__(self, root: Path = SNAPSHOT_ROOT):
        self.root = root
        self.snapshots: list[Snapshot] = []
        self._load()

    def _load(self):
        if not self.root.exists():
            return
        for folder in sorted(self.root.iterdir()):
            if not folder.is_dir():
                continue
            try:
                info = json.loads((folder / INFO_FILE).read_text())
                self.snapshots.append(Snapshot(folder, datetime.fromisoformat(info['created_at']), info['level_name'],
                                               complete=True))
            except (OSError, ValueError, KeyError):
                logger.info(f'Removing incomplete snapshot {folder}')
                shutil.rmtree(folder, ignore_errors=True)
        self.snapshots.sort(key=lambda s: s.created_at)

    @contextmanager
    def new(self, level_name: str, pending_upload: bool = False) -> Iterator[Snapshot]:
        """
        A new snapshot to fill inside the block. When the block ends normally the snapshot is complete, and the
        caller holds one reference to it (release it with using()); when it raises, the folder is deleted.

        The pending-upload marker is written before the snapshot is marked complete, so a crash can never leave a
        complete backup that nothing remembers to upload.
        """
        snapshot = self.create(level_name)
        try:
            yield snapshot
            snapshot.mark_pending_upload(pending_upload)
            self.complete(snapshot)
        except BaseException:
            self.discard(snapshot)
            raise

    @contextmanager
    def using(self, snapshot: Snapshot) -> Iterator[Snapshot]:
        """Release a reference the caller holds (from new() or acquire()) when the block ends."""
        try:
            yield snapshot
        finally:
            self.release(snapshot)

    def create(self, level_name: str) -> Snapshot:
        """A new, empty snapshot folder, referenced once by its creator."""
        created_at = datetime.now()
        path = self.root / created_at.strftime('%Y-%m-%d_%H-%M-%S-%f')
        path.mkdir(parents=True)
        return Snapshot(path, created_at, level_name, refs=1)

    def complete(self, snapshot: Snapshot):
        (snapshot.path / INFO_FILE).write_text(json.dumps({
            'created_at': snapshot.created_at.isoformat(),
            'level_name': snapshot.level_name,
        }))
        snapshot.complete = True
        self.snapshots.append(snapshot)
        self.snapshots.sort(key=lambda s: s.created_at)
        self.cleanup()

    def discard(self, snapshot: Snapshot):
        """Throw away a snapshot that could not be completed."""
        shutil.rmtree(snapshot.path, ignore_errors=True)

    def latest(self) -> Snapshot | None:
        return self.snapshots[-1] if self.snapshots else None

    def acquire(self, snapshot: Snapshot) -> Snapshot:
        snapshot.refs += 1
        return snapshot

    def release(self, snapshot: Snapshot):
        snapshot.refs = max(0, snapshot.refs - 1)
        if snapshot.complete:
            self.cleanup()
        elif snapshot.refs == 0:
            self.discard(snapshot)

    def pending_uploads(self) -> list[Snapshot]:
        """Backups not uploaded yet: cut off (preemption, crash) or failed (at most one is kept)."""
        return [s for s in self.snapshots if s.pending_upload]

    def cleanup(self):
        latest = self.latest()
        for snapshot in list(self.snapshots):
            if snapshot is latest or snapshot.refs > 0 or snapshot.pending_upload:
                continue
            shutil.rmtree(snapshot.path, ignore_errors=True)
            self.snapshots.remove(snapshot)
