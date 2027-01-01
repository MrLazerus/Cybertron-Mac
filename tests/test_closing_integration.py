"""Cross-component contracts closed after the review fixes: things one component promised and
another relies on (server <-> programd <-> gridctl <-> web).

- message.delta carries "offset"; the message list serves the live text of a streaming message
- taking control cancels the program's screen tool that is in flight
- "timed out and was cancelled" is only said when programd confirms it stopped something
- program.alerts: browser without sandbox / browser problem / firewall rules missing
- control returns to the program when nobody is watching the desktop any more
- programd refuses requests addressed to another program (X-Cybertron-Slug)
- provider edits make the runtime forget what it learnt about the provider
- gridctl program-create warnings reach the caller
"""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_runtime_support as S  # noqa: E402
import test_runtime_loop as L  # noqa: E402
from test_foundation_support import Harness  # noqa: E402

import aiohttp  # noqa: E402

from cybertron import programs as programs_mod  # noqa: E402
from cybertron import programd_client  # noqa: E402
from cybertron.programd_client import ProgramdClient, _normalize_health  # noqa: E402
from cybertron_programd.config import Config  # noqa: E402
from cybertron_programd.server import serve  # noqa: E402


# -- runtime: stream offsets and live text ---------------------------------------------------------
class StreamOffsetTests(L.Base):
    async def test_deltas_carry_offsets_and_the_live_text_matches_them(self):
        hold = asyncio.Event()
        text = "alpha \U0001F680 beta gamma delta " * 40
        self.stub.script += [{"content": text, "reasoning": "thinking it over " * 20, "slice": 97, "hold": hold}]
        await self.rt.submit(self.program, "go")
        await S.wait_until(lambda: bool(self.rt._live))
        await asyncio.sleep(0.2)                 # let whatever was sent before the hold be flushed
        (mid, streamer), = self.rt._live.items()
        live = self.rt.live_messages(self.program)
        self.assertEqual(set(live), {mid})
        self.assertEqual(self.rt.live_messages(self.program + 1), {})
        # What the list serves is exactly what the deltas published so far add up to.
        seen = {"content": "", "reasoning": ""}
        for event in self.ctx.events.of("message.delta"):
            self.assertEqual(event["offset"], len(seen[event["field"]]), event)
            seen[event["field"]] += event["text"]
        self.assertEqual(live[mid], seen)
        self.assertTrue(seen["content"] or seen["reasoning"])
        hold.set()
        await self.settle()
        seen = {"content": "", "reasoning": ""}
        for event in self.ctx.events.of("message.delta"):
            self.assertEqual(event["offset"], len(seen[event["field"]]))
            seen[event["field"]] += event["text"]
        self.assertEqual(seen["content"], text)
        self.assertEqual(self.rt._live, {})
        self.assertEqual(self.rt.live_messages(self.program), {})

    async def test_a_stopped_stream_leaves_no_live_entry(self):
        hold = asyncio.Event()
        self.stub.script += [{"content": "partial answer " * 30, "slice": 50, "hold": hold}]
        await self.rt.submit(self.program, "go")
        await S.wait_until(lambda: bool(self.rt._live))
        await self.rt.stop(self.program)
        await self.settle()
        self.assertEqual(self.rt._live, {})


# -- runtime: a human taking control interrupts the program's hands ------------------------------------
class TakeControlTests(L.Base):
    async def test_take_control_cancels_the_screen_tool_in_flight(self):
        released = asyncio.Event()
        programd = self.ctx.programd

        async def typing(slug, call_id, args):
            await released.wait()
            return {"ok": False, "text": "desktop_type was cancelled before it finished.", "images": [],
                    "meta": {"cancelled": True}}

        async def cancel(slug, call_id):
            programd.cancelled.append((slug, call_id))
            released.set()
            return True

        programd.handlers["desktop_type"] = typing
        programd.cancel = cancel
        self.stub.script += [
            {"tool_calls": [S.tool_call("desktop_type", {"text": "x" * 400}, "t1")]},
            {"content": "Waiting for you."},
        ]
        await self.rt.submit(self.program, "type it")
        await S.wait_until(lambda: "desktop_type" in programd.names())
        await self.rt.set_control(self.program, "user")
        await self.settle()
        self.assertEqual(programd.cancelled, [("scout", "t1")])
        result = next(m for m in self.hist() if m["role"] == "tool")
        self.assertIn("interrupted", result["content"])
        self.assertIn("human has control", result["content"])

    async def test_take_control_leaves_shell_calls_alone(self):
        gate = asyncio.Event()

        async def slow(slug, call_id, args):
            await gate.wait()
            return {"ok": True, "text": "done", "images": [], "meta": {}}

        self.ctx.programd.handlers["shell_exec"] = slow
        self.stub.script += [{"tool_calls": [S.tool_call("shell_exec", {"command": "make"}, "s1")]},
                             {"content": "Built."}]
        await self.rt.submit(self.program, "build")
        await S.wait_until(lambda: "shell_exec" in self.ctx.programd.names())
        await self.rt.set_control(self.program, "user")
        await asyncio.sleep(0.05)
        self.assertEqual(self.ctx.programd.cancelled, [])
        gate.set()
        await self.settle()
        self.assertEqual(next(m for m in self.hist() if m["role"] == "tool")["content"], "done")


