"""/api/gpu: the page's side of Use GPU (SPEC section 14). Every POST answers what GET /api/gpu answers."""

from __future__ import annotations

import secrets

from aiohttp import web

from cybertron_common import hostgpu
from cybertron_common.hostgpu import HostGpuError

from .api_update import require_switch_host
from .api_util import ApiError, as_bool, as_str, get_ctx, json_response, read_json, refuse_while_frozen
from .gpu import GpuError
from .gpu_tools import check_model
from .gpu_units import MAX_HOURS


async def _confirmed(request: web.Request) -> dict:
    """The body of something that installs or allows: only after the question on the page, and only from the address of
    this computer, as for upgrades."""
    require_switch_host(request)
    data = await read_json(request)
    if data.get("confirm") is not True:
        raise ApiError(400, "Confirm this on the page first.", code="confirm")
    return data


async def _document(request: web.Request) -> web.Response:
    return json_response(await get_ctx(request).gpu.get())


async def get_gpu(request: web.Request) -> web.Response:
    return await _document(request)


async def post_on(request: web.Request) -> web.Response:
    data = await _confirmed(request)
    await get_ctx(request).gpu.turn_on(data.get("offer_digest"))
    return await _document(request)


async def post_off(request: web.Request) -> web.Response:
    """These three read no body, so nothing in one can keep them from working."""
    await get_ctx(request).gpu.turn_off()
    return await _document(request)


async def post_stop(request: web.Request) -> web.Response:
    await get_ctx(request).gpu.turn_off(jobs=True)
    return await _document(request)


async def post_pause(request: web.Request) -> web.Response:
    await get_ctx(request).gpu.pause(True)
    return await _document(request)


async def post_resume(request: web.Request) -> web.Response:
    await read_json(request, allow_empty=True)
    await get_ctx(request).gpu.pause(False)
    return await _document(request)


async def post_test(request: web.Request) -> web.Response:
    require_switch_host(request)
    await read_json(request, allow_empty=True)
    await get_ctx(request).gpu.request("test")
    return await _document(request)


async def post_clear_halt(request: web.Request) -> web.Response:
    await _confirmed(request)
    await get_ctx(request).gpu.request("clear-halt")
    return await _document(request)


async def post_converter(request: web.Request) -> web.Response:
    data = await _confirmed(request)
    await get_ctx(request).gpu.request("converter-add", digest=data.get("offer_digest"))
    return await _document(request)


async def post_models(request: web.Request) -> web.Response:
    data = await _confirmed(request)
    name, add = as_str(data, "name", max_len=40, required=True), as_bool(data, "add")
    await get_ctx(request).gpu.request("model-add" if add else "model-remove", name, detail={"name": name})
    return await _document(request)


async def post_remove_install(request: web.Request) -> web.Response:
    await _confirmed(request)
    await get_ctx(request).gpu.remove_install()
    return await _document(request)


async def post_cancel(request: web.Request) -> web.Response:
    await read_json(request, allow_empty=True)
    ctx, slug, job = get_ctx(request), request.match_info["program"], request.match_info["job"]
    await ctx.gpu.cancel_job(slug, job)
    ctx.audit.log("user", "gpu.job_cancelled", {"job": job, "program": slug})
    return await _document(request)


async def post_ollama(request: web.Request) -> web.Response:
    """The owner adds a finished model to Ollama. The click is the approval."""
    data, ctx = await _confirmed(request), get_ctx(request)
    row = ctx.db.one("SELECT * FROM programs WHERE slug=?", (as_str(data, "program", max_len=64, required=True),))
    if row is None:
        raise ApiError(404, "No such program")
    try:
        arguments = hostgpu.check_arguments("gpu_ollama_add", {key: data.get(key) for key in ("model", "name")})
    except HostGpuError as exc:
        raise ApiError(400, str(exc))
    gpu = ctx.gpu
    gpu.require()
    if "gpu_ollama_add" not in hostgpu.usable_tools(gpu.shake):
        raise GpuError("This computer cannot do that at the moment.", "not_available")
    works = await gpu.workspace(row)
    if not any(result["id"] == arguments["model"] and result.get("kind") in ("model", "gguf") for result in works["results"]):
        raise GpuError("There is no such finished model.", "not_available", 404)
    check_model("gpu_ollama_add", arguments["model"], works)
    refuse_while_frozen(ctx)
    gpu.require()
    digest = gpu.digest(row, "gpu_ollama_add", arguments)
    job = await gpu.submit(row, "gpu_ollama_add", arguments, "page-" + secrets.token_hex(8), digest)
    ctx.audit.log("user", "gpu.job_started", {"job": job["id"], "tool": "gpu_ollama_add", "program": row["slug"], **arguments, "digest": digest})
    return await _document(request)


async def get_workspace(request: web.Request) -> web.Response:
    return json_response(await get_ctx(request).gpu.whole_workspace())


async def get_log(request: web.Request) -> web.Response:
    return json_response({"entries": await get_ctx(request).gpu.log_entries()})


async def get_units(request: web.Request) -> web.Response:
    return json_response({"units": get_ctx(request).gpu.units.listing()})


async def put_unit(request: web.Request) -> web.Response:
    """The GPU hours of a unit in 7 days; null or 0 takes them away, which works from every address."""
    data, ctx, number = await read_json(request), get_ctx(request), request.match_info["id"]
    hours = data.get("hours")
    if "hours" not in data or (hours is not None and (isinstance(hours, bool) or not isinstance(hours, (int, float)) or not 0 <= hours <= MAX_HOURS)):
        raise ApiError(400, "hours must be a number from 0 to %d, or null" % MAX_HOURS, code="invalid")
    hours = round(hours, 2) if hours else None
    if hours:
        require_switch_host(request)
    unit_id = int(number) if number.isascii() and number.isdigit() and len(number) < 19 else 0
    name = ctx.gpu.units.set_hours(unit_id, hours)
    ctx.audit.log("user", "gpu.budget_set", {"unit_id": unit_id, "unit": name, "hours": hours})
    ctx.events.publish("gpu.updated", {})
    return await get_units(request)


def setup_routes(app: web.Application) -> None:
    router = app.router
    router.add_get("/api/gpu", get_gpu)
    router.add_get("/api/gpu/workspace", get_workspace)
    router.add_get("/api/gpu/log", get_log)
    router.add_get("/api/gpu/units", get_units)
    router.add_put("/api/gpu/units/{id}", put_unit)
    for name, handler in (("on", post_on), ("off", post_off), ("pause", post_pause), ("resume", post_resume), ("stop", post_stop),
                          ("test", post_test), ("clear-halt", post_clear_halt), ("converter", post_converter), ("models", post_models),
                          ("remove-install", post_remove_install), ("ollama", post_ollama)):
        router.add_post("/api/gpu/" + name, handler)
    router.add_post("/api/gpu/jobs/{program}/{job}/cancel", post_cancel)
