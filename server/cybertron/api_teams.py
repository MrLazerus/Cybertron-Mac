"""Program teams: the organisation, who may send what to whom, and the switch (SPEC 4.3, Deviations
"Program teams"). The work is done by ``TeamService`` (teams.py). None of these handlers awaits
anything after the body is read, so a request sees one state from beginning to end."""

from __future__ import annotations

from aiohttp import web

from .api_util import ApiError, get_ctx, json_response, read_json


async def get_teams(request: web.Request) -> web.Response:
    return json_response(get_ctx(request).teams.organisation())


def _program_id(request: web.Request, name: str) -> int:
    raw = request.query.get(name, "")
    if not (raw.isascii() and raw.isdigit() and len(raw) < 19):
        raise ApiError(400, "from and to must both be program ids")
    return int(raw)


async def get_links(request: web.Request) -> web.Response:
    teams = get_ctx(request).teams
    if "from" not in request.query and "to" not in request.query:
        return json_response(teams.links())
    return json_response(teams.check(_program_id(request, "from"), _program_id(request, "to")))


async def post_changes(request: web.Request) -> web.Response:
    data = await read_json(request)
    return json_response(get_ctx(request).teams.change(data))


async def put_settings(request: web.Request) -> web.Response:
    data = await read_json(request)
    return json_response(get_ctx(request).teams.settings(data))


async def post_reach(request: web.Request) -> web.Response:
    data = await read_json(request)
    return json_response(get_ctx(request).teams.confirm(data))


def setup_routes(app: web.Application) -> None:
    r = app.router
    r.add_get("/api/teams", get_teams)
    r.add_get("/api/teams/links", get_links)
    r.add_post("/api/teams/changes", post_changes)
    r.add_put("/api/teams/settings", put_settings)
    r.add_post("/api/teams/reach", post_reach)