# -- programd client: health fields, cancel detail, timeout wording ------------------------------------
class ProgramdClientContractTests(unittest.IsolatedAsyncioTestCase):
    def test_health_passes_the_browser_fields_and_nothing_else(self):
        out = _normalize_health({"ok": True, "slug": "scout", "display": ":10", "browser": "up",
                                 "browser_sandbox": "off", "browser_error": "port  9310\nheld by uid 1002",
                                 "extra": {"x": 1}}, "scout")
        self.assertEqual(out, {"ok": True, "slug": "scout", "display": ":10", "browser": "up",
                               "browser_sandbox": "off", "browser_error": "port 9310 held by uid 1002"})
        out = _normalize_health({"ok": True, "slug": "scout", "browser_sandbox": "<b>", "browser_error": 7}, "scout")
        self.assertNotIn("browser_sandbox", out)
        self.assertNotIn("browser_error", out)

    async def test_cancel_detail_and_timeout_wording(self):
        client = ProgramdClient(fake=True)
        backend = client.backend
        self.assertEqual(await client.cancel_detail("scout", "c1"), {"told": True, "cancelled": True})
        self.assertTrue(await client.cancel("scout", "c1"))

        async def never(slug, call_id, name, args, timeout):
            await asyncio.sleep(30)

        async def not_stopped(slug, call_id):
            return {"ok": True, "cancelled": False}

        backend.call_tool = never
        result = await client.call_tool("scout", "c2", "file_write", {}, timeout=0.05)
        self.assertIn("and was cancelled", result["text"])
        self.assertTrue(result["meta"]["cancelled"])
        backend.cancel = not_stopped
        result = await client.call_tool("scout", "c3", "file_write", {}, timeout=0.05)
        self.assertNotIn("was cancelled", result["text"])
        self.assertIn("may still be running", result["text"])
        self.assertFalse(result["meta"]["cancelled"])


