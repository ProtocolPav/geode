from datetime import datetime
from typing import Literal

from sanic_ext.extensions.openapi import openapi

from src.utils.base import BaseModel


@openapi.component()
class UpdateResultModel(BaseModel):
    started_at: datetime
    finished_at: datetime | None
    outcome: Literal['running', 'up_to_date', 'updated', 'rolled_back', 'failed', 'cancelled']
    previous: dict[str, str | None]
    target: dict[str, str]
    backup: str | None
    error: str | None
    warnings: list[str] = []


@openapi.component()
class UpdateStatus(BaseModel):
    runtime: str
    installed: dict[str, str | None]
    available: dict[str, str] | None
    pinned: dict[str, str]
    in_progress: bool
    last_result: UpdateResultModel | None
