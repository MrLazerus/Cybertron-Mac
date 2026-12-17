"""prompt.py and tools_server.py: system prompt assembly, brain budget, server tools."""

from __future__ import annotations

import json
import os
import sys
import unittest
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_runtime_support as S  # noqa: E402

from cybertron import prompt, tools_server  # noqa: E402
from cybertron.tools_server import MEMORY_CAP, SERVER_TOOL_NAMES, SERVER_TOOLS, ServerTools  # noqa: E402


class PromptTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.ctx = S.make_ctx()
        self.program_id = S.add_program(self.ctx.db, "scout", name="Scout", role="Research analyst", allow_sudo=0, allow_internet=1)
        self.program = self.ctx.db.one("SELECT * FROM programs WHERE id=?", (self.program_id,))
        self.env = prompt.EnvFacts(slug="scout", geometry="1440x900", browser="Chromium", sudo=False, internet=True,
                                   now=datetime(2026, 3, 13, 9, 30, tzinfo=timezone.utc))

    async def build(self, **kw):
        return await prompt.build_system_prompt(self.ctx, self.program, env=kw.pop("env", self.env), **kw)

    async def test_identity_environment_and_rules(self):
        text = await self.build()
        self.assertTrue(text.startswith("You are **Scout**, an AI program running on CYBERTRON, working as: Research analyst."))
        for needle in ("Ubuntu 24.04", "`program-scout`", "/home/program-scout", "1440×900", "Chromium", "sudo: not available",
                       "Internet: available", "Friday, 2026-03-13 09:30", "~/.cybertron/inbox/",
                       "browser_snapshot", '[12] button "Sign in"', "ask_user", "request_human", "memory_write",
                       "brain_read", "Verify, do not assume", "Never print them"):
            self.assertIn(needle, text)
        self.assertNotIn("## Resources", text)
        self.assertNotIn("## Approvals", text)
        self.assertIn("You have no brain files yet", text)

    async def test_sudo_internet_control_and_approval_variants(self):
        env = prompt.EnvFacts(slug="scout", sudo=True, internet=False, now=self.env.now)
        self.program["approval_mode"] = "ask"
        text = await self.build(env=env, control="user")
        self.assertIn("sudo: available without a password", text)
        self.assertIn("Internet: blocked", text)
        self.assertIn("the user has taken control of your desktop", text)
        self.assertIn("## Approvals", text)

    async def test_gather_env_reads_program_flags(self):
        env = prompt.gather_env(dict(self.program, allow_sudo=1, allow_internet=0))
        self.assertEqual((env.slug, env.user, env.home, env.sudo, env.internet),
                         ("scout", "program-scout", "/home/program-scout", True, False))
        self.assertRegex(env.geometry, r"^\d+x\d+$")

    async def test_resources_list_env_names_never_values(self):
        self.ctx.db.x("INSERT INTO resources(program_id, name, kind, location, notes, env) VALUES(?,?,?,?,?,?)",
                      (self.program_id, "Build NAS", "smb", "smb://nas/builds", "Nightly builds live here.",
                       json.dumps({"NAS_USER": "svc-build", "NAS_PASSWORD": "hunter2-very-secret"})))
        self.ctx.db.x("INSERT INTO resources(program_id, name, kind, location, notes, env) VALUES(?,?,?,?,?,?)",
                      (self.program_id + 1, "Other program's thing", "url", "https://other", "", "{}"))
        text = await self.build()
        self.assertIn("## Resources", text)
        self.assertIn("**Build NAS** (smb): `smb://nas/builds`", text)
        self.assertIn("Nightly builds live here.", text)
        self.assertIn("`$NAS_PASSWORD`, `$NAS_USER`", text)
        self.assertNotIn("hunter2", text)
        self.assertNotIn("svc-build", text)
        self.assertNotIn("Other program's thing", text)

    async def test_brain_order_modes_and_index(self):
        brain = self.ctx.brain
        brain.put(self.program_id, "MEMORY.md", "- user likes tabs", mode="always")
        brain.put(self.program_id, "IDENTITY.md", "I am Scout, careful and terse.", mode="always")
        brain.put(self.program_id, "Style.md", "Write British English.", mode="always")
        brain.put(self.program_id, "Deploy runbook.md", "intro line\n\n## Deploying to prod\nsteps…", mode="reference")
        brain.put(self.program_id, "Hidden.md", "TOP SECRET DISABLED", mode="always", enabled=False)
        brain.put(0, "Company.md", "We are ACME.", mode="always")
        brain.put(0, "Glossary.md", "# Glossary of terms\nfoo: bar", mode="reference")
        text = await self.build()
        order = [text.index(marker) for marker in ('name="IDENTITY.md"', 'name="Company.md"', 'name="Style.md"',
                                                   'name="MEMORY.md"', "### Reference files")]
        self.assertEqual(order, sorted(order))
        self.assertIn("I am Scout, careful and terse.", text)
        self.assertIn('note="shared with every program"', text)
        self.assertIn("- `Deploy runbook.md` — 39 chars — Deploying to prod", text)
        self.assertIn("- `Glossary.md` — 28 chars, shared — Glossary of terms", text)
        self.assertNotIn("steps…", text)                 # reference content is not inlined
        self.assertNotIn("TOP SECRET DISABLED", text)
        self.assertNotIn("Hidden.md", text)

    async def test_budget_demotes_overflow_but_keeps_identity_and_memory(self):
        brain = self.ctx.brain
        brain.put(self.program_id, "IDENTITY.md", "I" * 5000, mode="always")
        brain.put(self.program_id, "MEMORY.md", "M" * 5000, mode="always")
        brain.put(0, "Shared big.md", "# Shared handbook\n" + "S" * 30000, mode="always")
        brain.put(self.program_id, "Big A.md", "# Alpha\n" + "A" * 20000, mode="always")
        brain.put(self.program_id, "Small.md", "small but useful", mode="always")
        files = await prompt.load_brain(self.ctx, self.program_id)
        selection = prompt.select_brain(files)
        self.assertEqual([f["name"] for f, _ in selection.always], ["IDENTITY.md", "Shared big.md", "Small.md", "MEMORY.md"])
        self.assertEqual(selection.demoted, ["Big A.md"])
        self.assertLessEqual(selection.always_chars, prompt.BRAIN_BUDGET_CHARS)
        self.assertEqual(selection.always_chars, 5000 + 5000 + 30018 + 16)
        text = await self.build()
        self.assertNotIn("A" * 200, text)
        self.assertIn("- `Big A.md` — 20008 chars — Alpha", text)
        self.assertIn("exceeded the always-loaded budget", text)
        self.assertIn("M" * 5000, text)

    async def test_first_heading(self):
        self.assertEqual(prompt.first_heading("\n\n## Title here \nbody"), "Title here")
        self.assertEqual(prompt.first_heading("no heading\nat all"), "no heading")
        self.assertEqual(prompt.first_heading(""), "")


class ServerToolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.ctx = S.make_ctx()
        self.program_id = S.add_program(self.ctx.db)
        self.program = self.ctx.db.one("SELECT * FROM programs WHERE id=?", (self.program_id,))
        self.tools = ServerTools(self.ctx)
        brain = self.ctx.brain
        brain.put(self.program_id, "Deploy runbook.md", "# Deploy\nRun `make release` on the build host.\nThen tag it.")
        brain.put(0, "Glossary.md", "# Glossary\nrelease: a tagged build\nhost: a machine")
        brain.put(self.program_id, "Off.md", "release notes hidden", enabled=False)

    def test_schemas(self):
        self.assertEqual(SERVER_TOOL_NAMES, {"brain_read", "brain_search", "memory_write", "ask_user", "request_human"})
        for tool in SERVER_TOOLS:
            self.assertEqual(tool["type"], "function")
            fn = tool["function"]
            self.assertTrue(fn["description"])
            self.assertEqual(fn["parameters"]["type"], "object")
            self.assertTrue(set(fn["parameters"]["required"]) <= set(fn["parameters"]["properties"]))
        from cybertron_common.toolspecs import PROGRAM_TOOLS
        self.assertFalse(SERVER_TOOL_NAMES & {t["function"]["name"] for t in PROGRAM_TOOLS})

    async def test_brain_read(self):
        out = await self.tools.execute(self.program, "brain_read", {"name": "Deploy runbook.md"})
        self.assertTrue(out["ok"])
        self.assertIn("make release", out["text"])
        fuzzy = await self.tools.execute(self.program, "brain_read", {"name": "glossary"})
        self.assertTrue(fuzzy["ok"])
        self.assertIn("shared brain file", fuzzy["text"])
        missing = await self.tools.execute(self.program, "brain_read", {"name": "Nope.md"})
        self.assertFalse(missing["ok"])
        self.assertIn("Deploy runbook.md, Glossary.md", missing["text"])
        self.assertFalse((await self.tools.execute(self.program, "brain_read", {"name": "Off.md"}))["ok"])
        self.assertFalse((await self.tools.execute(self.program, "brain_read", {}))["ok"])
        self.assertFalse((await self.tools.execute(self.program, "brain_read", {"name": "../../etc/passwd"}))["ok"])

    async def test_brain_search(self):
        out = await self.tools.execute(self.program, "brain_search", {"query": "release"})
        self.assertTrue(out["ok"])
        self.assertIn("Deploy runbook.md:2: Run `make release` on the build host.", out["text"])
        self.assertIn("Glossary.md:2: release: a tagged build", out["text"])
        self.assertNotIn("hidden", out["text"])
        ranked = await self.tools.execute(self.program, "brain_search", {"query": "build host"})
        self.assertIn("Deploy runbook.md:2", ranked["text"].splitlines()[1])     # both words beat one
        none = await self.tools.execute(self.program, "brain_search", {"query": "kubernetes"})
        self.assertTrue(none["ok"])
        self.assertIn("No matches", none["text"])
        self.assertFalse((await self.tools.execute(self.program, "brain_search", {"query": " "}))["ok"])

    async def test_memory_write_append_replace_and_cap(self):
        out = await self.tools.execute(self.program, "memory_write", {"content": "User prefers dark mode."})
        self.assertTrue(out["ok"])
        await self.tools.execute(self.program, "memory_write", {"content": "Repo lives in ~/work.", "mode": "append"})
        self.assertEqual(self.ctx.brain.read(self.program_id, "MEMORY.md"), "User prefers dark mode.\n\nRepo lives in ~/work.\n")
        await self.tools.execute(self.program, "memory_write", {"content": "# Memory\n- dark mode", "mode": "replace"})
        self.assertEqual(self.ctx.brain.read(self.program_id, "MEMORY.md"), "# Memory\n- dark mode\n")

        too_big = await self.tools.execute(self.program, "memory_write", {"content": "x" * MEMORY_CAP})
        self.assertFalse(too_big["ok"])
        self.assertIn("replace", too_big["text"])
        self.assertEqual(self.ctx.brain.read(self.program_id, "MEMORY.md"), "# Memory\n- dark mode\n")   # unchanged
        self.assertFalse((await self.tools.execute(self.program, "memory_write",
                                                   {"content": "y" * (MEMORY_CAP + 1), "mode": "replace"}))["ok"])
        fits = await self.tools.execute(self.program, "memory_write", {"content": "z" * (MEMORY_CAP - 1), "mode": "replace"})
        self.assertTrue(fits["ok"])
        self.assertEqual(len(self.ctx.brain.read(self.program_id, "MEMORY.md")), MEMORY_CAP)
        self.assertFalse((await self.tools.execute(self.program, "memory_write", {"content": ""}))["ok"])
        self.assertFalse((await self.tools.execute(self.program, "memory_write", {"content": "a", "mode": "prepend"}))["ok"])
        self.assertEqual(len(self.ctx.events.of("brain.updated")), 4)

    async def test_store_failure_is_reported_not_raised(self):
        def broken(*args, **kwargs):
            raise OSError("disk full")
        self.ctx.brain.write = broken
        out = await self.tools.execute(self.program, "memory_write", {"content": "note"})
        self.assertFalse(out["ok"])
        self.assertIn("disk full", out["text"])
        self.assertFalse((await self.tools.execute(self.program, "ask_user", {"question": "?"}))["ok"])   # runtime's job

    async def test_brain_access_tolerates_async_and_dict_stores(self):
        class AsyncStore:
            async def list(self, program_id):
                return [{"name": "A.md", "scope": "program"}, {"name": "S.md", "scope": "shared"}]

            async def read(self, program_id, name):
                return {"name": name, "content": "content of %s for %s" % (name, program_id)}

        self.ctx.brain = AsyncStore()
        access = tools_server.BrainAccess(self.ctx)
        files = await access.files(7)
        self.assertEqual([(f["name"], f["scope"], f["mode"], f["enabled"]) for f in files],
                         [("A.md", "program", "reference", True), ("S.md", "shared", "reference", True)])
        self.assertEqual(await access.read(7, "A.md"), "content of A.md for 7")
        self.assertEqual(await access.read(7, "S.md", "shared"), "content of S.md for 0")


if __name__ == "__main__":
    unittest.main()