# -- programd: requests addressed to another program are refused ---------------------------------------------
class ProgramdSlugHeaderTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="ct"))
        home = self.base / "home"
        home.mkdir()
        env_file = self.base / "program.env"
        env_file.write_text("")
        self.cfg = Config(slug="scout", home=Path(os.path.realpath(home)), socket_path=self.base / "b.sock",
                          display="", cdp_port=1, geometry="1280x800", env_file=env_file,
                          browser_file=self.base / "none", allow_no_sandbox_file=self.base / "allow")
        self.stop = asyncio.Event()
        self.server = asyncio.create_task(serve(self.cfg, self.stop))
        for _ in range(200):
            if self.cfg.socket_path.exists():
                break
            await asyncio.sleep(0.02)
        self.http = aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=str(self.cfg.socket_path)))

    async def asyncTearDown(self):
        await self.http.close()
        self.stop.set()
        await asyncio.wait_for(self.server, 10)
        shutil.rmtree(self.base, ignore_errors=True)

    async def test_wrong_slug_is_refused_before_anything_runs(self):
        marker = self.cfg.home / "ran"
        for method, path, kw in (
                ("GET", "/v1/health", {}),
                ("POST", "/v1/tool", {"json": {"call_id": "c", "name": "shell_exec",
                                               "args": {"command": "touch %s" % marker}}}),
                ("PUT", "/v1/file?path=x.txt", {"data": b"secret meant for another program"})):
            async with self.http.request(method, "http://programd" + path,
                                         headers={"X-Cybertron-Slug": "trace"}, **kw) as r:
                self.assertEqual(r.status, 421, path)
                self.assertIn("another program", (await r.json())["error"])
        self.assertFalse(marker.exists())
        self.assertFalse((self.cfg.inbox_dir / "x.txt").exists())

    async def test_own_slug_and_no_header_are_served(self):
        for headers in ({"X-Cybertron-Slug": "scout"}, {}):
            async with self.http.get("http://programd/v1/health", headers=headers) as r:
                self.assertEqual(r.status, 200)
                self.assertEqual((await r.json())["slug"], "scout")

    async def test_an_upload_that_breaks_off_leaves_nothing_behind(self):
        """The server ends one in the middle when it is too large, or when an upgrade has begun (put_file)."""
        uid, path = os.getuid(), str(self.cfg.socket_path)
        client = ProgramdClient(fake=False, peer_uid=lambda slug: uid, socket_path=lambda slug: path)
        self.addAsyncCleanup(client.close)

        async def parts(whole):
            for _ in range(20):
                yield b"x" * 50_000
            if not whole:
                raise RuntimeError("no more")

        with self.assertRaises(Exception):
            await client.write_file("scout", "half.bin", parts(False))
        self.assertEqual((await client.write_file("scout", "whole.bin", parts(True)))["size"], 1_000_000)
        await S.wait_until(lambda: os.listdir(self.cfg.inbox_dir) == ["whole.bin"])

    async def test_the_real_client_sends_the_header_and_reports_a_foreign_daemon_as_down(self):
        uid = os.getuid()
        path = str(self.cfg.socket_path)
        client = ProgramdClient(fake=False, peer_uid=lambda slug: uid, socket_path=lambda slug: path)
        try:
            self.assertTrue((await client.health("scout"))["ok"])
            # The same socket reached under another program's name (a swapped symlink):
            self.assertFalse((await client.health("trace"))["ok"])
            result = await client.call_tool("trace", "c1", "shell_exec", {"command": "id"}, timeout=5)
            self.assertFalse(result["ok"])
            self.assertEqual(result["meta"].get("status"), 421)
        finally:
            await client.close()


