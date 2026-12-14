import sanic
from sanic import Blueprint
from sanic_ext import openapi
from sanic_ext.extensions.openapi.definitions import Response

from src.geode import Geode
from src.models.extensions import ExtensionList

extensions_blueprint = Blueprint('extensions', '/extensions')


@extensions_blueprint.get('/')
@openapi.definition(
    response=[Response(ExtensionList.doc_schema(), status=200)],
    summary="Extensions: the managed ones from server.extensions, and the plugins and addons installed by hand",
    description="Managed extensions are installed, pinned and removed by Geode on each start, and updated through "
                "/updates. `load_problems` comes from the server's startup log, once it is complete (shortly after "
                "the server started). Unmanaged ones are listed and never changed."
)
async def list_extensions(request, geode: Geode):
    extensions = await geode.server.extensions.describe()

    problems = None
    if geode.server.running and geode.server.startup_log_complete():
        problems = await geode.server.extensions.load_problems(geode.server.startup_log)
    for extension in extensions['managed']:
        active = extension['state'] == 'installed' or extension['state'] == 'missing'
        extension['load_problems'] = problems.get(extension['name'], []) if problems is not None and active else None

    return sanic.json(ExtensionList(**extensions).model_dump())
