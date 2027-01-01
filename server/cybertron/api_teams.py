"""Program teams: the organisation, who may send what to whom, the switch, and the log of the messages (SPEC
4.3, Deviations "Program teams"). The work is done by ``TeamService`` (teams.py) and ``TeamMessages``
(team_messages.py). None of these handlers awaits anything after the body is read, so a request sees one
state from beginning to end."""

from __future__ import annotations

from aiohttp import web

from .api_util import ApiError, get_ctx, json_response, path_int, query_int, query_text, read_json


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


async def _pause_unit(request: web.Request, paused: bool) -> web.Response:
    await read_json(request, allow_empty=True)
    return json_response(get_ctx(request).teams.pause_unit(path_int(request, "id"), paused))


async def post_unit_pause(request: web.Request) -> web.Response:
    return await _pause_unit(request, True)


async def post_unit_resume(request: web.Request) -> web.Response:
    return await _pause_unit(request, False)


async def get_messages(request: web.Request) -> web.Response:
    return json_response(get_ctx(request).team_messages.log(
        before=query_int(request, "before", None, 1, 2**62), limit=query_int(request, "limit", 50, 1, 200),
        unit=query_int(request, "unit", None, 1, 2**62), chain=query_int(request, "chain", None, 1, 2**62),
        program=query_text(request, "program"), kind=query_text(request, "kind"), state=query_text(request, "state")))


async def get_chain(request: web.Request) -> web.Response:
    return json_response(get_ctx(request).team_messages.chain(path_int(request, "id")))


async def post_chain_stop(request: web.Request) -> web.Response:
    await read_json(request, allow_empty=True)
    return json_response(get_ctx(request).team_messages.stop_chain(path_int(request, "id")))


async def post_release(request: web.Request) -> web.Response:
    data = await read_json(request, allow_empty=True)
    program_id = data.get("program_id")
    if program_id is not None and (isinstance(program_id, bool) or not isinstance(program_id, int) or not 0 < program_id < 2**63):
        raise ApiError(400, "program_id must be an id")
    return json_response(get_ctx(request).team_messages.release(program_id))


async def post_escalation_answer(request: web.Request) -> web.Response:
    """The user answers an item that a program has put on their list. The answer is the user's, so it comes
    only through this route, which like all of /api needs the session and the CSRF token."""
    data = await read_json(request)
    return json_response(get_ctx(request).team_messages.answer_escalation(path_int(request, "id"), data))


async def post_escalation_close(request: web.Request) -> web.Response:
    await read_json(request, allow_empty=True)
    return json_response(get_ctx(request).team_messages.close_escalation(path_int(request, "id")))


def setup_routes(app: web.Application) -> None:
    r = app.router
    r.add_get("/api/teams", get_teams)
    r.add_get("/api/teams/links", get_links)
    r.add_post("/api/teams/changes", post_changes)
    r.add_put("/api/teams/settings", put_settings)
    r.add_post("/api/teams/reach", post_reach)
    r.add_post(r"/api/teams/units/{id:\d+}/pause", post_unit_pause)
    r.add_post(r"/api/teams/units/{id:\d+}/resume", post_unit_resume)
    r.add_get("/api/teams/messages", get_messages)
    r.add_get(r"/api/teams/chains/{id:\d+}", get_chain)
    r.add_post(r"/api/teams/chains/{id:\d+}/stop", post_chain_stop)
    r.add_post("/api/teams/release", post_release)
    r.add_post(r"/api/teams/escalations/{id:\d+}/answer", post_escalation_answer)
    r.add_post(r"/api/teams/escalations/{id:\d+}/close", post_escalation_close)