# -- control server: alerts, warnings, control hand-back, provider cache -----------------------------
class ServerContractTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.h = await Harness.start()
        self.addAsyncCleanup(self.h.close)
        self.ctx = self.h.ctx

    def audit(self, action):
        return [e for e in self.ctx.audit.entries(200) if e["action"] == action]

    async def test_browser_without_sandbox_becomes_an_alert(self):
        program = await self.h.make_program()
        self.assertEqual(program["alerts"], [])
        health = {"ok": True, "slug": "scout", "display": ":10", "browser": "up", "browser_sandbox": "off"}

        async def fake_health(slug):
            return dict(health)

        self.ctx.programd.backend.health = fake_health
        await self.ctx.programs.refresh("scout", force=True)
        got = (await self.h.call("GET", f"/api/programs/{program['id']}"))["program"]
        self.assertEqual(got["alerts"], [programs_mod.ALERT_NO_SANDBOX])
        self.assertEqual(len(self.audit("security.program_alert")), 1)
        await self.ctx.programs.refresh("scout", force=True)
        self.assertEqual(len(self.audit("security.program_alert")), 1)          # once, not per probe
        health.update(browser_sandbox="on", browser_error="CDP port 9310 is held by uid 1002")
        await self.ctx.programs.refresh("scout", force=True)
        got = (await self.h.call("GET", "/api/state"))["programs"][0]
        self.assertEqual(len(got["alerts"]), 1)
        self.assertIn("held by uid 1002", got["alerts"][0])
        health.pop("browser_error")
        await self.ctx.programs.refresh("scout", force=True)
        self.assertEqual(self.ctx.programs.get(program["id"])["alerts"], [])
        self.assertTrue(self.audit("security.program_alert_cleared"))

    async def test_missing_firewall_rules_become_an_alert(self):
        program = await self.h.make_program()
        grid = self.ctx.gridctl
        grid.fake = False                      # the periodic check is skipped for the in-memory fake
        real_run = grid.backend.run
        state = {"firewall": "missing"}

        async def run(cmd, args, stdin):
            out = await real_run(cmd, args, stdin)
            if cmd == "program-status":
                out = dict(out, **state)
            return out

        grid.backend.run = run
        await self.ctx.programs.refresh("scout", force=True)
        self.assertEqual(self.ctx.programs.get(program["id"])["alerts"], [programs_mod.ALERT_FIREWALL])
        self.assertEqual(self.audit("security.program_alert")[0]["action"], "security.program_alert")
        # Re-checked at most once a minute while the desktop is up ...
        state["firewall"] = "ok"
        await self.ctx.programs.refresh("scout", force=True)
        self.assertEqual(self.ctx.programs.get(program["id"])["alerts"], [programs_mod.ALERT_FIREWALL])
        # ... and cleared by the next check.
        self.ctx.programs._fw_checked.clear()
        await self.ctx.programs.refresh("scout", force=True)
        self.assertEqual(self.ctx.programs.get(program["id"])["alerts"], [])

    async def test_program_create_warning_reaches_the_caller_and_the_audit_log(self):
        real_run = self.ctx.gridctl.backend.run

        async def run(cmd, args, stdin):
            out = await real_run(cmd, args, stdin)
            if cmd == "program-create":
                out = dict(out, warning="desktop defaults not applied: 1")
            return out

        self.ctx.gridctl.backend.run = run
        program = await self.h.make_program()
        self.assertEqual(program["warning"], "desktop defaults not applied: 1")
        self.assertEqual(len(self.audit("program.create_warning")), 1)
        self.assertNotIn("warning", (await self.h.call("GET", f"/api/programs/{program['id']}"))["program"])

    async def test_program_create_fails_closed_and_rolls_back_when_the_firewall_cannot_load(self):
        grid = self.ctx.gridctl.backend
        grid.fail["program-create"] = "nft: could not load the isolation rules"
        resp = await self.h.call("POST", "/api/programs", {"name": "Scout"}, expect=502)
        self.assertIn("could not load the isolation rules", resp["error"])
        self.assertEqual([c[0] for c in grid.calls], ["program-create", "program-delete"])
        self.assertEqual((await self.h.call("GET", "/api/programs"))["programs"], [])

    async def test_control_returns_to_the_program_when_nobody_watches(self):
        program = await self.h.make_program()
        hub = self.ctx.vnc
        hub.fake = False
        hub.control_grace = 0.05
        await self.h.call("POST", f"/api/programs/{program['id']}/control", {"holder": "user"})
        self.assertEqual(self.h.runtime.status(program["id"])["control"], "user")
        await asyncio.sleep(0.2)
        self.assertEqual(self.h.runtime.status(program["id"])["control"], "program")
        released = self.audit("desktop.control_released")
        self.assertEqual(len(released), 1)
        self.assertIn("scout", str(released[0]["detail"]))

    async def test_a_viewer_keeps_control_and_its_departure_starts_the_countdown(self):
        program = await self.h.make_program()
        hub = self.ctx.vnc
        hub.fake = False
        hub.control_grace = 0.05
        viewer = object()
        hub.add(program["id"], viewer)
        await self.h.call("POST", f"/api/programs/{program['id']}/control", {"holder": "user"})
        await asyncio.sleep(0.15)
        self.assertEqual(self.h.runtime.status(program["id"])["control"], "user")       # somebody is watching
        hub.remove(program["id"], viewer)
        hub.viewer_left(self.ctx, program["id"], "scout")
        await asyncio.sleep(0.01)
        hub.add(program["id"], viewer)                                                    # a quick reconnect
        await asyncio.sleep(0.15)
        self.assertEqual(self.h.runtime.status(program["id"])["control"], "user")
        hub.remove(program["id"], viewer)
        hub.viewer_left(self.ctx, program["id"], "scout")
        await asyncio.sleep(0.2)
        self.assertEqual(self.h.runtime.status(program["id"])["control"], "program")
        self.assertEqual(len(self.audit("desktop.control_released")), 1)

    async def test_handing_back_explicitly_disarms_the_countdown(self):
        program = await self.h.make_program()
        hub = self.ctx.vnc
        hub.fake = False
        hub.control_grace = 0.05
        await self.h.call("POST", f"/api/programs/{program['id']}/control", {"holder": "user"})
        await self.h.call("POST", f"/api/programs/{program['id']}/control", {"holder": "program"})
        await asyncio.sleep(0.15)
        self.assertEqual(self.audit("desktop.control_released"), [])

    async def test_message_list_serves_live_text_of_a_streaming_message(self):
        program = await self.h.make_program()
        message = await self.h.runtime.submit(program["id"], "stored text")
        self.h.runtime.live_messages = lambda program_id: (
            {message["id"]: {"content": "stored text and what streamed since", "reasoning": "hm"}}
            if program_id == program["id"] else {})
        got = (await self.h.call("GET", f"/api/programs/{program['id']}/messages"))["messages"]
        self.assertEqual((got[0]["content"], got[0]["reasoning"], got[0]["streaming"]),
                         ("stored text and what streamed since", "hm", True))

    async def test_provider_edit_and_delete_make_the_runtime_forget(self):
        forgotten = []
        self.h.runtime.forget_provider = forgotten.append
        provider = await self.h.make_provider()
        await self.h.call("PUT", f"/api/providers/{provider['id']}", {"model": "other"})
        await self.h.call("DELETE", f"/api/providers/{provider['id']}")
        self.assertEqual(forgotten, [provider["id"], provider["id"]])

    async def test_kill_is_audited_before_the_runtime_is_awaited(self):
        seen = []

        async def set_kill(on):
            seen.append([e["action"] for e in self.ctx.audit.entries(50) if e["action"].startswith("grid.kill")])

        self.h.runtime.set_kill = set_kill
        await self.h.call("POST", "/api/kill", {"on": True})
        self.assertEqual(seen, [["grid.kill_on"]])

    async def test_schema_has_the_runtime_queue_table(self):
        self.assertEqual(self.ctx.db.q("SELECT * FROM pending_inputs"), [])


