from datetime import datetime
from typing import Any

from sanic_ext.extensions.openapi import openapi

from src.utils.base import BaseModel


@openapi.component()
class OperationModel(BaseModel):
    id: str
    kind: str  # backup, map_render, restore, update, start, stop, restart
    state: str  # queued, running, succeeded, failed, cancelled
    step: str | None  # What it is doing or waiting for
    triggers: list[str]  # What asked for it; requests that joined a queued operation add theirs
    error: str | None
    result: dict[str, Any]
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


@openapi.component()
class LaneModel(BaseModel):
    holder: str | None  # Operation id
    waiting: list[str]  # Operation ids, in the order they will get the lane


@openapi.component()
class ActivityModel(BaseModel):
    online: int | None  # None while the server is not started or Nexuscore is unreachable
    empty_since: datetime | None
    last_active: datetime  # The last time anyone may have changed the world
    nexuscore_reachable: bool


@openapi.component()
class OperationsModel(BaseModel):
    active: list[OperationModel]  # Queued and running
    recent: list[OperationModel]  # Finished, newest first
    lanes: dict[str, LaneModel]  # world, upload, render
    activity: ActivityModel
