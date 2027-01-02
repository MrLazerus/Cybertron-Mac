"""Team templates over HTTP (SPEC 4.3, Deviations "Team templates"). The work is done by ``TemplateService``
(team_templates.py)."""

from __future__ import annotations

from aiohttp import web

from .api_util import ApiError, get_ctx, json_response, read_json, require_program
from .brain import valid_name


async def get_templates(request: web.Request) -> web.Response:
    return json_response(await get_ctx(request).templates.overview())


async def post_fit(request: web.Request) -> web.Response:
    data = await read_json(request)
    return json_response(await get_ctx(request).templates.fit(request.match_info["template"], data))


async def get_files(request: web.Request) -> web.Response:
    return json_response(await get_ctx(request).templates.files(request.match_info["template"], request.query.get("variant", "large")))


async def get_file(request: web.Request) -> web.Response:
    return json_response(await get_ctx(request).templates.file(request.query.get("path", "")))


async def put_file(request: web.Request) -> web.Response:
    data = await read_json(request)
    return json_response(await get_ctx(request).templates.edit_file(data))


async def post_file_reset(request: web.Request) -> web.Response:
    data = await read_json(request)
    return json_response(await get_ctx(request).templates.reset_file(data))


async def post_team(request: web.Request) -> web.Response:
    data = await read_json(request)
    return json_response({"team": await get_ctx(request).templates.create(request.match_info["template"], data)}, status=202)


async def get_made_teams(request: web.Request) -> web.Response:
    return json_response({"teams": get_ctx(request).templates.teams()})


async def post_trial(request: web.Request) -> web.Response:
    data = await read_json(request)
    return json_response({"trial": await get_ctx(request).templates.start_trial(request.match_info["template"], data)}, status=202)


async def get_trial(request: web.Request) -> web.Response:
    return json_response({"trial": get_ctx(request).templates.trial()})


async def post_trial_stop(request: web.Request) -> web.Response:
    await read_json(request, allow_empty=True)
    return json_response({"trial": get_ctx(request).templates.stop_trial()})


# -- the instructions of one program -------------------------------------------------------------------
def _name(request: web.Request) -> str:
    name = request.match_info["name"]
    if not valid_name(name):
        raise ApiError(404, "This program has no such file from its template")
    return name


async def get_instructions(request: web.Request) -> web.Response:
    return json_response(await get_ctx(request).templates.instructions(require_program(request)["id"]))


async def get_instruction(request: web.Request) -> web.Response:
    return json_response(await get_ctx(request).templates.instruction(require_program(request)["id"], _name(request)))


async def post_instruction_reset(request: web.Request) -> web.Response:
    row = require_program(request)
    await read_json(request, allow_empty=True)
    get_ctx(request).programs.require_same(row)         # a request can arrive slowly
    return json_response(await get_ctx(request).templates.reset_instruction(row["id"], _name(request)))


def setup_routes(app: web.Application) -> None:
    r, template = app.router, r"/api/templates/{template:[a-z][a-z0-9-]{0,39}}"
    r.add_get("/api/templates", get_templates)
    # These before the ones with the id of a template in them.
    r.add_get("/api/templates/file", get_file)
    r.add_put("/api/templates/file", put_file)
    r.add_post("/api/templates/file/reset", post_file_reset)
    r.add_get("/api/templates/teams", get_made_teams)
    r.add_get("/api/templates/trial", get_trial)
    r.add_post("/api/templates/trial/stop", post_trial_stop)
    r.add_post(template + "/fit", post_fit)
    r.add_get(template + "/files", get_files)
    r.add_post(template + "/teams", post_team)
    r.add_post(template + "/trial", post_trial)
    r.add_get(r"/api/programs/{id:\d+}/instructions", get_instructions)
    r.add_get(r"/api/programs/{id:\d+}/instructions/{name}", get_instruction)
    r.add_post(r"/api/programs/{id:\d+}/instructions/{name}/reset", post_instruction_reset)