# -- deployment files agree with the code ---------------------------------------------------------
class DeploymentContractTests(unittest.TestCase):
    ROOT = Path(__file__).resolve().parent.parent

    def read(self, rel):
        return (self.ROOT / rel).read_text(encoding="utf-8")

    def test_provision_requires_session_keys_only_with_the_password_login(self):
        """The session key belongs to the opt-in password login. Without a login (the default)
        the line is not written, and an upgrade removes the one earlier versions wrote."""
        text = self.read("vm/provision.sh")
        self.assertEqual(text.count("'CYBERTRON_SESSION_KEY=required'"), 1)
        self.assertEqual(text.count("CYBERTRON_SESSION_KEY=required"), 1)       # not in the new-file template
        block = text[text.index('if [ "$AUTH_MODE" = password ]; then'):]
        block = block[:block.index("# CYBERTRON_ALLOW_FROM:")]
        password_part, none_part = block.split("\nelse\n", 1)
        self.assertIn("grep -q 'CYBERTRON_SESSION_KEY' \"$ENV_FILE\"", password_part)   # an operator's choice is kept
        self.assertIn("'CYBERTRON_SESSION_KEY=required'", password_part)
        self.assertIn("-e '/^CYBERTRON_SESSION_KEY=/d'", none_part)

    def test_programd_unit_does_not_load_the_secrets_file(self):
        unit = [line for line in self.read("vm/systemd/cybertron-programd@.service").splitlines()
                if not line.startswith("#")]
        self.assertFalse([line for line in unit if ".env" in line])
        # ... because programd reads it itself, from the same path gridctl writes
        self.assertIn("parse_env_file_raw(self.env_file)", self.read("programd/cybertron_programd/config.py"))

    def test_server_unit_has_a_memory_backstop(self):
        unit = self.read("vm/systemd/cybertron.service")
        self.assertIn("\nMemoryMax=2G\n", unit)
        self.assertIn("\nMemoryHigh=", unit)
        self.assertNotIn("\nNoNewPrivileges", unit)      # sudo -> gridctl must keep working

    def test_sandbox_opt_in_file_is_the_same_everywhere(self):
        marker = "/etc/cybertron/allow-no-sandbox"
        self.assertRegex(self.read("common/cybertron_common/paths.py"),
                         r'ALLOW_NO_SANDBOX_FILE = ETC_DIR / "allow-no-sandbox"')
        self.assertIn(marker, self.read("vm/provision.sh"))
        self.assertIn(marker, self.read("vm/session/browser.sh"))

    def test_prompt_explains_uploads(self):
        text = self.read("server/cybertron/prompt.py")
        self.assertIn("file-input", text)
        self.assertIn("opened a file chooser", text)


if __name__ == "__main__":
    unittest.main()
