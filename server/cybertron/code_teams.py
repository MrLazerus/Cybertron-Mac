"""What the Code tab sets up for ready-made teams (team_templates.py, ``CREATED_HOOKS``).

In a Software Engineering team the roles that write, test, run or build code get "Heavy coding", without which the
coding agent of the Code tab does not run. Nothing else is set: approvals, rules and the sandbox stay as they are.

A program is set up once, and only while nobody has decided about it: its row in ``code_settings`` is the sign. This makes
one, and so does the switch in the program's settings. So what the user chooses is never changed afterwards, also not at
the next start, when teams from before there was this module get their turn."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from . import code_store, team_templates
from .api_util import maintenance

log = logging.getLogger("cybertron.code")

LOOK_SECONDS = 1.0

# Template -> its roles whose instructions tell them to write, run, test or build code. This is not in the index of the
# library, because that is signed. The manager, business analyst, UX designer and architect only read and write documents.
CODING_ROLES = {"software-engineering": ("coder", "qa-tester", "code-reviewer", "security-reviewer", "release-engineer")}


def is_coding_role(template: Any) -> bool:
    """``template``: a row of ``team_template_programs``, or None."""
    return template is not None and template["role"] in CODING_ROLES.get(template["template"], ())


def coding_programs(db: Any, programs: list[dict]) -> list[dict]:
    """For the page of a team: its programs with such a role, and whether Heavy coding is on for them now."""
    return [{"program_id": p["program_id"], "on": code_store.heavy(db, p["program_id"])} for p in programs if is_coding_role(p)]


def _set_up(ctx: Any, team: dict) -> None:
    """Nothing is awaited here, so no choice of the user can come in between."""
    done = []
    for row in ctx.templates.members(team["id"]):
        if not is_coding_role(row) or code_store.decided(ctx.db, row["program_id"]):
            continue
        program = ctx.db.one("SELECT * FROM programs WHERE id=?", (row["program_id"],))
        code_store.set_setting(ctx.db, program, heavy=1)
        ctx.audit.log("system", "code.heavy", {"slug": program["slug"], "on": True, "team": team["id"], "role": row["role"]})
        ctx.events.publish("code.settings", {"program_id": program["id"], "heavy_coding": True})
        done.append(program["id"])
    if done:
        ctx.templates.tell(team["id"])          # an open page shows it


async def _settled(ctx: Any) -> None:
    """What is written while an upgrade or storage.py works on the database can be lost."""
    while ctx.updates.frozen() or maintenance(ctx):
        await asyncio.sleep(LOOK_SECONDS)


async def set_up(ctx: Any, team: dict) -> None:
    """The hook: this team is ready."""
    if team["template"] in CODING_ROLES:
        await _settled(ctx)
        _set_up(ctx, team)


async def catch_up(ctx: Any) -> None:
    """At the start: teams that are older than this module, or whose hook was cut off when the server ended."""
    await _settled(ctx)
    for template in CODING_ROLES:
        for team in ctx.templates.find_teams(template):
            try:
                _set_up(ctx, team)
            except Exception:
                log.exception("the Code tab could not be set up for the team %s", team["id"])


if set_up not in team_templates.CREATED_HOOKS:
    team_templates.CREATED_HOOKS.append(set_up)
