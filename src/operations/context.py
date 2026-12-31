from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable

if TYPE_CHECKING:
    from src.operations.activity import ActivityTracker
    from src.operations.models import Lanes, Operation
    from src.operations.snapshots import SnapshotStore
    from src.operations.steps import Steps
    from src.server import BedrockServer
    from src.updates import UpdateManager


@dataclass(frozen=True)
class Limits:
    """
    Every time limit of the operations, in seconds, in one place. Tests and (later) config pass their own.
    """
    # Save hold, world lane
    hold: float = 30  # BDS acknowledges save hold ("Saving...")
    query: float = 60  # save query lists the files, retried while "A previous save has not been completed"
    copy: float = 120  # copying the world files while saving is paused
    disk_copy: float = 30 * 60  # copying the world files of a stopped server (no save hold at stake)
    resume_margin: float = 30  # slack on top of the steps above before save resume must be confirmed
    resume_min: float = 10  # each save resume gets at least this long to be confirmed
    cancelled_resume: float = 4  # a cancelled operation gets this long to end the hold; less than cancel_grace
    # Upload and render lanes
    upload: float = 60 * 60
    render: float = 3 * 60 * 60
    # Server lifecycle
    start: float = 15 * 60  # Endstone may download BDS first
    stop: float = 2 * 60
    urgent_stop: float = 30  # an urgent stop kills the server after this
    alert: float = 10  # posting a failed operation to Discord
    # Preemption (about 30s of warning in all)
    cancel_grace: float = 5  # cancelled operations clean up (save resume)
    preempt_stop: float = 15  # the server exits before it is killed

    @property
    def resume(self) -> float:
        """From save hold until save resume must be confirmed: the steps in between, plus slack."""
        return self.hold + self.query + self.copy + self.resume_margin


@dataclass
class Ctx:
    """What an operation works with: given to every operation in src.operations.kinds by the runner."""
    server: 'BedrockServer'
    snapshots: 'SnapshotStore'
    activity: 'ActivityTracker'
    updates: 'UpdateManager | None'
    steps: 'Steps'
    lanes: 'Lanes'
    limits: Limits
    submit: 'Callable[..., Operation]'  # queue another operation (OperationRunner.submit)

    @property
    def server_path(self):
        return self.server.runtime.server_dir
