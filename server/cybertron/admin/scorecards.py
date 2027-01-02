"""Model scorecards (SPEC section 13.5): short tests of the user's own models, and what follows from them for each role.

Every answer is judged by a fixed check. The numbers stay small (33 questions in a round), so each comes with the range it
can be in, and two models are only called different when that range says so. Tests run one at a time, only while no
program works, and give way at once when one begins.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import math
import re
import statistics
from typing import Any
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web

from .. import portguard, serialize
from ..api_util import ApiError, as_bool, as_int, as_str, json_response, path_int, read_json
from ..llm import FINISH_CONTEXT, LLMError, ProviderConfig, explain_error
from . import Feature, ask, prices
from . import score_tasks as tasks

log = logging.getLogger("cybertron.admin.scorecards")

VERSION = 1                     # of the questions; tests with another number are not compared
MAX_ROUNDS, MAX_OWN, MAX_QUEUE, KEEP_TESTS = 4, 50, 20, 30
ANSWER_S, ANSWER_TOKENS = 300.0, 4000
GUESS_IN, GUESS_OUT = 350, 400  # tokens of a question, as long as nothing was measured
ROLES: dict[str, tuple[str, dict[str, float], str]] = {
    "manager": ("Manager", {"instructions": .45, "tools": .35, "writing": .2}, r"manag|lead|coordinat|director|chief|head\b|boss|plan"),
    "coder": ("Developer", {"coding": .5, "tools": .25, "instructions": .25}, r"develop|cod(er|ing)|program|engineer|devops|software|script"),
    "reviewer": ("Reviewer", {"instructions": .5, "coding": .25, "writing": .25}, r"review|test|qa\b|quality|audit|check"),
    "researcher": ("Researcher", {"tools": .4, "instructions": .35, "writing": .25}, r"research|analy|scout|data|scien|search"),
    "writer": ("Writer", {"writing": .6, "instructions": .4}, r"writ|edit|content|copy|author|market|translat|journal"),
    "assistant": ("Assistant", {"coding": .25, "writing": .25, "instructions": .25, "tools": .25}, ""),
}


def role_of(text: str) -> str:
    """The kind of role behind what the user has typed in."""
    return next((key for key, (_, _, words) in ROLES.items() if words and re.search(r"\b(%s)" % words, text or "", re.I)), "assistant")


# -- numbers --------------------------------------------------------------------------------------------
SURE, VERY_SURE = 1.96, 2.5     # 95 % for one comparison; 98.8 % each when four are made at once, so 95 % for all


def wilson(good: int, count: int, z: float = SURE) -> tuple[float, float, float]:
    """(share, lowest, highest) with 95 % certainty."""
    if count <= 0:
        return 0.0, 0.0, 1.0
    p = good / count
    middle = (p + z * z / (2 * count)) / (1 + z * z / count)
    half = z * math.sqrt(p * (1 - p) / count + z * z / (4 * count * count)) / (1 + z * z / count)
    return p, max(0.0, middle - half), min(1.0, middle + half)


def weigh(tally: dict[str, tuple[int, int]], weights: dict[str, float], z: float = SURE) -> tuple[float, float, float] | None:
    """The same for several kinds of work together. None when one of them was not tested."""
    parts = [(w, *wilson(*tally.get(kind, (0, 0)), z)) for kind, w in weights.items()]
    if any(tally.get(kind, (0, 0))[1] == 0 for kind in weights):
        return None
    value = sum(w * p for w, p, _, _ in parts)
    return (value, max(0.0, value - math.sqrt(sum((w * (p - low)) ** 2 for w, p, low, _ in parts))),
            min(1.0, value + math.sqrt(sum((w * (high - p)) ** 2 for w, p, _, high in parts))))


def compare(a: tuple[float, float, float], b: tuple[float, float, float]) -> int:
    """1: a is better, -1: b is, 0: too close to call (Newcombe's interval for the difference holds zero)."""
    gap = a[0] - b[0]
    if gap - math.hypot(a[0] - a[1], b[2] - b[0]) > 0:
        return 1
    return -1 if gap + math.hypot(a[2] - a[0], b[0] - b[1]) < 0 else 0


class Scorecards(Feature):
    name = "scorecards"
    SCHEMA = """
CREATE TABLE IF NOT EXISTS admin_scores(id INTEGER PRIMARY KEY AUTOINCREMENT, provider_id INTEGER, base_url TEXT, provider TEXT, model TEXT, status TEXT, version INTEGER,
    rounds INTEGER, total INTEGER, own TEXT, results TEXT, facts TEXT, tokens_in INTEGER, tokens_out INTEGER, error TEXT, created_at TEXT, ended_at TEXT);
CREATE INDEX IF NOT EXISTS idx_admin_scores ON admin_scores(provider_id, model, id);
CREATE TABLE IF NOT EXISTS admin_score_tasks(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, kind TEXT, task TEXT, how TEXT, answer TEXT, created_at TEXT)"""

    def __init__(self, admin: Any):
        super().__init__(admin)
        self._wake = asyncio.Event()
        self._stop: set[int] = set()
        self._running: int | None = None
        self._why = ""
        self.poll = 0.5

    # -- life ------------------------------------------------------------------------------------
    async def start(self) -> None:
        self.db.x("UPDATE admin_scores SET status='queued' WHERE status='running'")     # goes on where it was
        self.admin.spawn(self._loop(), "scorecards")

    def program_deleted(self, program_id: int, slug: str) -> None:
        seen = self._seen()
        if seen.pop(str(program_id), None) is not None:
            self.db.set_setting("admin_scorecards_seen", json.dumps(seen))

    async def _loop(self) -> None:
        while True:
            try:
                if self.admin.may_write():
                    self._watch_models()
                    row = self.db.one("SELECT * FROM admin_scores WHERE status='queued' ORDER BY id LIMIT 1")
                    if row is None and self._auto():
                        row = self._add_untested()
                    if row is not None:
                        await self._test(row)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("a model test failed")
                if self._running is not None:
                    self._finish(self._running, "failed", "Something went wrong. The log of the server says more.")
            finally:
                self._running = None
            try:
                await asyncio.wait_for(self._wake.wait(), 15)
            except asyncio.TimeoutError:
                pass
            self._wake.clear()

    def _busy(self) -> str:
        """Why a test has to wait, or ""."""
        why = self.admin.may_start()
        if why:
            return why
        if any(self.ctx.runtime.is_working(p["id"]) for p in self.db.q("SELECT id FROM programs")):
            return "Waits until no program is working."
        return ""

    def _provider(self, row: dict) -> dict | None:
        """The provider of a test, when it is still the same one: numbers are given out again."""
        provider = self.db.one("SELECT * FROM providers WHERE id=?", (row["provider_id"],))
        return provider if provider is not None and provider["base_url"] == row["base_url"] else None

    # -- one test ----------------------------------------------------------------------------------
    async def _test(self, row: dict) -> None:
        number = self._running = row["id"]
        provider = self._provider(row)
        if provider is None:
            self._finish(number, "failed", "Its provider was deleted or changed.")
            return
        asked = [q for n in range(row["rounds"]) for q in tasks.questions(n, serialize.loads(row["own"], []))]
        results = serialize.loads(row["results"], [])
        self.db.x("UPDATE admin_scores SET status='running' WHERE id=?", (number,))
        self._note(row, "started", "Test of %s started" % row["model"])
        broken = 0
        while len(results) < len(asked):
            self._wait_for(self._busy() or ask.locked(self._provider(row)))
            if number in self._stop:
                self._stop.discard(number)
                self._finish(number, "stopped", "Stopped by you.")
                return
            if self._why:
                await asyncio.sleep(self.poll)
                continue
            provider = self._provider(row)      # read again: it can change or go during a test
            if provider is None:
                self._finish(number, "failed", "Its provider was deleted or changed.")
                return
            question = asked[len(results)]
            try:
                done = await self._ask(number, provider, row["model"], question)
            except LLMError as exc:
                text = self.admin.redactor.text(explain_error(exc, ProviderConfig.from_row(provider), row["model"]))[:400]
                if question.tools and exc.status in (400, 404, 422) and not broken:     # many small models refuse tools
                    done = {"ok": False, "said": text}
                else:
                    broken += 1
                    if broken >= 3 or exc.status in (401, 403, 404):
                        self._finish(number, "failed", text)
                        return
                    done = {"ok": None, "said": text}
            else:
                if done is None:
                    continue                    # a program has begun to work: this question is asked again later
                broken = 0
            results.append({"kind": question.kind, "title": question.title, "own": question.own, **done})
            await self.admin.after_maintenance()
            if not self.admin.may_write():
                return                          # an upgrade: what is stored goes on afterwards
            self.db.x("UPDATE admin_scores SET results=?, tokens_in=tokens_in+?, tokens_out=tokens_out+? WHERE id=?",
                      (json.dumps(results), done.get("in", 0), done.get("out", 0), number))
            self._tell()
        facts = await self._machine_facts(provider, row["model"])
        await self.admin.after_maintenance()
        self.db.x("UPDATE admin_scores SET facts=? WHERE id=?", (json.dumps(facts), number))
        self._finish(number, "done")

    async def _ask(self, number: int, provider: dict, model: str, question: Any) -> dict | None:
        """One answer, judged. None when it was given up because a program needs the model."""
        limit = min(ProviderConfig.from_row(provider).max_output_tokens or ANSWER_TOKENS, ANSWER_TOKENS)
        task = asyncio.ensure_future(ask.ask(provider, model, question.messages, tools=question.tools or None, max_tokens=limit, timeout=ANSWER_S))
        try:
            while not (await asyncio.wait({task}, timeout=self.poll))[0]:
                if number in self._stop or self._busy():
                    return None
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        try:
            result, ms = task.result()
        except asyncio.TimeoutError:
            return {"ok": False, "said": "No answer within %d minutes." % (ANSWER_S // 60)}
        cut = result.finish_reason in ("length", FINISH_CONTEXT)
        try:
            good: bool | None = None if cut else bool(await asyncio.to_thread(question.check, result))
        except tasks.Unjudged:
            good = None
        said = result.content or ", ".join("%s(%s)" % (c["name"], c["arguments"]) for c in result.tool_calls)
        if cut:
            said = "[Cut off at the longest answer that is allowed here] " + said
        out = {"ok": good, "said": self.admin.redactor.text(said[:600]), "ms": ms, "in": int(result.usage.get("prompt_tokens") or 0), "out": int(result.usage.get("completion_tokens") or 0)}
        if question.wants_call and not cut:
            out["call"] = tasks.well_formed(result, question.tools)
        return out

    def _wait_for(self, why: str) -> None:
        if why != self._why:
            self._why = why
            self._tell()

    def _finish(self, number: int, status: str, error: str = "") -> None:
        row = self.db.one("SELECT * FROM admin_scores WHERE id=?", (number,))
        self._why = ""
        if row is None:
            return
        self.db.x("UPDATE admin_scores SET status=?, error=?, ended_at=? WHERE id=?", (status, error, serialize.now_iso(), number))
        self.db.x("DELETE FROM admin_scores WHERE provider_id=? AND model=? AND status NOT IN ('queued','running') AND id NOT IN "
                  "(SELECT id FROM admin_scores WHERE provider_id=? AND model=? ORDER BY id DESC LIMIT ?)", (row["provider_id"], row["model"]) * 2 + (KEEP_TESTS,))
        self._note(row, status, "Test of %s: %s" % (row["model"], {"done": "finished", "stopped": "stopped"}.get(status, "failed. " + error)), status="failed" if status == "failed" else "")
        if status == "done":
            for warning in self.warnings():
                if warning["model"] == row["model"]:
                    self._note(row, "worse", warning["text"], status="failed")
        self._tell()

    def _note(self, row: dict, what: str, text: str, **more: Any) -> None:
        self.admin.note("scorecard", model=row["model"], what=what, text=text, **more)

    def _tell(self) -> None:
        self.ctx.events.publish("admin.scorecards", {})

    # -- memory and context --------------------------------------------------------------------------
    async def _machine_facts(self, provider: dict, model: str) -> dict:
        """What a model server on this machine or in this network (Ollama) says about a model it has loaded."""
        config = ProviderConfig.from_row(provider)
        facts: dict = {"context_set": config.context_tokens}
        if config.protocol != "openai" or not _is_near(config.base_url) or portguard.squatter_error(config.base_url):
            return facts
        root = re.sub(r"/v1$", "", config.base_url)
        try:
            shown = await self._fetch("POST", root + "/api/show", {"model": model})
            info = shown.get("model_info") if isinstance(shown.get("model_info"), dict) else {}
            facts["context_max"] = next((v for k, v in info.items() if k.endswith(".context_length") and type(v) is int), None)
            details = shown.get("details") if isinstance(shown.get("details"), dict) else {}
            facts["size_text"] = " ".join(str(details.get(k) or "")[:20] for k in ("parameter_size", "quantization_level")).strip()
            for one in (await self._fetch("GET", root + "/api/ps")).get("models") or []:
                if isinstance(one, dict) and model in (one.get("name"), one.get("model"), str(one.get("name")).removesuffix(":latest")):
                    facts.update({key: one[name] for key, name in (("memory", "size"), ("memory_gpu", "size_vram"), ("context_now", "context_length")) if type(one.get(name)) is int})
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError, AttributeError):
            pass                                # another kind of server: then these are not known
        return facts

    async def _fetch(self, method: str, url: str, body: dict | None = None) -> dict:
        async with self.ctx.runtime._http().request(method, url, json=body, allow_redirects=False, timeout=aiohttp.ClientTimeout(total=10)) as answer:
            raw = await answer.content.read(8 * 1024 * 1024)
            while raw and not answer.content.at_eof() and len(raw) < 8 * 1024 * 1024:
                raw += await answer.content.read(1024 * 1024)
            data = json.loads(raw) if answer.status == 200 else {}
            return data if isinstance(data, dict) else {}

    # -- what the results say --------------------------------------------------------------------------
    def _last(self, provider_id: Any, model: str, count: int = 1) -> list[dict]:
        rows = self.db.q("SELECT * FROM admin_scores WHERE provider_id=? AND model=? AND status='done' ORDER BY id DESC LIMIT ?", (provider_id, model, count))
        return [row for row in rows if self._provider(row) is not None]

    @staticmethod
    def tally(row: dict, own: bool = True) -> dict[str, tuple[int, int]]:
        """kind -> (right, judged)"""
        judged = [r for r in serialize.loads(row["results"], []) if r["ok"] is not None and (own or not r.get("own"))]
        return {kind: (sum(r["ok"] for r in judged if r["kind"] == kind), sum(r["kind"] == kind for r in judged)) for kind in tasks.KINDS}

    def versus(self, a: dict, b: dict, weights: dict[str, float], z: float = SURE) -> int:
        """1: a is better, -1: b is, 0: too close to call. Tasks of the user count only when both got the same ones."""
        own = a["own"] == b["own"]
        one, two = weigh(self.tally(a, own), weights, z), weigh(self.tally(b, own), weights, z)
        return 0 if one is None or two is None or a["version"] != b["version"] else compare(one, two)

    def _tested(self) -> list[dict]:
        pairs = self.db.q("SELECT DISTINCT provider_id, model FROM admin_scores WHERE status='done'")
        return [row for pair in pairs for row in self._last(pair["provider_id"], pair["model"])]

    def fit(self, provider_id: Any, model: str, role: str) -> dict:
        """How well a model fits a role (a key of ROLES, or any text). For the team fit check."""
        role = role if role in ROLES else role_of(role)
        title, weights, _ = ROLES[role]
        mine = self._last(provider_id, model)
        score = weigh(self.tally(mine[0]), weights) if mine else None
        if score is None:
            return {"label": "unknown", "role": role, "text": "%s has not been tested yet." % model if not mine else
                    "No answer of %s to one kind of work could be judged, so nothing can be said about it as %s." % (model, title)}
        better = [row for row in self._tested() if row["id"] != mine[0]["id"] and self.versus(row, mine[0], weights) > 0]
        percent = {"role": role, "percent": round(score[0] * 100), "low": round(score[1] * 100), "high": round(score[2] * 100)}
        if score[0] < .5:
            return {"label": "poor", "text": "%s got %d%% as %s." % (model, percent["percent"], title), **percent}
        if better:
            best = max(better, key=lambda row: (weigh(self.tally(row), weights) or (0,))[0])
            return {"label": "ok", "text": "It works, but %s did better as %s." % (best["model"], title), **percent}
        if score[0] < .75:
            return {"label": "ok", "text": "It works. None of your tested models did clearly better.", **percent}
        return {"label": "good", "text": "A good fit. None of your tested models did clearly better.", **percent}

    def ranking(self, role: str) -> dict:
        """The best model for a role, and those that could as well be the best."""
        weights = ROLES[role][1]
        found = [(score[0], row) for row in self._tested() if (score := weigh(self.tally(row), weights)) is not None]
        found.sort(key=lambda pair: -pair[0])
        if not found:
            return {"role": role, "title": ROLES[role][0], "best": None, "close": []}
        best = found[0][1]
        return {"role": role, "title": ROLES[role][0], "best": {"provider_id": best["provider_id"], "model": best["model"], "percent": round(found[0][0] * 100)}, "only": len(found) == 1,
                "close": [row["model"] for _, row in found[1:] if self.versus(best, row, weights) == 0]}

    def _programs(self) -> list[dict]:
        out = []
        for program in self.db.q("SELECT id, name, role, provider_id, model FROM programs ORDER BY position, id"):
            provider, model = ask.provider_of(self.ctx, program)
            if provider is not None and model:
                out.append({"id": program["id"], "name": program["name"], "role": role_of(program["role"]), "role_text": program["role"] or "", "provider_id": provider["id"], "model": model})
        return out

    def _seen(self) -> dict:
        kept = serialize.loads(self.db.get_setting("admin_scorecards_seen"), {})
        return kept if isinstance(kept, dict) else {}

    def _watch_models(self) -> None:
        """Remembers which model a program had before, for the warning."""
        seen, new = self._seen(), {}
        for p in self._programs():
            now, old = [p["provider_id"], p["model"]], seen.get(str(p["id"])) or {}
            new[str(p["id"])] = old if old.get("now") == now else {"now": now, "before": old.get("now")}
        if new != seen:
            self.db.set_setting("admin_scorecards_seen", json.dumps(new))

    def warnings(self) -> list[dict]:
        out, seen = [], self._seen()
        for p in self._programs():
            kept = seen.get(str(p["id"])) or {}
            before = kept.get("before")
            if not before or kept.get("now") != [p["provider_id"], p["model"]]:
                continue
            new, old = self._last(p["provider_id"], p["model"]), self._last(*before)
            if new and old and self.versus(new[0], old[0], ROLES[p["role"]][1]) < 0:
                out.append({"program_id": p["id"], "model": p["model"], "text": "%s now uses %s. For its role as %s that model did worse in the tests than %s, which it used before."
                            % (p["name"], p["model"], ROLES[p["role"]][0], before[1])})
        noted = serialize.loads(self.db.get_setting("admin_scorecards_noted"), [])
        for row in self._tested():
            tests = self._last(row["provider_id"], row["model"], 2)
            if len(tests) == 2 and tests[0]["id"] not in (noted if isinstance(noted, list) else []):
                worse = [kind for kind in tasks.KINDS if self.versus(tests[0], tests[1], {kind: 1.0}, VERY_SURE) < 0]
                if worse:
                    out.append({"program_id": None, "test": tests[0]["id"], "model": row["model"], "text": "%s did worse than in its test before, in: %s." % (row["model"], ", ".join(worse))})
        return out

    # -- the page --------------------------------------------------------------------------------------
    def routes(self, router: Any) -> None:
        router.add_get("/api/admin/scorecards", self.get_scorecards)
        router.add_get("/api/admin/scorecards/model", self.get_model)
        router.add_post("/api/admin/scorecards/run", self._start)
        router.add_post("/api/admin/scorecards/stop", self._halt)
        router.add_put("/api/admin/scorecards/settings", self._settings)
        router.add_post("/api/admin/scorecards/seen", self._dismiss)
        router.add_post("/api/admin/scorecards/tasks", self._task_add)
        router.add_delete(r"/api/admin/scorecards/tasks/{id:\d+}", self._task_delete)

    def _auto(self) -> bool:
        return self.db.get_setting("admin_scorecards_auto") == "1"

    def _models(self) -> list[dict]:
        """Every model that is in use, is the one of a provider, or was tested."""
        found: dict[tuple, dict] = {}

        def add(provider_id: Any, model: str) -> dict:
            return found.setdefault((provider_id, model), {"provider_id": provider_id, "model": model, "used_by": []})
        for p in self._programs():
            add(p["provider_id"], p["model"])["used_by"].append(p["name"])
        names = {}
        for provider in self.db.q("SELECT id, name, model FROM providers ORDER BY id"):
            names[provider["id"]] = provider["name"]
            if provider["model"]:
                add(provider["id"], provider["model"])
        for row in self.db.q("SELECT DISTINCT provider_id, model, base_url FROM admin_scores"):
            if self._provider(row) is not None:
                add(row["provider_id"], row["model"])
        return [{**one, "provider": names.get(one["provider_id"], "")} for one in found.values()]

    def _add_untested(self) -> dict | None:
        for one in self._models():
            if one["used_by"] and self.db.one("SELECT id FROM admin_scores WHERE provider_id=? AND model=?", (one["provider_id"], one["model"])) is None:
                return self._add(self.db.one("SELECT * FROM providers WHERE id=?", (one["provider_id"],)), one["model"], 1)
        return None

    def _own(self) -> list[dict]:
        return self.db.q("SELECT id, name, kind, task, how, answer FROM admin_score_tasks ORDER BY id")

    def _add(self, provider: dict, model: str, rounds: int) -> dict:
        own = self._own()
        number = self.db.x("INSERT INTO admin_scores(provider_id, base_url, provider, model, status, version, rounds, total, own, results, facts, tokens_in, tokens_out, error, created_at) "
                           "VALUES(?,?,?,?,'queued',?,?,?,?,'[]','{}',0,0,'',?)", (provider["id"], provider["base_url"], provider["name"], model, VERSION, rounds,
                                                                                   rounds * (tasks.PER_ROUND + len(own)), json.dumps(own), serialize.now_iso()))
        self._tell()
        return self.db.one("SELECT * FROM admin_scores WHERE id=?", (number,))

    def _public(self, row: dict, detail: bool = False) -> dict:
        results = serialize.loads(row["results"], [])
        out = {key: row[key] for key in ("id", "provider_id", "model", "status", "rounds", "total", "error", "created_at", "ended_at", "tokens_in", "tokens_out")}
        timed = [r for r in results if r.get("ms")]
        rates = [r["out"] * 1000 / r["ms"] for r in timed if r.get("out", 0) >= 50]     # in a short one the reading takes the time
        calls = [r["call"] for r in results if "call" in r]
        kinds = {}
        for kind, (good, count) in self.tally(row).items():
            share, low, high = wilson(good, count)
            kinds[kind] = {"right": good, "count": count, "percent": round(share * 100) if count else None, "low": round(low * 100), "high": round(high * 100)}
        out.update(done=len(results), kinds=kinds, not_judged=sum(r["ok"] is None for r in results), tokens_per_s=round(statistics.median(rates), 1) if rates else None,
                   ms=int(statistics.median(r["ms"] for r in timed)) if timed else None, calls_right=sum(calls), calls=len(calls),
                   facts=serialize.loads(row["facts"], {}), cost=prices.cost(self.db, row["provider_id"], row["model"], row["tokens_in"], row["tokens_out"]))
        if detail:
            out["results"] = [{key: r.get(key) for key in ("kind", "title", "ok", "said", "ms", "own")} for r in results]
        return out

    async def get_scorecards(self, request: web.Request) -> web.Response:
        active = self.db.q("SELECT * FROM admin_scores WHERE status IN ('queued','running') ORDER BY id")
        models = []
        for one in self._models():
            last = self._last(one["provider_id"], one["model"])
            models.append({**one, "last": self._public(last[0]) if last else None, "price": prices.price_of(self.db, one["provider_id"], one["model"])})
        team = [{**p, "role_title": ROLES[p["role"]][0], "fit": self.fit(p["provider_id"], p["model"], p["role"])} for p in self._programs()]
        return json_response({"models": models, "roles": [self.ranking(role) for role in ROLES], "team": team, "warnings": self.warnings(), "auto": self._auto(),
                              "active": [{**self._public(row), "waits": self._why if row["id"] == self._running else ""} for row in active], "tasks": self._own(),
                              "per_round": tasks.PER_ROUND, "guess": {"in": GUESS_IN, "out": GUESS_OUT},
                              "providers": self.db.q("SELECT id, name FROM providers ORDER BY id")})

    def _named(self, data: Any) -> tuple[dict, str]:
        try:
            number = int(data.get("provider_id"))
        except (TypeError, ValueError):
            raise ApiError(400, "provider_id is missing") from None
        model = str(data.get("model") or "").strip()
        if not model or len(model) > 300 or not model.isprintable():
            raise ApiError(400, "Write the name of the model.")
        provider = self.db.one("SELECT * FROM providers WHERE id=?", (number,))
        if provider is None:
            raise ApiError(404, "There is no such provider.")
        return provider, model

    async def get_model(self, request: web.Request) -> web.Response:
        provider, model = self._named(request.query)
        rows = [r for r in self.db.q("SELECT * FROM admin_scores WHERE provider_id=? AND model=? AND status NOT IN ('queued','running') ORDER BY id DESC", (provider["id"], model))
                if self._provider(r) is not None]
        done = [r for r in rows if r["status"] == "done"]
        return json_response({"tests": [self._public(r) for r in rows], "last": self._public(done[0], True) if done else None,
                              "fit": [{"title": ROLES[role][0], **self.fit(provider["id"], model, role)} for role in ROLES]})

    async def _start(self, request: web.Request) -> web.Response:
        body = await read_json(request)
        provider, model = self._named(body)
        rounds = as_int(body, "rounds", 1, 1, MAX_ROUNDS)
        active = self.db.q("SELECT provider_id, model FROM admin_scores WHERE status IN ('queued','running')")
        if any((r["provider_id"], r["model"]) == (provider["id"], model) for r in active):
            raise ApiError(409, "A test of this model is already on its way.")
        if len(active) >= MAX_QUEUE:
            raise ApiError(409, "There are %d tests waiting already." % MAX_QUEUE)
        row = self._add(provider, model, rounds)
        self.admin.log("user", "scorecards.test", {"model": model, "provider": provider["name"], "rounds": rounds})
        self._wake.set()
        return json_response({"test": self._public(row)}, status=201)

    async def _halt(self, request: web.Request) -> web.Response:
        """Stops one test, or all of them."""
        body = await read_json(request, allow_empty=True)
        number = body.get("id")
        for row in self.db.q("SELECT * FROM admin_scores WHERE status IN ('queued','running')"):
            if number is None or row["id"] == number:
                if row["id"] == self._running:
                    self._stop.add(row["id"])
                else:
                    self._finish(row["id"], "stopped", "Stopped by you.")
                self.admin.log("user", "scorecards.stopped", {"model": row["model"]})
        return json_response({"ok": True})

    async def _settings(self, request: web.Request) -> web.Response:
        on = as_bool(await read_json(request), "auto", default=self._auto())
        self.db.set_setting("admin_scorecards_auto", "1" if on else "0")
        self.admin.log("user", "scorecards.settings", {"auto": on})
        self._wake.set()
        return json_response({"auto": on})

    async def _dismiss(self, request: web.Request) -> web.Response:
        body = await read_json(request)
        if type(body.get("test")) is int:
            noted = serialize.loads(self.db.get_setting("admin_scorecards_noted"), [])
            self.db.set_setting("admin_scorecards_noted", json.dumps([*(noted if isinstance(noted, list) else []), body["test"]][-200:]))
            return json_response({"ok": True})
        number = str(body.get("program_id"))
        seen = self._seen()
        if number in seen:
            seen[number]["before"] = None
            self.db.set_setting("admin_scorecards_seen", json.dumps(seen))
        return json_response({"ok": True})

    async def _task_add(self, request: web.Request) -> web.Response:
        body = await read_json(request)
        new = {"name": as_str(body, "name", max_len=80, required=True), "kind": as_str(body, "kind", max_len=20, required=True), "task": as_str(body, "task", max_len=8000, required=True),
               "how": as_str(body, "how", max_len=20, default="exact"), "answer": as_str(body, "answer", max_len=2000, required=True)}
        if new["kind"] not in tasks.KINDS or new["how"] not in ("exact", "contains", "without"):
            raise ApiError(400, "Unknown kind of work or of check.")
        names = {row["name"] for row in self._own()}
        if len(names) >= MAX_OWN:
            raise ApiError(409, "There are %d tasks already. Delete one first." % MAX_OWN)
        if new["name"] in names or new["name"] in {q.title for q in tasks.questions(0, [])}:
            raise ApiError(409, "There is a task with this name already.")
        number = self.db.x("INSERT INTO admin_score_tasks(name, kind, task, how, answer, created_at) VALUES(?,?,?,?,?,?)", (*new.values(), serialize.now_iso()))
        self.admin.log("user", "scorecards.task_added", {"task": number, "name": new["name"]})
        self._tell()
        return json_response({"task": {"id": number, **new}}, status=201)

    async def _task_delete(self, request: web.Request) -> web.Response:
        number = path_int(request, "id")
        row = self.db.one("SELECT name FROM admin_score_tasks WHERE id=?", (number,))
        if row is None:
            raise ApiError(404, "This task no longer exists.")
        self.db.x("DELETE FROM admin_score_tasks WHERE id=?", (number,))
        self.admin.log("user", "scorecards.task_deleted", {"task": number, "name": row["name"]})
        self._tell()
        return json_response({"ok": True})


def _is_near(url: str) -> bool:
    """On this machine or in this network: only there is a model server asked for more than the usual protocol."""
    host = (urlsplit(url).hostname or "").lower()
    if portguard.loopback_port(url) is not None or host.endswith((".local", ".internal", ".lan")):
        return True
    try:
        return ipaddress.ip_address(host).is_private
    except ValueError:
        return False
