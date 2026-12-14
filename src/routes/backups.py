import sanic
from sanic import Blueprint

from sanic_ext import validate, openapi
from sanic_ext.extensions.openapi.definitions import RequestBody, Response

from src.cloud_services.base import get_cloud_service
from src.geode import Geode
from src.handlers.config import ConfigHandler
from src.models.backups import BackupsList, RestoreBackup
from src.models.operations import OperationModel
from src.routes.operations import accepted

backups_blueprint = Blueprint('backups', '/backups')

@backups_blueprint.get('/')
@openapi.definition(response=[
    Response(BackupsList.doc_schema(), status=200)
])
async def list_backups(request, geode: Geode):
    backups = get_cloud_service().list_backups(ConfigHandler()['backup']['bucket_name'])

    return sanic.json(backups.model_dump(), default=str)

@backups_blueprint.post('/')
@openapi.definition(
    response=Response(OperationModel.doc_schema(), status=202,
                      description="Backup queued (or joined a queued one); follow it with GET /operations/{id}"),
    summary="Back up the world"
)
async def initiate_backup(request, geode: Geode):
    return accepted(geode.operations.submit('backup', 'API'))

@backups_blueprint.post('/restore')
@openapi.definition(
    body=RequestBody(RestoreBackup, required=True),
    response=Response(OperationModel.doc_schema(), status=202,
                      description="Restore queued; follow it with GET /operations/{id}"),
    summary="Restore a backup: back up the current world, stop, restore, start"
)
@validate(json=RestoreBackup)
async def restore_backup(request, geode: Geode, body: RestoreBackup):
    return accepted(geode.operations.submit('restore', 'API', path=body.full_path))
