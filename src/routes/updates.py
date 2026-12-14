import asyncio
from dataclasses import asdict

import sanic
from sanic import Blueprint
from sanic.exceptions import SanicException
from sanic_ext import openapi
from sanic_ext.extensions.openapi.definitions import Response

from src.geode import Geode
from src.models.updates import UpdateStatus

updates_blueprint = Blueprint('updates', '/updates')


@updates_blueprint.get('/')
@openapi.definition(
    response=[Response(UpdateStatus.doc_schema(), status=200)],
    summary="Installed, available and pinned versions, and the last update's result"
)
async def update_status(request, geode: Geode):
    status = await geode.updates.status()
    if status['last_result'] is not None:
        status['last_result'] = asdict(status['last_result'])

    return sanic.json(UpdateStatus(**status).model_dump(), default=str)


@updates_blueprint.post('/apply')
@openapi.definition(
    response=[
        Response(status=202, description="Update started; follow it with GET /updates"),
        Response(status=409, description="An update is already in progress"),
    ],
    summary="Apply the available update: back up, install, start, and roll back if the server does not start"
)
async def apply_update(request, geode: Geode):
    if geode.updates.in_progress:
        raise SanicException('An update is already in progress', status_code=409)

    asyncio.create_task(geode.updates.apply(), name='Server Update')

    return sanic.empty(status=202)
