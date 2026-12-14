import asyncio.tasks
from pathlib import Path

import sanic
from sanic import Request, Blueprint
from sanic.exceptions import SanicException

from sanic_ext import validate, openapi
from sanic_ext.extensions.openapi.definitions import RequestBody, Response

from src.geode import Geode
from src.models.controls import Command
from src.models.operations import OperationModel
from src.operations.models import OperationRefused
from src.routes.operations import accepted

controls_blueprint = Blueprint('controls', '/controls')

def submit(geode: Geode, kind: str, **params) -> sanic.HTTPResponse:
    try:
        return accepted(geode.operations.submit(kind, 'API', **params))
    except OperationRefused as e:
        raise SanicException(str(e), status_code=409)


@controls_blueprint.post('/stop')
@openapi.definition(response=[
    Response(OperationModel.doc_schema(), status=202, description="Stop queued; follow it with GET /operations/{id}"),
    Response(status=409, description="The server is not running, or an urgent stop was refused: an update or restore "
                                     "is changing the server files"),
])
@openapi.parameter('urgent', bool, 'query', description=(
    'Stop now: go before everything queued, cancel the backup or map render copying the world (save resume is '
    'sent), and kill the server if it has not exited within 30 seconds. Refused during an update or restore.'))
async def stop(request, geode: Geode):
    if request.args.get('urgent', '').lower() in ('1', 'true', 'yes'):
        return submit(geode, 'stop', urgent=True)
    return submit(geode, 'stop')

@controls_blueprint.post('/start')
@openapi.definition(response=[
    Response(OperationModel.doc_schema(), status=202, description="Start queued; follow it with GET /operations/{id}"),
    Response(status=409, description="The server is already running"),
])
async def start(request, geode: Geode):
    return submit(geode, 'start')

@controls_blueprint.post('/kill')
@openapi.definition(response=[
    Response(status=201, description="Server killed"),
    Response(status=500, description="Unable to kill server")
])
async def kill(request, geode: Geode):
    await geode.server.kill()

    return sanic.empty(status=201)

@controls_blueprint.post('/restart')
@openapi.definition(response=[
    Response(OperationModel.doc_schema(), status=202, description="Restart queued; follow it with GET /operations/{id}"),
])
async def restart(request, geode: Geode):
    return accepted(geode.operations.submit('restart', 'API'))

@controls_blueprint.post('/command')
@openapi.definition(
    body=RequestBody(Command, required=True),
    response=Response(status=201, description="Command Sent"),
    summary="Send a command"
)
@validate(json=Command)
async def send_command(request, geode: Geode, body: Command):
    await geode.server.send_command(body.command)

    return sanic.empty(status=201)

@controls_blueprint.get('/logs')
async def log_tail(request: Request, geode: Geode):
    response = await request.respond(content_type="text/event-stream")
    log_file = Path('./geode.log')
    last_size = 0

    try:
        if log_file.exists():
            with log_file.open() as file:
                content = file.read()
                if content:
                    # Send each line separately
                    for line in content.splitlines():
                        await response.send(f"data: {line}\n\n")
                last_size = file.tell()

        while not request.transport.is_closing() and not request.app.ctx.preemption:
            if log_file.exists():
                current_size = log_file.stat().st_size

                if current_size < last_size:
                    last_size = 0

                if current_size > last_size:
                    with log_file.open() as file:
                        file.seek(last_size)
                        new_content = file.read()
                        if new_content:
                            # Send each line separately
                            for line in new_content.splitlines():
                                await response.send(f"data: {line}\n\n")
                        last_size = current_size

            await asyncio.sleep(0)

    except Exception:
        pass
