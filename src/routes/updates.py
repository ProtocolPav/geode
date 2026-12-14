from dataclasses import asdict

import sanic
from sanic import Blueprint
from sanic_ext import openapi
from sanic_ext.extensions.openapi.definitions import Response

from src.geode import Geode
from src.models.operations import OperationModel
from src.models.updates import UpdateStatus
from src.routes.operations import accepted

updates_blueprint = Blueprint('updates', '/updates')


@updates_blueprint.get('/')
@openapi.definition(
    response=[Response(UpdateStatus.doc_schema(), status=200)],
    summary="Installed, available and pinned versions, and the last update's result"
)
async def update_status(request, geode: Geode):
    status = await geode.updates.status()
    status['in_progress'] = status['in_progress'] or geode.operations.find('update') is not None  # Queued too
    if status['last_result'] is not None:
        status['last_result'] = asdict(status['last_result'])

    return sanic.json(UpdateStatus(**status).model_dump(), default=str)


@updates_blueprint.post('/apply')
@openapi.definition(
    response=[
        Response(OperationModel.doc_schema(), status=202,
                 description="Update queued, or the update already queued or running; follow it with GET /operations/{id}"),
    ],
    summary="Apply the available update: back up, install, start, and roll back if the server does not start"
)
async def apply_update(request, geode: Geode):
    return accepted(geode.operations.submit('update', 'API'))
