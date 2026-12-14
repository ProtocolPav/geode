import sanic
from sanic import Blueprint
from sanic.exceptions import NotFound
from sanic_ext import openapi
from sanic_ext.extensions.openapi.definitions import Response

from src.geode import Geode
from src.models.operations import OperationModel, OperationsModel
from src.operations.models import Operation

operations_blueprint = Blueprint('operations', '/operations')


def accepted(op: Operation) -> sanic.HTTPResponse:
    """The answer to a request that queued (or joined) an operation: 202 with the operation."""
    return sanic.json(OperationModel(**op.describe()).model_dump(), status=202, default=str)


@operations_blueprint.get('/')
@openapi.definition(
    response=[Response(OperationsModel.doc_schema(), status=200)],
    summary="Queued, running and recent operations, the lanes, and who is online"
)
async def list_operations(request, geode: Geode):
    return sanic.json(OperationsModel(**geode.operations.describe()).model_dump(), default=str)


@operations_blueprint.get('/<op_id:str>')
@openapi.definition(
    response=[Response(OperationModel.doc_schema(), status=200), Response(status=404, description="Unknown operation")],
    summary="One operation"
)
async def get_operation(request, geode: Geode, op_id: str):
    op = geode.operations.get(op_id)
    if op is None:
        raise NotFound(f'No operation {op_id}')
    return sanic.json(OperationModel(**op.describe()).model_dump(), default=str)
