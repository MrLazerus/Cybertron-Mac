"""Shared by the tests of Use GPU: the real runtime in the real server, and a simulated computer with a GPU (gpu_fake.py)
that speaks the real interface over a real socket."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_mcp_runtime as M  # noqa: E402
import test_runtime_support as S  # noqa: E402
from test_vm_gridctl import load_module  # noqa: E402

from cybertron import gpu as gpu_mod  # noqa: E402
from cybertron.gpu_fake import Simulation  # noqa: E402

EXAMPLES = b"".join(b'{"text": "example %d"}\n' % n for n in range(60))
TRAIN = {"model": "sim-1b-4bit", "dataset": "mine", "name": "tuned", "iters": 40, "batch_size": 1, "max_seq_length": 512, "num_layers": 8}


class GpuCase(M.Case):
    """A program whose GPU tools are on, and a computer that has not turned on Use GPU yet."""

    async def asyncSetUp(self):
        patch = mock.patch.object(gpu_mod, "POLL_SECONDS", 0.05)
        patch.start()
        self.addCleanup(patch.stop)
        await super().asyncSetUp()
        self.gpu, self.grid = self.ctx.gpu, self.ctx.gridctl.backend
        self.sim = Simulation(self.grid, step=0.02)
        await self.gpu.simulate(self.sim)
        await self.call("PUT", self.url, {"host_gpu_tools": True})
        self.home = "/home/program-%s/" % self.program["slug"]
        self.ctx.programd.backend.put(self.program["slug"], self.home + "data.jsonl", EXAMPLES)

    async def document(self):
        return await self.call("GET", "/api/gpu")

    async def state_is(self, *states, timeout=10):
        await S.wait_until(lambda: self.gpu.state()[0] in states, timeout)
        return await self.document()

    async def turn_on(self):
        digest = (await self.document())["offer_digest"]
        await self.call("POST", "/api/gpu/on", {"confirm": True, "offer_digest": digest})
        return await self.state_is("on", "running")

    async def script(self, *calls, end="finished"):
        """The model makes these calls, one after the other, and then says that it has finished."""
        self.stub.script += [{"content": "", "tool_calls": [S.tool_call(name, args, "c%d" % n)]} for n, (name, args) in enumerate(calls)]
        self.stub.script.append({"content": end})

    async def question(self):
        """The approval that waits."""
        await S.wait_until(lambda: self.ctx.runtime.status(self.program["id"])["status"] == "waiting_approval")
        (approval,) = (await self.call("GET", "/api/approvals"))["approvals"]
        return approval

    async def decide(self, approval, decision="approve", expect=200, **more):
        return await self.call("POST", "/api/approvals/%d" % approval["id"], {"decision": decision, **more}, expect=expect)

    async def run_tool(self, name, args, decision="approve"):
        """One call in a run of its own; returns its card."""
        await self.script((name, args))
        await self.say(wait=False)
        if decision:
            await self.decide(await self.question(), decision)
        await self.quiet()
        return (await self.tools())[-1]

    async def with_dataset(self):
        await self.turn_on()
        card = await self.run_tool("gpu_dataset_upload", {"path": "data.jsonl", "name": "mine"})
        self.assertEqual(card["status"], "ok", card)

    def asked_host(self, verb):
        return [one for one in self.sim.verbs if one["verb"] == verb]

    async def actions(self):
        return [entry["action"] for entry in await self.audit()]

    async def everything_written(self):
        """All that is kept: for a look whether something is in it that must not be."""
        return json.dumps([self.ctx.db.q("SELECT * FROM %s" % table) for table in ("audit", "approvals", "messages", "history", "gpu_jobs", "settings")],
                          default=str)


class RootCase(unittest.TestCase):
    """gridctl below a temporary folder, without running a command. ``states`` and ``runs`` stand for the machine."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir="/tmp")           # a socket needs a short path
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ctl = load_module(self.root)
        for slug, number in (("scout", 10), ("nova", 11)):
            path = self.root / "etc/cybertron/programs" / (slug + ".conf")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("DISPLAY_NUM=%d\nCDP_PORT=%d\nGEOMETRY=1440x900\nINTERNET=on\n" % (number, 9300 + number))
        self.states: dict[str, tuple] = {}          # unit -> (state, control group)
        self.runs: set[str] = set()                 # programs of which a process runs
        for name, value in (("unit_facts", lambda units: {u: self.states[u] for u in units if u in self.states}),
                            ("user_runs", lambda slug: slug in self.runs),
                            ("root_in_group", lambda group: group.endswith("root"))):
            patch = mock.patch.object(self.ctl, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def call(self, *args, stdin=b""):
        out = io.StringIO()
        with mock.patch.object(sys, "stdin", types.SimpleNamespace(buffer=io.BytesIO(stdin))), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(io.StringIO()), mock.patch.dict(os.environ):
            code = self.ctl.main(["gridctl", *args])
        return code, json.loads(out.getvalue())

    def ok(self, *args, **kw):
        code, data = self.call(*args, **kw)
        self.assertEqual(code, 0, data)
        return data

    def refused(self, *args, **kw):
        code, data = self.call(*args, **kw)
        self.assertNotEqual(code, 0, data)
        return data["error"]
