"""Upgrades from the web, the server's part (api_update.py, SPEC 4.3 and section 12).

The server and its routes are real, and so are gridctl's update commands, on a folder that stands for the machine.
Played are the clock, the updater's files where a test wants a certain moment, and GitHub: ``fetch`` of the world
below returns a local release. Nothing here contacts anybody.
"""
from __future__ import annotations

import ast
import asyncio
import contextlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_runtime_support as S  # noqa: E402
import update_support as U  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402
from release_support import IDENTITY, Key, encode, manifest_for, needs_ssh_keygen  # noqa: E402
from test_foundation_support import H, PASSWORD, TOKEN, FakeRuntime  # noqa: E402

from cybertron import api_update, gridctl as gridctl_client  # noqa: E402
from cybertron.api_util import ApiError  # noqa: E402
from cybertron.app import create_app  # noqa: E402
from cybertron.gridctl import FakeBackend, Gridctl, GridctlBusy, GridctlError  # noqa: E402
from cybertron.runtime import HoldError, Runtime  # noqa: E402
from cybertron_common import release  # noqa: E402

NOW = datetime(2027, 2, 1, 12, 0, 0, tzinfo=timezone.utc)
RUNNING = "An upgrade is running. Try again when it has finished."
BUSY = [{"id": 1, "name": "Scout", "status": "working", "queued": 2}]


class World:
    """The machine around the server, below ``root``. It is also the backend of the gridctl client: the update
    commands are those of vm/gridctl, and the rest is the in-memory fake."""

    def __init__(self, root: Path, signers: str = ""):
        self.root = root
        self.clock, self.ticks = NOW, 1000.0
        self.calls: list[tuple] = []
        self.refuse: dict[str, str] = {}        # command -> error
        self.units = False                      # one of the updater's units is at work
        self.fetched = 0
        self.manifest: dict = {}
        self.problem: release.ReleaseError | None = None
        self.sign = None                        # signs the manifest; None: the signature is not looked at
        self.fake = FakeBackend()
        self.install("0.2.0")
        U.put(root / "opt/cybertron/vm/release.json", json.dumps({"schema": 1, "edition": "mac", "repo": IDENTITY.repo}))
        U.put(root / "etc/cybertron/layout", "2\n")
        self.policy("on")
        U.put(root / "usr/local/lib/cybertron-update/0.2.0/release-signers", signers)
        U.link(root / "usr/local/lib/cybertron-update/current", "0.2.0")
        self.updates_folder.mkdir(parents=True)
        self.reboot("boot-one", 7)
        self.gridctl = U.load_script(U.REPO / "vm/gridctl", "gridctl_of_the_api", GRIDCTL_ROOT=str(root))
        self.gridctl.time = types.SimpleNamespace(
            time=lambda: self.now().timestamp(), strftime=time.strftime, gmtime=time.gmtime)
        self.offer()

    @property
    def updates_folder(self) -> Path:
        return self.root / "var/lib/cybertron-update"

    def install(self, version: str, **fields) -> None:
        U.put(self.root / "opt/cybertron/VERSION.json", json.dumps({
            "schema": 1, "edition": "mac", "version": version, "commit": "a" * 40, "source": "source",
            "installed_at": "2027-01-10T08:00:00Z", "released_at": None,
            "launcher": {"kind": "mac", "version": "0.2.0"}, **fields}))

    def policy(self, value: str) -> None:
        U.put(self.root / "etc/cybertron/cybertron.env", "CYBERTRON_WEB_UPDATES=%s\n" % value if value else "\n")

    def reboot(self, boot: str, started: int) -> None:
        U.put(self.root / "proc/sys/kernel/random/boot_id", boot + "\n")
        U.put(self.root / "proc/1/stat", "1 (a (strange) name) S %s %d 0\n" % (" ".join(["0"] * 18), started))

    def offer(self, version: str = "0.3.0", **changes) -> None:
        self.problem = None
        self.manifest = manifest_for(b"no tarball", version, **{"released_at": "2027-01-20T00:00:00Z", **changes})

    def fetch(self, identity, signers) -> release.Release:
        self.fetched += 1
        if self.problem:
            raise self.problem
        raw = encode(self.manifest)
        if self.sign is not None:
            return release.open_release(raw, [self.sign(raw)], signers, identity)
        manifest = release.parse_manifest(raw)
        release.check_identity(manifest, identity)
        return release.Release(manifest, raw, [], signers[0])

    def now(self) -> datetime:
        return self.clock + timedelta(seconds=int(self.ticks - 1000))

    def connect(self, ctx) -> None:
        updates, root = ctx.updates, self.root
        updates.folder = self.updates_folder
        updates.version_file = root / "opt/cybertron/VERSION.json"
        updates.identity_file = root / "opt/cybertron/vm/release.json"
        updates.signers_file = root / "usr/local/lib/cybertron-update/current/release-signers"
        updates.layout_file = root / "etc/cybertron/layout"
        updates.proc = root / "proc"
        updates.fetch, updates.now, updates.monotonic = self.fetch, self.now, lambda: self.ticks
        updates.platform = lambda: "lima"

        async def units_active() -> bool:
            return self.units

        updates.units_active = units_active
        ctx.gridctl.backend = self

    async def run(self, cmd, args, stdin):
        if not cmd.startswith("update-"):
            return await self.fake.run(cmd, args, stdin)
        self.calls.append((cmd, *args))
        if cmd in self.refuse:
            raise GridctlError("gridctl %s failed: %s" % (cmd, self.refuse[cmd]))
        try:
            return self.gridctl.dispatch(cmd, list(args))
        except (self.gridctl.GridError, self.gridctl.UsageError) as exc:
            raise GridctlError("gridctl %s failed: %s" % (cmd, exc))

    def commands(self) -> list[str]:
        return [" ".join(call) for call in self.calls if call[0] != "update-policy"]

    # --- what the updater writes, in its order ---

    def status(self) -> dict:
        return json.loads((self.updates_folder / "status.json").read_text())

    def write_status(self, state: str, **fields) -> None:
        U.put(self.updates_folder / "status.json", json.dumps({
            "schema": 1, "state": state, "tag": "v0.3.0", "version": "0.3.0", "from_version": "0.2.0",
            "started_at": "2027-02-01T12:00:00Z", "heartbeat": release.format_time(self.now()), "warnings": [], "lines": [],
            **fields}))

    def write_marker(self, state: str = "preflight") -> None:
        U.put(self.updates_folder / "in-progress.json", json.dumps({"schema": 1, "state": state}), 0o600)

    def at(self, state: str, **fields) -> None:
        self.write_marker(state)
        self.write_status(state, **fields)

    def finish(self, state: str, message: str = "It is over.", **fields) -> None:
        self.write_status(state, message=message, finished_at=release.format_time(self.now()), **fields)
        with contextlib.suppress(FileNotFoundError):
            (self.updates_folder / "in-progress.json").unlink()


SIGNERS = release.SIGNER_IDENTITY + (       # a key nobody has the other half of; fetch() does not look at signatures
    " ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI" + "A" * 43 + "\n")


class Case(unittest.IsolatedAsyncioTestCase):
    auth_mode = "none"

    async def asyncSetUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="update-api-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        web = self.tmp / "web"
        web.mkdir()
        (web / "index.html").write_text("<!doctype html><title>APP</title>")
        (self.tmp / "token").write_text(TOKEN + "\n")
        for name in ("LOOK_SECONDS", "IDLE_SECONDS"):       # the tests look themselves, with tick()
            slow = mock.patch.object(api_update, name, 3600.0)
            slow.start()
            self.addCleanup(slow.stop)
        self.world = World(self.tmp / "machine", SIGNERS)
        self.client = None
        self.addAsyncCleanup(self.stop)

    async def boot(self, runtime=FakeRuntime):
        app = create_app(data_dir=self.tmp / "data", web_dir=self.tmp / "web", novnc_dir=self.tmp / "web", fake=True,
                         runtime_factory=runtime, setup_token_file=self.tmp / "token", auth_mode=self.auth_mode)
        self.app, self.ctx = app, app["ctx"]
        self.runtime, self.updates = self.ctx.runtime, self.ctx.updates
        self.world.connect(self.ctx)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def stop(self):
        if self.client is not None:
            await self.client.close()
            self.client = None

    async def restart(self):
        await self.stop()
        await self.boot()

    async def call(self, method, path, body=None, expect=200, headers=None):
        answer = await self.client.request(method, path, json=body, headers=H if headers is None else headers)
        text = await answer.text()
        self.assertEqual(answer.status, expect, "%s %s: %s" % (method, path, text[:300]))
        self.headers = answer.headers
        return json.loads(text) if text else None

    async def check(self, expect=200):
        self.world.ticks += 11
        data = await self.call("POST", "/api/update/check", expect=expect)
        return data.get("last_check") or data["error"]

    async def apply(self, tag="v0.3.0", expect=202, **body):
        data = await self.call("POST", "/api/update/apply", {"tag": tag, "confirm": True, **body}, expect=expect)
        return data.get("status") or data["error"]

    async def status(self):
        return await self.call("GET", "/api/update/status")

    async def tick(self, seconds=0.0):
        self.world.ticks += seconds
        await self.updates.tick()

    def audit(self, prefix="update."):
        entries = [(entry["action"], entry["detail"]) for entry in reversed(self.ctx.audit.entries())]
        return [(action, json.loads(detail or "null")) for action, detail in entries if action.startswith(prefix)]

    def actions(self):
        return [action for action, _ in self.audit()]

    async def no_hold(self):
        self.assertEqual(self.updates.hold(), "")


class InfoTests(Case):
    async def test_what_is_installed(self):
        await self.boot()
        data = await self.call("GET", "/api/update")
        self.assertEqual(data["installed"], {
            "version": "0.2.0", "commit": "a" * 40, "source": "source", "installed_at": "2027-01-10T08:00:00Z",
            "released_at": None, "platform": "lima", "launcher": {"kind": "mac", "version": "0.2.0"}})
        self.assertEqual(data["policy"], {"allowed": True, "reason": "", "locked": False, "can_switch": True})
        self.assertIsNone(data["last_check"])
        self.assertIsNone(data["launcher"])
        self.assertEqual(data["running"], [])
        self.assertEqual((data["status"]["state"], data["status"]["active"]), ("none", False))
        self.assertEqual(self.world.fetched, 0)     # opening the page asks nobody

    async def test_without_a_record(self):
        (self.world.root / "opt/cybertron/VERSION.json").write_text("{damaged")
        await self.boot()
        installed = (await self.call("GET", "/api/update"))["installed"]
        self.assertEqual(installed["version"], api_update.__version__)
        self.assertEqual((installed["commit"], installed["launcher"]), (None, None))

    async def test_web_upgrades_are_off_until_root_allows_them(self):
        self.world.policy("")
        await self.boot()
        policy = (await self.call("GET", "/api/update"))["policy"]
        off = {"allowed": False, "reason": api_update.SWITCHED_OFF, "locked": False, "can_switch": True}
        self.assertEqual(policy, off)
        self.world.policy("off")
        self.world.ticks += 5
        self.assertEqual((await self.call("GET", "/api/update"))["policy"], off)
        os.unlink(self.world.root / "usr/local/lib/cybertron-update/current")
        self.world.ticks += 5
        policy = (await self.call("GET", "/api/update"))["policy"]
        self.assertEqual((policy["allowed"], policy["can_switch"]), (False, False))
        self.assertIn("The updater is not installed", policy["reason"])

    async def test_root_is_not_asked_for_every_page(self):
        await self.boot()
        await asyncio.gather(*(self.call("GET", "/api/update") for _ in range(5)))
        self.world.ticks += 4
        await self.call("GET", "/api/update")
        self.assertEqual(self.world.calls, [("update-policy",)])
        self.world.ticks += 1
        await self.call("GET", "/api/update")
        self.assertEqual(self.world.calls, [("update-policy",)] * 2)
        await self.check()
        await self.call("GET", "/api/update")           # "allowed" is remembered now
        self.world.policy("off")
        self.assertEqual(await self.apply(expect=403), api_update.SWITCHED_OFF)
        self.assertEqual(self.world.commands(), [])
        self.assertFalse((await self.call("GET", "/api/update"))["policy"]["allowed"])     # and the page knows it too

    async def test_a_slow_answer_counts_from_when_it_is_there(self):
        await self.boot()
        real = self.world.run

        async def run(cmd, args, stdin):
            self.world.ticks += 15
            return await real(cmd, args, stdin)

        self.world.run = run
        await self.call("GET", "/api/update")
        self.world.ticks += 4
        await self.call("GET", "/api/update")
        self.assertEqual(self.world.calls, [("update-policy",)])

    def switch_file(self):
        path = self.world.root / "etc/cybertron/web-updates"
        return path.read_text() if path.exists() else None

    async def test_the_switch(self):
        self.world.policy("")
        await self.boot()
        self.assertFalse((await self.call("GET", "/api/update"))["policy"]["allowed"])
        for body in ({}, {"on": "yes", "confirm": True}, {"on": True}, {"on": True, "confirm": "yes"}):
            await self.call("POST", "/api/update/web", body, expect=400)
        self.assertIsNone(self.switch_file())
        policy = (await self.call("POST", "/api/update/web", {"on": True, "confirm": True}))["policy"]
        self.assertEqual(policy, {"allowed": True, "reason": "", "locked": False, "can_switch": True})
        self.assertEqual(self.switch_file(), "on\n")
        self.assertIs((await self.status())["web_upgrades"], True)      # without waiting for the 5 seconds
        policy = (await self.call("POST", "/api/update/web", {"on": False}))["policy"]
        self.assertEqual((policy["allowed"], self.switch_file()), (False, "off\n"))
        self.assertIs((await self.status())["web_upgrades"], False)
        self.assertEqual(self.actions(), ["update.web_on", "update.web_off"])

    async def test_the_switch_and_an_upgrade(self):
        await self.boot()
        self.world.at("installing")
        self.assertEqual((await self.call("POST", "/api/update/web", {"on": True, "confirm": True}, expect=409))["error"], RUNNING)
        self.assertFalse((await self.call("POST", "/api/update/web", {"on": False}))["policy"]["allowed"])
        self.assertEqual(self.switch_file(), "off\n")

    async def test_the_lock(self):
        await self.boot()
        self.assertEqual((await self.call("GET", "/api/features"))["locks"], {"web-updates": False, "gpu": False, "sudo": False})
        await self.call("GET", "/api/update")
        self.world.gridctl.dispatch("feature-lock", ["web-updates", "on"])
        self.world.ticks += 5
        policy = (await self.call("GET", "/api/update"))["policy"]
        self.assertEqual(policy, {"allowed": False, "reason": api_update.LOCKED, "locked": True, "can_switch": False})
        answer = await self.call("POST", "/api/update/web", {"on": True, "confirm": True}, expect=403)
        self.assertEqual(answer["error"], api_update.LOCKED)
        self.world.gridctl.dispatch("feature-lock", ["web-updates", "off"])
        self.world.ticks += 5
        self.assertTrue((await self.call("GET", "/api/update"))["policy"]["allowed"])
        self.assertEqual(self.audit(), [("update.lock_seen", {"value": "on"}), ("update.lock_seen", {"value": "off"})])

    async def test_a_change_on_the_command_line_is_logged_once(self):
        await self.boot()
        await self.call("GET", "/api/update")       # the first look is no change
        self.world.gridctl.dispatch("update-web", ["off"])
        for _ in range(2):
            self.world.ticks += 5
            await self.call("GET", "/api/update")
        self.assertEqual(self.audit(), [("update.web_seen", {"value": "off"})])

    async def test_the_name_of_the_machine_does_not_open_the_switch(self):
        await self.boot()
        self.ctx.host_policy.names.add("gridbox.local")
        self.ctx.host_policy.exact.add("grid.example.com")
        on = {"on": True, "confirm": True}
        await self.call("GET", "/api/update", headers={**H, "Host": "gridbox.local:7717"})      # as before
        await self.call("POST", "/api/update/web", on, expect=403, headers={**H, "Host": "gridbox.local:7717"})
        await self.call("POST", "/api/update/web", {"on": False}, headers={**H, "Host": "gridbox.local:7717"})
        for host in ("localhost:7717", "127.0.0.1:7717", "[::1]:7717", "grid.example.com"):
            await self.call("POST", "/api/update/web", on, headers={**H, "Host": host})
        self.updates.platform = lambda: "linux"     # the grid is its own machine, and people reach it by its name
        await self.call("POST", "/api/update/web", on, headers={**H, "Host": "gridbox.local:7717"})

    async def test_a_gridctl_that_does_not_answer(self):
        self.world.refuse["update-policy"] = "sudo: a password is required"
        await self.boot()
        policy = (await self.call("GET", "/api/update"))["policy"]
        self.assertFalse(policy["allowed"])
        self.assertIn("Sudo: a password is required.", policy["reason"])
        self.assertNotIn("gridctl", policy["reason"])

    async def launcher(self, platform="lima", **record):
        self.world.install("0.2.0", **record)
        self.updates.platform = lambda: platform
        return (await self.call("GET", "/api/update"))["launcher"]

    async def test_the_launcher_on_the_host(self):
        await self.boot()
        self.assertIsNone(await self.launcher())                # nothing is known about what is needed
        self.world.offer(launcher_min={"mac": "0.3.0", "windows": "0.2.5"})
        await self.check()
        self.assertEqual(await self.launcher(), {"kind": "mac", "version": "0.2.0", "wanted": "0.3.0",
                                                 "command": "bash mac/cybertron upgrade --fast"})
        self.assertIsNone(await self.launcher(launcher={"kind": "mac", "version": "0.3.0"}))
        note = await self.launcher("wsl", launcher={"kind": "windows", "version": "0.2.0"})
        self.assertEqual((note["kind"], note["wanted"]), ("windows", "0.2.5"))
        self.assertIn(r".\windows\Install-Cybertron.ps1", note["command"])
        self.assertIsNone(await self.launcher("wsl", launcher={"kind": "windows", "version": "0.2.5"}))
        self.assertIsNone(await self.launcher("linux", launcher=None))      # there is none
        for unknown in (None, {"kind": "windows", "version": "0.9.0"}, {"kind": "mac"}, "mac"):
            self.assertEqual((await self.launcher(launcher=unknown))["version"], None, unknown)
        await self.restart()                                    # what was seen is kept
        self.assertEqual((await self.launcher())["wanted"], "0.3.0")


class CheckTests(Case):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.boot()

    async def test_a_new_version(self):
        found = await self.check()
        self.assertEqual(found, {
            "at": "2027-02-01T12:00:11Z", "outcome": "available", "message": "Cybertron 0.3.0 is available.",
            "tag": "v0.3.0", "version": "0.3.0", "notes": "What is new\n\n- this\n",
            "released_at": "2027-01-20T00:00:00Z", "expires_at": "2027-06-30T00:00:00Z"})
        self.assertEqual((await self.call("GET", "/api/update"))["last_check"], found)
        self.assertEqual(self.audit(), [("update.check", {"outcome": "available", "tag": "v0.3.0"})])

    async def test_answers_without_an_upgrade(self):
        long_ago = {"released_at": "2026-06-01T00:00:00Z", "expires_at": "2026-12-01T00:00:00Z"}
        for changes, outcome, words in (
                ({"version": "0.2.0", "min_from": "0.1.0"}, "current", "already installed"),
                ({"version": "0.1.0", "min_from": "0.1.0", "min_updater": "0.1.0",
                  "launcher_min": {"mac": "0.1.0", "windows": "0.1.0"}}, "older", "is newer than the newest release"),
                ({"manual": True, "manual_reason": "The disk layout changes."}, "manual", "The disk layout changes."),
                ({"layout": 3}, "manual", "another layout"),
                ({"min_from": "0.2.5"}, "manual", "Upgrade by hand"),
                ({"min_updater": "0.3.0"}, "manual", "needs updater 0.3.0"),
                (long_ago, "expired", "expired on 2026-12-01"),
                ({"released_at": "2027-03-01T00:00:00Z"}, "future", "Check the clock of the grid machine.")):
            with self.subTest(outcome=outcome, changes=changes):
                self.ctx.db.set_setting("update_seen", None)
                self.world.offer(**changes)
                found = await self.check()
                self.assertEqual(found["outcome"], outcome)
                self.assertIn(words, found["message"])
                self.assertTrue(found["released_at"] and found["expires_at"])
                self.assertEqual(await self.apply(expect=409), api_update.NOT_OFFERED)
        self.assertEqual(self.world.commands(), [])

    async def test_there_is_no_release_yet(self):
        self.world.problem = release.ReleaseError("none", "There is no release yet.")
        found = await self.check()
        self.assertEqual((found["outcome"], found["message"]), ("none", "There is no release yet."))
        self.assertNotIn("version", found)

    async def test_an_older_release_than_before(self):
        self.world.offer("0.4.0")
        await self.check()
        await self.restart()
        self.world.offer("0.3.0")
        found = await self.check()
        self.assertEqual((found["outcome"], found["message"]),
                         ("replay", "GitHub now offers v0.3.0, but this grid has already seen v0.4.0."))

    async def test_the_clock_was_set_back(self):
        self.world.offer("0.3.0", released_at="2027-01-31T00:00:00Z", expires_at="2027-07-30T00:00:00Z")
        await self.check()
        self.world.clock = datetime(2026, 6, 1, tzinfo=timezone.utc)
        self.world.offer("0.3.0", released_at="2026-06-01T00:00:00Z", expires_at="2026-12-01T00:00:00Z")
        self.assertEqual((await self.check())["outcome"], "expired")

    async def test_a_release_that_is_not_accepted_is_not_remembered(self):
        self.world.offer("0.9.0", released_at="2027-03-01T00:00:00Z")
        await self.check()
        self.assertIsNone(self.ctx.db.get_setting("update_seen"))

    async def test_github_does_not_answer(self):
        for code in ("network", "timeout", "certificate", "redirect", "missing", "too_large", "no_tool"):
            self.world.problem = release.ReleaseError(code, "No answer (%s)." % code)
            self.assertEqual(await self.check(expect=502), "No answer (%s)." % code)
            last = (await self.call("GET", "/api/update"))["last_check"]
            self.assertEqual((last["outcome"], last["message"]), ("error", "No answer (%s)." % code))

    async def test_a_damaged_description_is_explained(self):
        """What the parser says about it are notes for whoever wrote the release. They are in the log."""
        for changes, detail in (({"layout": 0}, "layout is out of range"), ({"min_from": "1.2"}, "is not a version number like 1.2.3")):
            self.world.offer(**changes)
            with self.assertLogs("cybertron.update", "WARNING") as logged:
                self.assertEqual(await self.check(expect=409), "The description of the newest release cannot be used.")
            self.assertIn(detail, "\n".join(logged.output))

    async def test_what_went_wrong_technically_is_only_in_the_log(self):
        """The page and the audit log get a sentence for everybody."""
        sentence = "The update server could not be reached. Check the internet connection and try again."

        def without_the_internet(identity, signers):        # the code that really asks GitHub, up to the connection
            with mock.patch.object(release, "_dial", side_effect=ConnectionRefusedError(111, "Connection refused")):
                return release.fetch_latest(identity, signers)

        with mock.patch.object(self.updates, "fetch", without_the_internet), self.assertLogs("cybertron.update", "WARNING") as logged:
            self.assertEqual(await self.check(expect=502), sentence)
        self.assertEqual(len(logged.output), 1)
        self.assertIn(sentence + " [ConnectionRefusedError: [Errno 111] Connection refused]", logged.output[0])
        info = await self.call("GET", "/api/update")
        self.assertEqual((info["last_check"]["outcome"], info["last_check"]["message"]), ("error", sentence))
        self.assertNotRegex(json.dumps([info, self.audit()]), "ConnectionRefused|Errno")

    async def test_a_failed_check_withdraws_the_offer(self):
        await self.check()
        self.world.problem = release.ReleaseError("network", "It could not be reached.")
        await self.check(expect=502)
        self.assertEqual(await self.apply(expect=409), api_update.NOT_OFFERED)

    async def test_an_unexpected_error(self):
        await self.check()
        with mock.patch.object(self.updates, "fetch", side_effect=ZeroDivisionError), self.assertLogs("cybertron.app"):
            self.assertEqual(await self.check(expect=500), "Internal server error")
        self.assertIsNone((await self.call("GET", "/api/update"))["last_check"])
        self.assertEqual(await self.apply(expect=409), api_update.NOT_OFFERED)
        self.assertEqual((await self.check())["outcome"], "available")      # it can be tried again

    async def test_without_a_key_nobody_is_asked(self):
        signers = self.world.root / "usr/local/lib/cybertron-update/0.2.0/release-signers"
        for prepare in (lambda: U.put(signers, "# none\n"), signers.unlink):
            prepare()
            found = await self.check()
            self.assertEqual(found["outcome"], "no_key")
            self.assertIn("No release key is installed", found["message"])
        self.assertEqual(self.world.fetched, 0)

    async def test_damaged_files_of_this_installation(self):
        U.put(self.world.root / "usr/local/lib/cybertron-update/0.2.0/release-signers", "nonsense\n")
        self.assertIn("release keys", await self.check(expect=409))
        identity = self.world.root / "opt/cybertron/vm/release.json"
        for prepare, detail in ((lambda: U.put(identity, "{"), "JSONDecodeError: "), (identity.unlink, "FileNotFoundError: "),
                                (lambda: U.put(identity, '{"schema": 9}'), "vm/release.json has an unknown format")):
            prepare()
            with self.assertLogs("cybertron.update", "WARNING") as logged:
                self.assertEqual(await self.check(expect=409), "This installation does not say where its releases come from. "
                                                               "Upgrade by hand.")
            self.assertIn(detail, logged.output[0])
        self.assertEqual(self.world.fetched, 0)

    async def test_not_too_often(self):
        await self.check()
        self.assertIn("Try again in 10 seconds", (await self.call("POST", "/api/update/check", expect=429))["error"])
        self.assertEqual(self.headers["Retry-After"], "10")
        self.world.ticks += 9.5
        self.assertIn("Try again in 1 second.", (await self.call("POST", "/api/update/check", expect=429))["error"])
        self.assertEqual(self.world.fetched, 1)
        self.world.ticks += 1
        await self.call("POST", "/api/update/check")

    async def test_not_two_at_a_time(self):
        import threading
        go = threading.Event()
        self.addCleanup(go.set)
        fetch = self.updates.fetch
        self.updates.fetch = lambda *arguments: (go.wait(10), fetch(*arguments))[1]
        first = asyncio.ensure_future(self.check())
        await S.wait_until(lambda: self.updates._checking)
        self.assertEqual(await self.check(expect=409), "A check is already running.")
        go.set()
        self.assertEqual((await first)["outcome"], "available")

    async def test_the_simulation_contacts_nobody(self):
        updates = api_update.Updates(types.SimpleNamespace(fake=True))
        with self.assertRaises(release.ReleaseError) as caught:
            updates.fetch(IDENTITY, ())
        self.assertEqual(caught.exception.code, "network")
        self.assertIs(api_update.Updates(types.SimpleNamespace(fake=False)).fetch, release.fetch_latest)


@needs_ssh_keygen
class SignatureTests(Case):
    """With a real signature, made by a key that exists only for this test."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.key = Key(self.tmp)
        self.signers = self.world.root / "usr/local/lib/cybertron-update/0.2.0/release-signers"
        U.put(self.signers, self.key.line)
        self.world.sign = self.key.sign
        self.world.offer("0.7.5", notes="Do not show this.")
        await self.boot()

    async def test_a_good_one(self):
        self.assertEqual((await self.check())["version"], "0.7.5")

    async def refused(self):
        error = await self.check(expect=409)
        last = (await self.call("GET", "/api/update"))["last_check"]
        self.assertEqual((last["outcome"], last["message"]), ("error", error))
        # nothing of what was not verified is shown, not even a version
        text = json.dumps([last, error, self.audit()])
        self.assertNotIn("0.7.5", text)
        self.assertNotIn("Do not show this", text)
        self.assertEqual(await self.apply("v0.7.5", expect=409), api_update.NOT_OFFERED)
        return error

    async def test_changed_after_it_was_signed(self):
        self.world.sign = lambda raw: self.key.sign(raw + b" ")
        self.assertIn("not valid", await self.refused())

    async def test_another_key(self):
        self.world.sign = Key(self.tmp, "other").sign
        self.assertIn("may be a forgery", await self.refused())

    async def test_of_another_repository_or_edition(self):
        self.world.manifest["repo"] = "somebody/else"
        await self.refused()
        self.world.offer("0.7.5", edition="windows", notes="Do not show this.")
        self.world.manifest["tarball"]["name"] = "cybertron-windows-v0.7.5.tar.gz"
        self.assertIn("the mac edition is installed", await self.refused())


class GateTests(Case):
    """Who may start an upgrade, and what has to be in the request."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.boot()
        await self.check()
        self.world.calls.clear()

    def untouched(self):
        self.assertEqual(self.world.commands(), [])
        self.assertEqual(self.updates.hold(), "")
        self.assertNotIn("update.apply", self.actions())

    async def test_it_has_to_be_confirmed(self):
        for body in ({}, {"confirm": False}, {"confirm": "true"}, {"confirm": 1}):
            data = await self.call("POST", "/api/update/apply", {"tag": "v0.3.0", **body}, expect=400)
            self.assertEqual(data["error"], "An upgrade has to be confirmed.")
        self.untouched()

    async def test_arguments(self):
        for tag in (None, 3, "", "0.3.0", "v0.3", "v0.3.0 ", "v0.3.0\n", "--help", "v٣.0.0", "v0.3.0-rc1", "latest"):
            self.assertIn("tag must be", await self.apply(tag, expect=400))
        for running in (None, "", "force", 1, ["wait"]):
            self.assertIn("running must be", await self.apply(running=running, expect=400))
        self.untouched()

    async def test_only_the_release_that_was_checked(self):
        for tag in ("v0.2.9", "v0.4.0"):
            self.assertEqual(await self.apply(tag, expect=409), api_update.NOT_OFFERED)
        await self.restart()                    # a check is not remembered
        self.assertEqual(await self.apply(expect=409), api_update.NOT_OFFERED)
        self.untouched()

    async def test_policy(self):
        for value in ("", "off", "ON please"):
            self.world.policy(value)
            self.assertEqual(await self.apply(expect=403), api_update.SWITCHED_OFF)
        self.untouched()

    async def test_other_sites(self):
        for route in ("check", "apply", "cancel"):
            path = "/api/update/" + route
            await self.call("POST", path, {}, expect=403, headers={})
            await self.call("POST", path, {}, expect=403, headers={**H, "Origin": "http://elsewhere.example"})
            await self.call("POST", path, {}, expect=403, headers={**H, "Sec-Fetch-Site": "cross-site"})
        for path in ("/api/update", "/api/update/status"):
            await self.call("GET", path, expect=403, headers={"Origin": "http://elsewhere.example"})
        with self.assertLogs("cybertron.host", "WARNING"):
            answer = await self.client.get("/api/update", headers={"Host": "elsewhere.example"})
        self.assertEqual(answer.status, 421)
        self.untouched()


class LoginTests(Case):
    auth_mode = "password"

    async def test_a_session_is_needed(self):
        await self.boot()
        for method, path in (("GET", "/api/update"), ("GET", "/api/update/status"), ("POST", "/api/update/check"),
                             ("POST", "/api/update/apply"), ("POST", "/api/update/cancel")):
            await self.call(method, path, {} if method == "POST" else None, expect=401)
        self.assertEqual((self.world.fetched, self.world.calls), (0, []))
        await self.call("POST", "/api/setup", {"token": TOKEN, "password": PASSWORD})
        await self.check()
        self.assertEqual((await self.apply())["state"], "starting")

    async def test_the_freeze(self):
        await self.boot()
        self.world.at("installing")
        # first setup would be lost with a rollback
        self.assertEqual((await self.call("POST", "/api/setup", {"token": TOKEN, "password": PASSWORD}, expect=409))["error"], RUNNING)
        self.world.finish("done")
        await self.call("POST", "/api/setup", {"token": TOKEN, "password": PASSWORD})
        self.world.at("installing")
        await self.call("POST", "/api/ticket", {"path": "/api/events"})
        await self.call("POST", "/api/logout")
        self.assertEqual((await self.call("POST", "/api/providers", {}, expect=401))["error"], "Not authenticated")
        await self.call("POST", "/api/login", {"password": PASSWORD})
        self.assertEqual((await self.call("POST", "/api/providers", {}, expect=409))["error"], RUNNING)
        self.assertEqual((await self.call("POST", "/api/password", {}, expect=409))["error"], RUNNING)

    async def test_the_freeze_begins_while_a_password_is_checked(self):
        """That takes a moment on purpose, so these two ask once more right before they write."""
        await self.boot()
        auth = self.ctx.auth
        token, password = auth.check_setup_token, auth.check_password

        def check_token(value):
            self.world.at("backing_up")
            return token(value)

        async def check_password(value):
            self.world.at("backing_up")
            return await password(value)

        first = {"token": TOKEN, "password": PASSWORD}
        with mock.patch.object(auth, "check_setup_token", check_token):
            self.assertEqual((await self.call("POST", "/api/setup", first, expect=409))["error"], RUNNING)
        self.world.finish("failed")
        self.assertTrue(auth.setup_required)
        await self.call("POST", "/api/setup", first)
        stored = self.ctx.db.get_setting("admin_pw")
        change = {"current": PASSWORD, "password": PASSWORD + "-2"}
        with mock.patch.object(auth, "check_password", check_password):
            self.assertEqual((await self.call("POST", "/api/password", change, expect=409))["error"], RUNNING)
        self.assertEqual(self.ctx.db.get_setting("admin_pw"), stored)
        self.world.finish("failed")
        await self.call("POST", "/api/password", change)


class ApplyTests(Case):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.boot()
        await self.check()
        self.world.calls.clear()

    async def test_an_idle_grid(self):
        status = await self.apply()
        self.assertEqual(self.world.commands(), ["update-apply v0.3.0"])
        self.assertEqual((status["state"], status["active"], status["tag"]), ("starting", True, "v0.3.0"))
        self.assertEqual(self.updates.hold(), RUNNING)
        self.assertEqual(self.audit()[-1], ("update.apply", {"tag": "v0.3.0", "from_version": "0.2.0"}))
        self.assertEqual(await self.apply(expect=409), "An upgrade is already running.")
        self.assertEqual(await self.check(expect=409), "An upgrade is already under way.")
        self.assertIn("already started", (await self.call("POST", "/api/update/cancel", expect=409))["error"])
        self.world.at("preflight")
        await self.tick()
        self.assertEqual((await self.status())["state"], "preflight")
        self.world.finish("failed", "The disk is full.")
        await self.tick()
        status = await self.status()
        self.assertEqual((status["state"], status["active"], status["message"]), ("failed", False, "The disk is full."))
        await self.no_hold()
        self.assertEqual(self.runtime.calls[-1], ("start_queued",))
        await self.apply()                      # it is still the release that was checked

    async def test_programs_are_working(self):
        self.runtime.busy = BUSY
        for body in ({}, {"running": "refuse"}):
            self.assertIn("Programs are working: Scout.", await self.apply(expect=409, **body))
        self.assertEqual(self.world.commands(), [])
        await self.no_hold()
        self.assertNotIn("update.apply", self.actions())
        self.assertEqual((await self.call("GET", "/api/update"))["running"], BUSY)

    async def test_waiting_for_them(self):
        self.runtime.busy = BUSY
        status = await self.apply(running="wait")
        self.assertEqual(self.world.commands(), ["update-wait v0.3.0"])
        self.assertEqual((status["state"], status["active"], status["running"]), ("waiting", True, BUSY))
        self.assertEqual((status["deadline"], status["resumed"], status["starts_in"]), ("2027-02-01T14:00:11Z", False, 0))
        self.assertEqual(self.updates.hold(), api_update.UPGRADE_WAITING)
        self.assertEqual(self.audit()[-1][1]["programs"], ["Scout"])
        self.assertEqual(await self.apply(expect=409), "An upgrade is already waiting.")
        await self.tick()
        self.assertEqual(self.world.commands(), ["update-wait v0.3.0"])
        self.runtime.busy = []
        await self.tick()
        self.assertEqual(self.world.commands(), ["update-wait v0.3.0", "update-apply v0.3.0"])
        self.assertEqual(((await self.status())["state"], self.updates.hold()), ("starting", RUNNING))
        await self.tick()
        self.assertEqual(len(self.world.commands()), 2)     # once
        self.world.at("preflight")
        await self.tick()
        self.assertEqual((await self.status())["state"], "preflight")

    async def test_stopping_them(self):
        self.runtime.busy = BUSY

        async def stop(program_id):
            self.runtime.calls.append(("stop", program_id))
            self.assertTrue(self.updates.hold())        # nothing can start in its place
            self.runtime.busy = []

        self.runtime.stop = stop
        self.assertEqual((await self.apply(running="stop"))["state"], "starting")
        self.assertIn(("stop", 1), self.runtime.calls)
        self.assertEqual(self.world.commands(), ["update-apply v0.3.0"])

    async def test_one_that_does_not_stop_in_time(self):
        self.runtime.busy = BUSY
        self.assertEqual((await self.apply(running="stop"))["state"], "waiting")
        self.runtime.busy = []
        await self.tick()
        self.assertEqual(self.world.commands()[-1], "update-apply v0.3.0")

    async def test_gridctl_refuses(self):
        for busy, command in (([], "update-apply"), (BUSY, "update-wait")):
            self.runtime.busy = busy
            self.world.refuse = {command: "the disk is full"}
            self.assertEqual(await self.apply(running="wait", expect=502), "The upgrade could not be started. The disk is full.")
            await self.no_hold()
            self.assertEqual(self.runtime.calls[-1], ("start_queued",))
            self.assertEqual((await self.status())["active"], False)
            self.assertEqual(self.audit()[-1], ("update.result", {
                "tag": "v0.3.0", "state": "failed", "message": "The upgrade could not be started. The disk is full."}))

    async def test_gridctl_refuses_when_nobody_waits_for_the_answer_any_more(self):
        """It was slow, and the browser gave up. Until then the page showed that the upgrade starts; now it has to
        say why it did not, and not how an earlier one ended."""
        self.world.finish("done", "From the last time.")
        await self.tick()
        slow, real = asyncio.Event(), self.world.run

        async def run(cmd, args, stdin):
            if cmd == "update-apply":
                await slow.wait()
            return await real(cmd, args, stdin)

        self.world.run, self.world.refuse = run, {"update-apply": "the disk is full"}
        asked = asyncio.ensure_future(self.updates.apply("v0.3.0", "refuse"))
        while (await self.status())["state"] != "starting":
            await asyncio.sleep(0.01)
        self.world.ticks += 1
        slow.set()
        with self.assertRaises(ApiError):
            await asked
        for _ in range(2):
            status = await self.status()
            self.assertEqual((status["state"], status["active"], status["tag"], status["message"]), (
                "failed", False, "v0.3.0", "The upgrade could not be started. The disk is full."))
            self.assertNotIn("command", status)         # the log of the updater says nothing about this
            await self.tick()
        self.world.refuse = {}
        self.assertEqual((await self.apply())["state"], "starting")

    async def test_gridctl_gives_up_too_early(self):
        """It was ended after its time limit, but root went on: what the updater says counts."""
        for end in (False, True):       # the page looks while the updater works, or only after it
            self.world.refuse = {"update-apply": "timed out"}
            await self.apply(expect=502)
            self.world.ticks += 1
            self.world.at("preflight")
            if not end:
                self.assertEqual((await self.status())["state"], "preflight")
            self.world.finish("failed", "There is not enough space.")
            self.assertEqual((await self.status())["message"], "There is not enough space.")

    async def test_cancelling(self):
        self.assertEqual((await self.call("POST", "/api/update/cancel", expect=409))["error"], "No upgrade is waiting.")
        self.runtime.busy = BUSY
        await self.apply(running="wait")
        status = (await self.call("POST", "/api/update/cancel"))["status"]
        self.assertEqual((status["state"], status["active"], status["message"]), ("cancelled", False, ""))
        await self.no_hold()
        self.assertEqual(self.runtime.calls[-1], ("start_queued",))
        self.assertEqual(self.audit()[-1], ("update.cancel", {"tag": "v0.3.0"}))
        self.runtime.busy = []
        await self.tick(3600)
        self.assertEqual(self.world.commands(), ["update-wait v0.3.0", "update-cancel"])

    async def test_cancelling_too_late(self):
        self.runtime.busy = BUSY
        await self.apply(running="wait")
        self.world.write_marker()               # somebody started it on the command line
        self.assertIn("already started", (await self.call("POST", "/api/update/cancel", expect=409))["error"])
        self.assertEqual(self.updates.hold(), RUNNING)

    async def test_a_cancellation_that_fails(self):
        self.runtime.busy = BUSY
        await self.apply(running="wait")
        self.world.refuse["update-cancel"] = "the disk is full"
        self.assertEqual((await self.call("POST", "/api/update/cancel", expect=502))["error"],
                         "The upgrade could not be cancelled. The disk is full.")
        self.assertEqual((await self.status())["state"], "waiting")

    async def test_an_updater_that_gives_no_sign(self):
        before = self.runtime.calls.count(("start_queued",))
        await self.apply()
        await self.tick(59)
        status = await self.status()
        self.assertEqual((status["state"], "command" in status), ("starting", False))
        self.world.units = True                 # it is at work, only slowly
        await self.tick(2)
        status = await self.status()
        self.assertEqual((status["state"], status["command"]), ("starting", api_update.LOG_COMMAND))
        self.assertEqual(self.updates.hold(), RUNNING)
        self.world.units = False
        await self.tick()
        status = await self.status()
        self.assertEqual((status["state"], status["active"], status["tag"]), ("failed", False, "v0.3.0"))
        self.assertEqual((status["message"], status["command"]), (
            "The upgrade did not start: the updater gave no sign of life.", api_update.LOG_COMMAND))
        await self.no_hold()
        self.assertEqual(self.runtime.calls.count(("start_queued",)), before + 1)
        self.assertEqual(self.audit()[-1][0], "update.result")
        self.assertEqual((await self.apply())["state"], "starting")     # once more

    async def test_an_upgrade_that_ends_between_two_looks(self):
        self.world.finish("failed", "From the last time.")
        await self.tick()
        await self.apply()
        await self.tick()
        self.assertEqual((await self.status())["state"], "starting")    # the result from before is not its result
        self.world.ticks += 1
        self.world.finish("failed", "There is not enough space.", started_at="2027-02-01T12:00:13Z")
        await self.tick()
        self.assertEqual((await self.status())["message"], "There is not enough space.")
        await self.no_hold()

    async def no_sign(self):
        await self.apply()
        await self.tick(61)
        self.assertIn("did not start", (await self.status())["message"])

    async def test_what_the_command_line_does_after_that(self):
        """The page shows it, and not what happened before."""
        self.world.finish("failed", "From the last time.")
        await self.tick()
        await self.no_sign()
        self.world.ticks += 60
        self.world.finish("failed", "There is not enough space.", started_at="2027-02-01T12:05:00Z")
        status = await self.status()
        self.assertEqual((status["message"], "command" in status), ("There is not enough space.", False))
        await self.no_sign()
        self.runtime.busy = BUSY
        self.world.gridctl.cmd_update_wait("v0.3.0")
        for _ in range(2):                      # before the server has noticed it, and after that
            status = await self.status()
            self.assertEqual((status["state"], status["active"]), ("waiting", True))
            await self.tick()

    async def test_an_upgrade_that_began_in_the_same_moment(self):
        """On the command line: gridctl refuses this one, and the page shows the other one."""
        real = self.world.run

        async def run(cmd, args, stdin):
            if cmd == "update-apply":
                self.world.at("preflight")
            return await real(cmd, args, stdin)

        self.world.run = run
        self.assertIn("The upgrade could not be started.", await self.apply(expect=409))
        self.assertEqual(((await self.status())["state"], self.updates.hold()), ("preflight", RUNNING))

    async def test_what_root_does_while_it_is_asked_whether_this_is_allowed(self):
        """That takes a moment. What was asked for on the command line stays, and no program is stopped."""
        self.runtime.busy = BUSY
        real = self.world.run
        for act, error in ((lambda: self.world.gridctl.cmd_update_wait("v0.3.0"), "An upgrade is already waiting."),
                           (lambda: self.world.at("preflight"), "An upgrade is already running.")):
            async def run(cmd, args, stdin, act=act):
                if cmd == "update-policy":
                    act()
                return await real(cmd, args, stdin)

            self.world.run = run
            self.assertEqual(await self.apply(running="stop", expect=409), error)
            self.world.run = real
            self.assertTrue((await self.status())["active"])
            if self.updates.hold() == api_update.UPGRADE_WAITING:
                self.world.gridctl.cmd_update_cancel()
        self.assertEqual(self.world.commands(), [])
        self.assertNotIn("stop", [call[0] for call in self.runtime.calls])


class WaitTests(Case):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.boot()
        await self.check()
        self.runtime.busy = BUSY
        await self.apply(running="wait")
        self.world.calls.clear()

    async def test_the_deadline(self):
        await self.tick(2 * 3600 - 1)
        self.assertEqual((await self.status())["state"], "waiting")
        await self.tick(1)
        self.assertEqual(self.world.status()["state"], "waiting")       # decided, and told to gridctl in the next look
        self.assertEqual((await self.status())["state"], "cancelled")
        await self.no_hold()
        await self.tick()
        self.assertEqual(self.world.commands(), ["update-cancel"])
        status = await self.status()
        self.assertEqual((status["state"], status["message"]), ("cancelled", "The programs did not finish in time."))
        self.assertEqual(self.audit()[-1], ("update.wait_cancelled", {
            "tag": "v0.3.0", "reason": "The programs did not finish in time."}))
        await self.restart()
        self.assertEqual((await self.status())["message"], "The programs did not finish in time.")

    async def test_it_was_switched_off_in_the_meantime(self):
        self.world.policy("off")
        self.runtime.busy = []
        await self.tick()
        await self.tick()
        status = await self.status()
        self.assertEqual((status["state"], status["message"]), ("cancelled", "Upgrades from the web are switched off."))
        await self.no_hold()

    async def test_another_version_was_installed_in_the_meantime(self):
        self.world.install("0.2.1")
        await self.tick()
        self.assertIn("Another version", (await self.status())["message"])
        await self.no_hold()

    async def test_cancelled_on_the_command_line(self):
        self.world.gridctl.cmd_update_cancel()
        await self.tick()
        self.assertEqual(((await self.status())["state"], self.world.commands()), ("cancelled", []))
        await self.no_hold()

    async def test_asked_for_on_the_command_line(self):
        """It is not a wait from before a restart, and it counts from the moment it is in the file."""
        await self.call("POST", "/api/update/cancel")
        self.world.ticks += 5
        self.world.gridctl.cmd_update_wait("v0.3.0")
        self.world.calls.clear()
        for _ in range(2):                      # before the server has noticed it, and after that
            status = await self.status()
            self.assertEqual((status["state"], status["resumed"], status["starts_in"], status["running"]),
                             ("waiting", False, 0, BUSY))
            self.assertEqual(self.updates.hold(), api_update.UPGRADE_WAITING)
            self.assertEqual(await self.apply(running="wait", expect=409), "An upgrade is already waiting.")
            await self.tick()
        self.assertEqual(self.audit()[-1], ("update.apply", {"tag": "v0.3.0", "from_version": "0.2.0", "running": "wait"}))
        self.assertEqual(self.actions().count("update.apply"), 2)
        self.assertEqual(self.world.commands(), [])
        self.runtime.busy = []
        await self.tick()
        self.assertEqual(self.world.commands(), ["update-apply v0.3.0"])

    async def test_cancelled_here_before_the_server_has_noticed_it(self):
        await self.call("POST", "/api/update/cancel")
        self.world.ticks += 5
        self.world.gridctl.cmd_update_wait("v0.3.0")
        self.assertEqual((await self.call("POST", "/api/update/cancel"))["status"]["state"], "cancelled")
        self.runtime.busy = []
        await self.tick()
        self.assertEqual(self.world.commands(), ["update-cancel"] * 2)

    async def test_a_cancellation_while_it_is_being_started(self):
        """One after the other: what has started cannot be cancelled."""
        self.runtime.busy = []
        begun, go_on, real = asyncio.Event(), asyncio.Event(), self.world.run

        async def run(cmd, args, stdin):
            if cmd == "update-apply":
                begun.set()
                await go_on.wait()
            return await real(cmd, args, stdin)

        asked, really_cancel = asyncio.Event(), self.updates.cancel

        async def cancel_it():
            asked.set()
            await really_cancel()

        self.world.run, self.updates.cancel = run, cancel_it
        start = asyncio.create_task(self.updates.tick())
        await begun.wait()
        cancel = asyncio.create_task(self.call("POST", "/api/update/cancel", expect=409))
        await asked.wait()
        self.assertFalse(cancel.done())
        go_on.set()
        await start
        self.assertIn("already started", (await cancel)["error"])
        self.assertEqual(self.world.commands(), ["update-apply v0.3.0"])

    async def test_the_end_of_the_server_is_not_an_idle_grid(self):
        runtime = self.runtime
        seen = []

        async def close():
            runtime.busy = []
            await asyncio.sleep(0)
            seen.append(self.updates._task)

        runtime.close = close
        await self.stop()
        self.assertEqual((seen, self.world.commands()), ([None], []))


class RestartTests(Case):
    """The server starts and finds something in the files."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.held_at_start = []
        case = self

        class Watched(FakeRuntime):
            async def start(self):
                case.held_at_start.append(self.ctx.updates.hold())
                await super().start()

        self.watched = Watched

    def waiting(self):
        self.world.gridctl.cmd_update_wait("v0.3.0")

    async def test_the_wait_goes_on(self):
        self.waiting()
        self.world.ticks += 600
        await self.boot(self.watched)
        self.assertEqual(self.held_at_start, [api_update.UPGRADE_WAITING])
        status = await self.status()
        self.assertEqual((status["state"], status["resumed"], status["starts_in"], status["deadline"]),
                         ("waiting", True, 60, "2027-02-01T14:00:00Z"))
        self.assertEqual(self.audit(), [("update.wait_resumed", {"tag": "v0.3.0", "deadline": "2027-02-01T14:00:00Z"})])
        await self.tick(59)                     # the restart made the grid idle; that is no reason to hurry
        self.assertEqual(self.world.commands(), [])
        await self.tick(1)
        self.assertEqual(self.world.commands(), ["update-apply v0.3.0"])

    async def test_another_wait_in_its_place(self):
        """Root cancels the one from before the restart and asks for a new one: that is not a resumed one."""
        self.waiting()
        self.world.ticks += 5
        await self.boot()
        self.runtime.busy = BUSY
        self.assertTrue((await self.status())["resumed"])
        self.world.gridctl.cmd_update_cancel()
        self.world.ticks += 5
        self.waiting()
        for _ in range(2):                      # before the server has noticed it, and after that
            status = await self.status()
            self.assertEqual((status["state"], status["resumed"], status["starts_in"]), ("waiting", False, 0))
            await self.updates.tick()

    async def test_it_can_be_cancelled_then(self):
        self.waiting()
        await self.boot()
        await self.call("POST", "/api/update/cancel")
        await self.tick(61)
        self.assertEqual(self.world.commands(), ["update-cancel"])
        await self.no_hold()

    async def dropped(self, reason):
        await self.boot(self.watched)
        self.assertEqual(self.held_at_start, [""])
        await S.wait_until(lambda: self.world.status()["state"] == "cancelled")
        status = await self.status()
        self.assertEqual((status["state"], status["active"]), ("cancelled", False))
        self.assertIn(reason, status["message"])
        self.assertEqual(self.actions(), ["update.wait_cancelled"])
        self.assertEqual(self.world.commands(), ["update-cancel"])
        await self.tick(3600)
        self.assertEqual(self.world.commands(), ["update-cancel"])

    async def test_too_late(self):
        self.waiting()
        self.world.ticks += 2 * 3600
        await self.dropped("did not finish in time")

    async def test_the_machine_was_restarted(self):
        self.waiting()
        self.world.reboot("boot-two", 7)
        await self.dropped("The machine was restarted")

    async def test_the_distribution_was_restarted(self):
        self.waiting()                          # the same kernel, another process 1
        self.world.reboot("boot-one", 8)
        await self.dropped("The machine was restarted")

    async def test_nobody_knows_whether_it_was_restarted(self):
        shutil.rmtree(self.world.root / "proc")
        self.waiting()
        self.assertEqual(self.world.status()["boot"], "unknown")
        await self.dropped("The machine was restarted")

    async def test_another_version(self):
        self.waiting()
        self.world.install("0.3.0")
        await self.dropped("Another version")

    async def test_a_damaged_record(self):
        for field, value in (("deadline", "soon"), ("tag", "v0.3.0; reboot"), ("requested_at", 5)):
            with self.subTest(field=field):
                self.waiting()
                U.put(self.world.updates_folder / "status.json", json.dumps({**self.world.status(), field: value}))
                self.ctx = None
                await self.boot()
                await S.wait_until(lambda: self.world.status()["state"] == "cancelled")
                self.assertIn("damaged", (await self.status())["message"])
                await self.stop()
                shutil.rmtree(self.tmp / "data")

    async def test_a_cancellation_that_has_to_be_repeated(self):
        self.waiting()
        self.world.ticks += 2 * 3600
        self.world.refuse["update-cancel"] = "another gridctl operation is still running"
        with self.assertLogs("cybertron.update", "WARNING"):
            await self.boot()
            await S.wait_until(lambda: self.world.commands())
        self.assertEqual((await self.status())["state"], "cancelled")
        await self.no_hold()
        self.world.refuse.clear()
        await self.tick(30)
        self.assertEqual(self.world.status()["state"], "waiting")
        await self.tick(30)
        self.assertEqual(self.world.status()["state"], "cancelled")

    async def test_what_was_cancelled_stays_cancelled(self):
        """It could not be started, which is what the page says; and gridctl could not be told before a restart."""
        self.waiting()
        await self.boot()
        self.world.refuse = {"update-apply": "the disk is full", "update-cancel": "the disk is full"}
        await self.tick(60)
        with self.assertLogs("cybertron.update", "WARNING"):
            await self.tick()
        self.assertEqual(self.world.status()["state"], "waiting")
        self.world.refuse.clear()
        await self.restart()
        await self.tick(3600)
        status = await self.status()
        self.assertEqual((status["state"], status["message"]), ("cancelled", "The disk is full."))
        self.assertEqual(self.world.commands(), ["update-apply v0.3.0", "update-cancel", "update-cancel"])
        self.assertEqual(self.actions(), ["update.wait_resumed", "update.wait_cancelled"])
        await self.no_hold()

    async def test_a_new_request_while_that_is_not_done(self):
        self.waiting()
        self.world.ticks += 2 * 3600
        self.world.refuse["update-cancel"] = "busy"
        with self.assertLogs("cybertron.update", "WARNING"):
            await self.boot()
            await S.wait_until(lambda: self.world.commands())
        self.world.refuse.clear()
        await self.check()
        self.assertEqual((await self.apply())["state"], "starting")
        self.assertEqual(self.world.commands()[-2:], ["update-cancel", "update-apply v0.3.0"])

    async def test_in_the_middle_of_an_upgrade(self):
        for state in api_update.EARLY + api_update.LATE:
            with self.subTest(state=state):
                self.held_at_start.clear()
                self.world.at(state)
                await self.boot(self.watched)
                self.assertEqual(self.held_at_start, [RUNNING])
                await self.tick()
                self.assertEqual(self.updates.hold(), RUNNING)
                self.assertNotIn(("start_queued",), self.runtime.calls)
                self.world.finish("done", "Cybertron 0.3.0 is installed.")
                await self.tick()
                await self.no_hold()
                self.assertIn(("start_queued",), self.runtime.calls)
                await self.stop()
                shutil.rmtree(self.tmp / "data")

    async def test_the_real_runtime(self):
        """An upgrade on the command line that is over before the server has looked. A message that was refused
        or queued in the meantime is a reason to start the queue then."""
        await self.boot(Runtime)
        program = (await self.call("POST", "/api/programs", {"name": "Scout"}, expect=201))["program"]["id"]
        self.world.at("preflight")
        message = await self.call("POST", "/api/programs/%d/messages" % program, {"text": "Hello"}, expect=409)
        self.assertEqual(message["error"], RUNNING)
        self.assertEqual(self.runtime.routine_blocked(program), "an upgrade is waiting or running")
        self.world.finish("failed", "There is not enough space.")
        with mock.patch.object(self.runtime, "start_queued", side_effect=self.runtime.start_queued) as start:
            await self.tick()
            await self.tick()
        self.assertEqual(start.call_count, 1)
        self.assertIsNone(self.runtime.routine_blocked(program))

    async def test_env_files_wait_for_the_end(self):
        await self.boot()
        program = (await self.call("POST", "/api/programs", {"name": "Scout"}, expect=201))["program"]
        self.ctx.env_dirty.add(program["id"])
        self.world.at("checking")
        self.world.fake.calls.clear()
        with mock.patch.object(api_update, "LOOK_SECONDS", 0.01):
            await self.restart()
            await asyncio.sleep(0.1)
            self.assertNotIn(("program-env", "scout"), self.world.fake.calls)
            self.world.finish("done")
            await S.wait_until(lambda: ("program-env", "scout") in self.world.fake.calls)
        await S.wait_until(lambda: not self.ctx.env_dirty)
        self.assertEqual(self.audit("resources.env_failed"), [])

    async def test_not_while_the_database_is_put_back(self):
        self.world.at("rolling_back", database="restoring")
        with mock.patch("cybertron.app._UPDATE_STATUS_FILE", self.world.updates_folder / "status.json"):
            with self.assertRaisesRegex(RuntimeError, "being put back"):
                await self.boot()
            self.assertFalse((self.tmp / "data/grid.db").exists())
            self.world.at("rolling_back")
            await self.boot()
        self.assertEqual(self.updates.hold(), RUNNING)


class FreezeTests(Case):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.boot()

    async def frozen(self):
        self.assertEqual((await self.call("POST", "/api/programs", {"name": "Late"}, expect=409))["error"], RUNNING)

    async def test_from_the_copy_of_the_database_to_the_end(self):
        for state in api_update.EARLY:
            self.world.at(state)
            self.assertFalse(self.updates.frozen(), state)
        await self.call("POST", "/api/programs", {"name": "Early"}, expect=201)
        for state in (*api_update.LATE, "a state of a later version"):
            self.world.at(state)
            await self.frozen()
            self.assertTrue((await self.status())["frozen"])
        for state in api_update.FINAL:
            self.world.at("checking")
            self.world.write_status(state)
            self.assertFalse(self.updates.frozen(), "the marker goes last")
            self.world.finish(state)
            self.assertFalse(self.updates.frozen())
            await self.call("POST", "/api/programs", {"name": "After " + state[:8]}, expect=201)

    async def test_files_that_cannot_be_read(self):
        status = self.world.updates_folder / "status.json"
        self.world.at("installing")
        for prepare in (lambda: status.write_text("{damaged"), lambda: status.write_text("[]"),
                        lambda: status.write_text('{"state": 5}'), status.unlink):
            prepare()
            await self.frozen()
        self.world.write_marker()               # the status still shows the wait: it has only just begun
        self.world.write_status("waiting")
        self.assertEqual((self.updates.frozen(), self.updates.hold()), (False, RUNNING))

    async def test_a_leftover_state_freezes_nothing(self):
        self.world.write_status("installing")       # without the marker nobody is at work on it, as gridctl sees it too
        self.assertEqual((self.updates.frozen(), self.updates.hold()), (False, ""))
        status = await self.status()
        self.assertEqual((status["state"], status["active"]), ("failed", False))
        self.assertIn("did not finish", status["message"])

    async def test_looks_at_the_wrong_moment(self):
        """The files change between two looks: an upgrade that just begins, and one that just ends."""
        self.world.write_status("preflight")
        with mock.patch.object(os.path, "lexists", side_effect=[False, True]):
            self.assertEqual(self.updates.look()[1:], ("preflight", True, False))
        self.world.write_status("committing")
        looks = []

        def marker_is_gone(path):
            looks.append(path)
            if len(looks) == 2:
                self.world.write_status("done")
            return False

        with mock.patch.object(os.path, "lexists", side_effect=marker_is_gone):
            self.assertEqual(self.updates.look()[1:], ("done", False, False))

    async def test_every_route(self):
        """Also one that is added later: what may pass is listed here, and nothing else does."""
        self.world.at("installing")
        allowed = {"/api/login", "/api/logout", "/api/setup", "/api/ticket", "/api/kill", "/api/update/web",
                   "/api/gpu/off", "/api/gpu/stop", "/api/gpu/pause"}
        seen = set()
        for route in self.app.router.routes():
            path = route.resource.canonical if route.resource else ""
            if route.method in ("GET", "HEAD", "OPTIONS") or not path.startswith("/api/"):
                continue
            seen.add(path)
            if path in allowed:
                continue
            answer = await self.client.request(route.method, re.sub(r"\{[^}]*\}", "1", path), json={}, headers=H)
            self.assertEqual((answer.status, (await answer.json())["error"]), (409, RUNNING), "%s %s" % (route.method, path))
        self.assertGreater(len(seen), 30)
        self.assertLessEqual(allowed, seen)
        for path in ("/api/state", "/api/update", "/api/update/status", "/api/audit"):
            await self.call("GET", path)

    async def slow_request(self, method, path, body, content_type="application/json"):
        """The first half of the body arrives, then the copy of the database begins, then the second half."""
        self.world.finish("failed")             # nothing is frozen when the request begins
        await self.ctx.secrets.close()          # it looks too, now and then, and only the request is counted here
        half = len(body) // 2
        arrived = asyncio.Event()

        async def parts():
            yield body[:half]
            await arrived.wait()
            yield body[half:]

        request = asyncio.create_task(self.client.request(
            method, path, data=parts(), headers={**H, "Content-Type": content_type}))
        frozen, looks = self.updates.frozen, []
        with mock.patch.object(self.updates, "frozen", side_effect=lambda: looks.append(frozen()) or looks[-1]):
            await S.wait_until(lambda: looks)   # the check when the request arrives
            self.world.at("backing_up")
            arrived.set()
            answer = await request
        self.assertEqual(looks, [False, True], path)
        return answer.status, (await answer.json())["error"]

    async def test_a_request_that_takes_longer(self):
        program = (await self.call("POST", "/api/programs", {"name": "Scout"}, expect=201))["program"]["id"]
        self.runtime.live[program] = {"status": "idle", "status_detail": "", "control": "user"}
        png = b"\x89PNG\r\n\x1a\n" + b"x" * 100
        before = [dict(row) for row in self.ctx.db.q("SELECT * FROM programs")]
        for method, path, body, content_type in (
                ("PUT", "/api/programs/%d", b'{"name": "Late"}', "application/json"),
                ("PUT", "/api/programs/%d/avatar", png, "image/png"),
                ("POST", "/api/programs/%d/clipboard", png, "image/png"),
                ("POST", "/api/programs/%d/brain/import?filename=a.zip", b"PK" * 50, "application/zip"),
                ("PUT", "/api/programs/%d/file?path=late.bin", b"late" * 50, "application/octet-stream"),
                ("POST", "/api/programs/%d/messages",
                 b'--b\r\nContent-Disposition: form-data; name="text"\r\n\r\nHello\r\n--b--\r\n',
                 "multipart/form-data; boundary=b")):
            with self.subTest(path=path, content_type=content_type):
                self.assertEqual(await self.slow_request(method, path % program, body, content_type), (409, RUNNING))
        self.assertEqual([dict(row) for row in self.ctx.db.q("SELECT * FROM programs")], before)
        self.assertNotIn("submit", [call[0] for call in self.runtime.calls])
        inbox = await self.call("GET", "/api/programs/%d/files?path=.cybertron/inbox" % program)
        self.assertEqual(inbox["entries"], [])
        self.assertEqual(self.audit("file."), [])

    def test_every_body_that_is_read_in_pieces(self):
        """read_json asks once more when the body is there. Whoever reads it in another way has to do that too."""
        helpers = {"_leave_no_body", "read_multipart", "_read_audio"}   # not a change, or its caller asks
        seen = set()
        for path in sorted((U.REPO / "server/cybertron").glob("*.py")):
            for node in ast.parse(path.read_text("utf-8")).body:
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                source = ast.unparse(node)
                if re.search(r"\brequest\.(content\b|multipart\(|post\(|read\()|\bread_multipart\(", source):
                    seen.add(node.name)
                    if node.name not in helpers:
                        self.assertIn("body_is_read(request)", source, "%s in %s" % (node.name, path.name))
        self.assertLessEqual(helpers, seen)
        self.assertLessEqual({"read_json", "put_avatar", "put_file", "post_clipboard", "post_message", "import_brain"}, seen)

    async def test_pictures_are_not_put_into_the_inbox_for_nothing(self):
        program = (await self.call("POST", "/api/programs", {"name": "Scout"}, expect=201))["program"]["id"]
        self.world.gridctl.cmd_update_wait("v0.3.0")

        async def send():
            body = (b'--b\r\nContent-Disposition: form-data; name="image"; filename="a.png"\r\nContent-Type: image/png\r\n'
                    b"\r\nno picture\r\n--b--\r\n")
            answer = await self.client.post("/api/programs/%d/messages" % program, data=body, headers={
                **H, "Content-Type": "multipart/form-data; boundary=b"})
            return answer.status, (await answer.json())["error"]

        with mock.patch("cybertron.attachments.deliver") as deliver:
            self.assertEqual(await send(), (409, api_update.UPGRADE_WAITING))
            self.runtime.asking.add(program)        # it waits for an answer, which may be a picture
            status, error = await send()
            self.assertEqual(status, 400, error)    # so this one was read
            self.assertNotIn("upgrade", error)
            pictures = [{"size": 1, "width": 1, "height": 1, "name": "a.png"}]
            self.runtime.asking.clear()
            self.runtime.vision_info = lambda program_id: (False, "openai", 1000)

            async def read(request):                # the upgrade is asked for while the pictures are on their way
                self.world.gridctl.cmd_update_wait("v0.3.0")
                return "", pictures

            self.world.gridctl.cmd_update_cancel()
            self.world.ticks += 5
            with mock.patch("cybertron.attachments.read_multipart", read):
                self.assertEqual(await send(), (409, api_update.UPGRADE_WAITING))
        deliver.assert_not_called()
        self.assertEqual(self.audit("message."), [])

    async def test_a_brain_review_waits(self):
        review = self.ctx.review
        program = (await self.call("POST", "/api/programs", {"name": "Scout", "brain_review": True}, expect=201))["program"]["id"]
        self.ctx.brain.write(program, "notes.md", "# Notes\n")
        pending = lambda: self.ctx.db.one("SELECT brain_review FROM programs")["brain_review"]  # noqa: E731
        self.assertEqual(pending(), "pending")
        self.world.gridctl.cmd_update_wait("v0.3.0")
        review.settle_seconds, review.poll_seconds, review.wait_seconds = 0, 0.01, 1
        with mock.patch.object(review, "_submit") as start, mock.patch.object(review, "_set") as written:
            await review._first_start(program)
            self.world.gridctl.cmd_update_cancel()
            self.world.ticks += 5

            async def deliver(row):             # takes a while, and the upgrade is asked for meanwhile
                self.world.gridctl.cmd_update_wait("v0.3.0")
                return True

            with mock.patch.object(review, "deliver", side_effect=deliver) as delivered:
                await review._first_start(program)
            delivered.assert_called_once()
            start.assert_not_called()
            written.assert_not_called()
        self.assertEqual(pending(), "pending")
        self.world.gridctl.cmd_update_cancel()
        await review._first_start(program)
        self.assertEqual(pending(), "done")
        self.assertEqual([call[0] for call in self.runtime.calls].count("submit"), 1)

    async def test_the_kill_switch(self):
        self.world.at("installing")
        await self.call("POST", "/api/kill", {"on": True})
        self.assertTrue(self.runtime.kill)
        self.assertEqual((await self.call("POST", "/api/kill", {"on": False}, expect=409))["error"], RUNNING)
        self.assertTrue(self.runtime.kill)
        self.world.finish("rolled_back")
        await self.call("POST", "/api/kill", {"on": False})
        self.assertFalse(self.runtime.kill)

    async def test_gridctl(self):
        """For a request that was already past the check above."""
        await self.ctx.gridctl.run("program-create", "scout", "10")
        self.world.at("backing_up")
        for command, *arguments in (("program-create", "other", "11"), ("program-delete", "scout"), ("program-env", "scout"),
                                    ("program-sudo", "scout", "on"), ("program-internet", "scout", "off"),
                                    ("program-localnet", "scout")):
            with self.assertRaises(GridctlBusy) as caught:
                await self.ctx.gridctl.run(command, *arguments)
            self.assertEqual((str(caught.exception), caught.exception.status), (RUNNING, 409))
        for command, *arguments in (("list",), ("program-status", "scout"), ("firewall-sync",), ("desktop-restart", "scout")):
            await self.ctx.gridctl.run(command, *arguments)

    async def test_a_program_that_was_just_being_created(self):
        self.ctx.gridctl.frozen = lambda: True      # the copy began after the request had passed the check
        data = await self.call("POST", "/api/programs", {"name": "Late"}, expect=409)
        self.assertEqual(data["error"], "Could not create the desktop: " + RUNNING)
        self.assertNotIn("program-delete", [call[0] for call in self.world.fake.calls])
        self.assertEqual((await self.call("GET", "/api/state"))["programs"], [])
        self.ctx.gridctl.frozen = self.updates.frozen
        await self.call("POST", "/api/programs", {"name": "Late"}, expect=201)

    async def test_a_program_that_was_just_being_changed(self):
        """Like above: gridctl refuses, so the answer is 409 and nothing is stored."""
        program = (await self.call("POST", "/api/programs", {"name": "Scout"}, expect=201))["program"]["id"]
        url = "/api/programs/%d" % program
        tables = ("programs", "resources")
        rows = lambda: [dict(row) for table in tables for row in self.ctx.db.q("SELECT * FROM " + table)]  # noqa: E731
        before = rows()
        variables = {"resources": [{"name": "NAS", "kind": "smb", "env": {"NAS_USER": "bob"}}]}
        changes = (("PUT", url, {"allow_sudo": True}, "Could not change sudo access: "),
                   ("PUT", url, {"allow_internet": False}, "Could not change internet access: "),
                   ("PUT", url, {"local_network": ["192.168.1.20"]}, "Could not change local network access: "),
                   ("PUT", url + "/resources", variables, "Could not update the program's environment: "),
                   ("DELETE", url, None, "Could not remove the desktop: "))
        self.ctx.gridctl.frozen = lambda: True
        for method, path, data, what in changes:
            with self.subTest(what=what):
                self.assertEqual((await self.call(method, path, data, expect=409))["error"], what + RUNNING)
                self.assertEqual(rows(), before)
        self.ctx.gridctl.frozen = self.updates.frozen
        for method, path, data, _ in changes:
            await self.call(method, path, data)

    async def test_a_change_that_waited_for_another_one(self):
        """Changes of access wait for each other. The second one needs nothing from gridctl, so only the server can refuse it."""
        program = (await self.call("POST", "/api/programs", {"name": "Scout"}, expect=201))["program"]["id"]
        url = "/api/programs/%d" % program
        programs, run, update, begun = self.ctx.programs, self.ctx.gridctl.run, self.ctx.programs.update, []
        go_on = asyncio.Event()

        async def slow(command, *arguments, **options):
            result = await run(command, *arguments, **options)
            if command == "program-sudo":
                await go_on.wait()
            return result

        with mock.patch.object(self.ctx.gridctl, "run", slow), \
                mock.patch.object(programs, "update", lambda *arguments: begun.append(arguments) or update(*arguments)):
            first = asyncio.create_task(self.call("PUT", url, {"allow_sudo": True}))
            await S.wait_until(lambda: len(begun) == 1)
            second = asyncio.create_task(self.call("PUT", url, {"allow_internet": True, "name": "Late"}, expect=409))
            await S.wait_until(lambda: len(begun) == 2)
            self.world.at("backing_up")
            go_on.set()
            self.assertTrue((await first)["program"]["allow_sudo"])
            self.assertEqual((await second)["error"], RUNNING)
        self.assertEqual(self.ctx.db.one("SELECT name FROM programs")["name"], "Scout")


class ResultTests(Case):
    async def test_one_entry_for_each_upgrade(self):
        self.world.finish("rolled_back", "It did not answer.", warnings=["A warning."])
        await self.boot()
        await self.tick()
        entry = ("update.result", {"state": "rolled_back", "tag": "v0.3.0", "from_version": "0.2.0",
                                   "message": "It did not answer.", "warnings": ["A warning."]})
        self.assertEqual(self.audit(), [entry])
        await self.restart()
        await self.tick()
        self.assertEqual(self.audit(), [entry])
        self.world.ticks += 60
        self.world.finish("done", "Cybertron 0.3.0 is installed.")
        await self.tick()
        self.assertEqual([detail["state"] for _, detail in self.audit()], ["rolled_back", "done"])

    async def test_what_the_browser_gets(self):
        self.world.install("0.3.0")
        self.world.finish("done", "Cybertron 0.3.0 is installed.", warnings=["One.", 2], lines=["[cybertron] a line"],
                          details=["/var/lib/x", None], database="restoring", secret="not for the browser")
        await self.boot()
        status = await self.status()
        self.assertEqual(status, {
            "state": "done", "active": False, "frozen": False, "interrupted": False, "installed": "0.3.0", "tag": "v0.3.0",
            "version": "0.3.0", "from_version": "0.2.0", "started_at": "2027-02-01T12:00:00Z",
            "finished_at": "2027-02-01T12:00:00Z", "heartbeat": "2027-02-01T12:00:00Z",
            "message": "Cybertron 0.3.0 is installed.", "warnings": ["One."], "details": ["/var/lib/x"],
            "lines": ["[cybertron] a line"]})
        self.world.finish("done", details="not a list")
        self.assertEqual((await self.status())["details"], [])      # as from an updater that does not know them

    async def test_an_interrupted_upgrade(self):
        self.world.at("installing")
        await self.boot()
        await self.tick(599)
        self.assertFalse((await self.status())["interrupted"])
        self.world.units = True                 # slow, but at work
        await self.tick(1)
        self.assertFalse((await self.status())["interrupted"])
        self.world.units = False
        await self.tick()
        status = await self.status()
        self.assertEqual((status["interrupted"], status["command"]), (True, "sudo systemctl start cybertron-update-recover.service"))
        await self.tick(24 * 3600)              # however long it takes: what is still to come puts the database back
        self.assertEqual((self.updates.hold(), self.updates.frozen()), (RUNNING, True))
        self.world.at("recovering")
        await self.tick()
        self.assertFalse((await self.status())["interrupted"])
        self.world.finish("rolled_back")
        await self.tick()
        await self.no_hold()

    async def test_a_clock_that_was_set_back(self):
        self.world.at("installing")
        await self.boot()
        self.world.clock -= timedelta(days=1)
        await self.tick()
        self.assertTrue((await self.status())["interrupted"])


class AgreementTests(unittest.TestCase):
    """What the server knows about the updater and gridctl, against the two programs themselves."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.gridctl = U.load_script(U.REPO / "vm/gridctl", "gridctl_to_compare", GRIDCTL_ROOT=str(self.root))
        self.updater = U.load_updater(self.root)

    def test_states(self):
        self.assertEqual(set(api_update.EARLY + api_update.LATE), set(self.updater.ACTIVE))
        self.assertEqual(set(api_update.EARLY), set(self.gridctl.UPDATE_EARLY))
        text = U.UPDATER.read_text()
        for state in api_update.FINAL:
            self.assertRegex(text, r'(finish|show)\("%s"' % state)

    def test_names(self):
        self.assertEqual(api_update.UNITS, self.gridctl.UPDATE_UNITS)
        self.assertEqual(gridctl_client.NOT_DURING_UPDATE, self.gridctl.NOT_DURING_UPDATE)
        self.assertIn(api_update.UNITS[2], api_update.RECOVER_COMMAND)
        self.assertEqual(str(self.updater.STATE), self.gridctl.UPDATE_DIR)

    def test_the_mark_of_a_start(self):
        world = World(self.root / "world", SIGNERS)
        updates = api_update.Updates(types.SimpleNamespace(fake=True))
        updates.proc = world.root / "proc"
        self.assertEqual(updates.boot_mark(), "boot-one:7")
        self.assertEqual(updates.boot_mark(), world.gridctl.boot_mark())

    def test_arguments_for_gridctl(self):
        client = Gridctl(fake=True)

        def refused(*arguments):
            with self.assertRaisesRegex(GridctlError, "invalid gridctl argument|unknown gridctl command"):
                asyncio.run(client.run(*arguments))

        for tag in ("v1.2", "1.2.3", "v1.2.3-rc1", "v1.2.3\n", "--help", "v1.2.3;x", "v1.2.٣", ""):
            refused("update-apply", tag)
            refused("update-wait", tag)
        refused("program-create", "v1.2.3", "10")       # a tag passes only where one belongs
        refused("update-everything")
        for arguments in (("web-updates", "on"), ("web-updates", "off"), ("sudo", "off"), ("gpu",)):
            refused("feature-lock", *arguments)         # the server can look at the locks, and nothing else
        refused("update-web")
        refused("update-web", "maybe")
        self.assertEqual(client.backend.calls, [])
        with self.assertRaisesRegex(GridctlError, "simulation"):
            asyncio.run(client.run("update-apply", "v1.2.3"))
        self.assertEqual(client.backend.calls, [("update-apply", "v1.2.3")])
        self.assertEqual(asyncio.run(client.run("update-policy"))["reason"], self.policy_of_gridctl())

    def policy_of_gridctl(self):
        U.put(self.root / "usr/local/lib/cybertron-update/current/release-signers", "")
        return self.gridctl.update_policy()[1]


class UnitsTests(unittest.IsolatedAsyncioTestCase):
    async def answer(self, text, code=0, more=""):
        with tempfile.TemporaryDirectory() as folder:
            U.put(Path(folder) / "systemctl", "#!/bin/sh\nprintf '%%s\\n' \"$*\" > \"$0.log\"\n%sprintf '%s'\nexit %d\n"
                  % (more, text, code), 0o755)
            with mock.patch.dict(os.environ, {"PATH": folder + ":/usr/bin:/bin"}):
                found = await api_update._units_active()
            if not more:
                self.assertIn("show -p ActiveState --value cybertron-update.service", (Path(folder) / "systemctl.log").read_text())
            return found

    async def test_systemctl(self):
        self.assertFalse(await self.answer(r"inactive\n\ninactive\n\nfailed\n"))
        self.assertTrue(await self.answer(r"inactive\n\nactivating\n\ninactive\n"))
        self.assertFalse(await self.answer("", 1))

    async def test_a_systemctl_that_does_not_answer(self):
        with mock.patch.object(api_update, "SYSTEMCTL_SECONDS", 0.5):
            self.assertTrue(await self.answer(r"inactive\n\ninactive\n\ninactive\n", more="exec sleep 30\n"))

    async def test_without_systemctl(self):
        with mock.patch.dict(os.environ, {"PATH": "/nowhere"}):
            self.assertFalse(await api_update._units_active())


@needs_ssh_keygen
class WithTheUpdaterTests(unittest.IsolatedAsyncioTestCase):
    """The server, gridctl and the updater together, on one folder (tests/update_support.py)."""

    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory(prefix="update-together-")
        cls.addClassCleanup(cls.folder.cleanup)
        cls.grid = U.Grid(Path(cls.folder.name))

    async def start(self, **attributes):
        self.machine = machine = self.grid.machine(**attributes)
        world = World.__new__(World)            # its clock and files are those of the machine
        world.root, world.gridctl, world.fake, world.calls, world.refuse = (
            machine.root, machine.gridctl, FakeBackend(), [], {})
        world.units, world.ticks, world.fetched = False, 0.0, 0
        world.gridctl.time = types.SimpleNamespace(
            time=lambda: machine.now().timestamp(), strftime=time.strftime, gmtime=time.gmtime)
        web = Path(self.folder.name) / "web"
        web.mkdir(exist_ok=True)
        app = create_app(data_dir=Path(tempfile.mkdtemp(dir=self.folder.name)), web_dir=web, novnc_dir=web, fake=True,
                         runtime_factory=FakeRuntime, auth_mode="none")
        self.ctx, self.updates = app["ctx"], app["ctx"].updates
        world.connect(self.ctx)
        self.updates.now = machine.now

        def fetch(identity, signers):
            return release.open_release(machine.release.raw, machine.release.signatures, signers, identity)

        self.updates.fetch = fetch
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def upgrade(self):
        """Check and apply in the browser's way, then let the updater do what systemd would have started."""
        answer = await self.client.post("/api/update/check", headers=H)
        self.assertEqual((answer.status, (await answer.json())["last_check"]["outcome"]), (200, "available"))
        answer = await self.client.post("/api/update/apply", headers=H, json={"tag": U.TAG, "confirm": True})
        self.assertEqual(answer.status, 202, await answer.text())
        seen = []

        def look():
            found = self.updates.look()
            if not seen or seen[-1] != found[1:]:
                seen.append(found[1:])

        self.machine.step = look
        self.machine.updater().upgrade()
        await self.updates.tick()
        self.assertEqual(self.updates.hold(), "")
        answer = await self.client.get("/api/update/status")
        return seen, await answer.json()

    async def test_it_works(self):
        await self.start()
        seen, status = await self.upgrade()
        self.assertEqual((status["state"], status["installed"], status["message"]), ("done", U.NEW, "Cybertron 0.3.0 is installed."))
        self.assertEqual([entry for entry in seen if entry[0] in api_update.LATE], [
            ("backing_up", True, True), ("installing", True, True), ("checking", True, True), ("committing", True, True)])
        self.assertFalse(any(frozen for state, _, frozen in seen if state in api_update.EARLY))

    async def test_it_goes_back(self):
        await self.start(broken={U.NEW})
        seen, status = await self.upgrade()
        self.assertEqual((status["state"], status["installed"]), ("rolled_back", U.OLD))
        self.assertIn("Changes made after that were lost", status["message"])
        self.assertIn(("rolling_back", True, True), seen)

    async def test_a_new_version_that_fails_its_health_check(self):
        """It installs without an error, and the firewall does not load. What the browser shows afterwards, and that the
        same release can be installed from there once the reason is gone."""
        await self.start()
        machine = self.machine
        start = machine.start
        broken = [True]

        def starting(unit):
            start(unit)
            if unit == "cybertron-firewall.service" and broken and machine.version() == U.NEW:
                machine.units[unit] = "failed"

        machine.start = starting
        seen, status = await self.upgrade()
        self.assertEqual((status["state"], status["installed"], status["tag"]), ("rolled_back", U.OLD, U.TAG))
        self.assertRegex(status["message"], r"\AThe new version did not work\. The firewall rules could not be loaded\. The previous "
                                            r"version 0\.2\.0 and its data were restored\. .* Changes made after that were lost\.\Z")
        self.assertEqual(status["details"], ["The newer database is kept in /var/lib/cybertron/update/replaced until the next upgrade."])
        self.assertEqual([entry for entry in seen if entry[0] in api_update.LATE or entry[0] == "rolling_back"], [
            ("backing_up", True, True), ("installing", True, True), ("checking", True, True), ("rolling_back", True, True)])
        self.assertEqual(machine.units["cybertron-firewall.service"], "active")
        broken.clear()
        machine.step = lambda: None
        self.updates.monotonic = lambda: 3600.0         # long enough after the first check
        _, status = await self.upgrade()
        self.assertEqual((status["state"], status["installed"]), ("done", U.NEW))

    async def test_it_fails_before_anything_was_changed(self):
        await self.start(free=1 << 20)
        seen, status = await self.upgrade()
        self.assertEqual((status["state"], status["installed"]), ("failed", U.OLD))
        self.assertFalse(any(frozen for _, _, frozen in seen))


class HoldTests(unittest.IsolatedAsyncioTestCase):
    """The hold in the runtime itself, with a model that answers (test_runtime_support)."""

    async def asyncSetUp(self):
        self.stub = await S.StubLLM().start()
        self.addAsyncCleanup(self.stub.close)
        self.ctx = S.make_ctx()
        self.reason = ""
        self.ctx.updates = types.SimpleNamespace(hold=lambda: self.reason)
        S.add_provider(self.ctx.db, self.stub.base_url)
        self.program = S.add_program(self.ctx.db)
        self.rt = self.ctx.runtime = Runtime(self.ctx)
        await self.rt.start()
        self.addAsyncCleanup(self.rt.close)

    def runs(self):
        return [row["status"] for row in self.ctx.db.q("SELECT status FROM runs ORDER BY id")]

    async def quiet(self):
        await S.wait_until(lambda: not self.rt.busy_programs() and all(
            state.worker is None or state.worker.done() for state in self.rt._states.values()))

    async def busy(self, text="go"):
        """A run that is in the middle of a tool call until the event is set."""
        go = asyncio.Event()

        async def hang(slug, call_id, args):
            await go.wait()
            return {"ok": True, "text": "done", "images": [], "meta": {}}

        self.ctx.programd.handlers["shell_exec"] = hang
        self.stub.script += [{"tool_calls": [S.tool_call("shell_exec", {"command": "x"})]}]
        await self.rt.submit(self.program, text)
        await S.wait_until(lambda: self.ctx.programd.calls)
        return go

    async def test_new_work(self):
        self.reason = "An upgrade is waiting."
        with self.assertRaisesRegex(HoldError, "An upgrade is waiting."):
            await self.rt.submit(self.program, "go")
        self.assertIsInstance(HoldError("x"), RuntimeError)     # which the API answers with 409
        self.assertEqual((S.timeline(self.ctx.db, self.program), self.runs()), ([], []))
        with self.assertRaises(LookupError):
            await self.rt.submit(999, "go")
        self.reason = ""
        await self.rt.submit(self.program, "go")
        await self.quiet()
        self.assertEqual(self.runs(), ["done"])

    async def test_what_was_queued_behind_a_run(self):
        go = await self.busy()
        routine = self.ctx.db.x("INSERT INTO routines(program_id, name, schedule, prompt, enabled) VALUES(?, 'r', 'daily 09:00', 'p', 1)",
                                (self.program,))
        await self.rt.run_routine(routine)
        self.assertEqual(self.rt.busy_programs(), [{"id": self.program, "name": "Scout", "status": "working", "queued": 1}])
        self.reason = "An upgrade is waiting."
        go.set()
        await self.quiet()
        self.assertEqual(self.runs(), ["done"])         # the run ended as usual, and the routine did not start one
        self.assertEqual(len(self.rt._states[self.program].queue), 1)
        await self.rt.set_paused(self.program, True)
        await self.rt.set_paused(self.program, False)     # which starts a worker without submit
        await self.quiet()
        self.assertEqual(self.runs(), ["done"])
        self.reason = ""
        self.rt.start_queued()
        await S.wait_until(lambda: self.runs() == ["done", "done"])

    async def test_a_paused_program_stays_paused(self):
        await self.rt.set_paused(self.program, True)
        await self.rt.submit(self.program, "later")
        self.rt.start_queued()
        await asyncio.sleep(0.05)
        self.assertEqual(self.runs(), [])

    async def test_an_answer_still_gets_through(self):
        self.stub.script += [{"tool_calls": [S.tool_call("ask_user", {"question": "Blue or red?"})]}, {"content": "Blue it is."}]
        await self.rt.submit(self.program, "paint")
        await S.wait_until(lambda: self.rt.status(self.program)["status"] == "waiting_user")
        self.reason = "An upgrade is waiting."
        self.assertEqual(self.rt.busy_programs()[0]["status"], "waiting_user")      # not idle: the upgrade waits for it
        for source in ("routine", "system"):
            with self.assertRaises(HoldError):
                await self.rt.submit(self.program, "something else", source=source)
        await self.rt.submit(self.program, "blue")
        await self.quiet()
        self.assertEqual(self.runs(), ["done"])
        self.assertIn("Blue it is.", [m["content"] for m in S.timeline(self.ctx.db, self.program)])

    async def test_a_message_for_a_run_that_goes_on(self):
        """It would be more work for a run that the upgrade waits for."""
        go = await self.busy()
        self.reason = "An upgrade is waiting."
        with self.assertRaises(HoldError):
            await self.rt.submit(self.program, "and this too")
        go.set()
        await self.quiet()
        self.assertEqual(self.runs(), ["done"])
        self.assertNotIn("and this too", [m["content"] for m in S.timeline(self.ctx.db, self.program)])

    async def test_a_program_that_is_paused_in_a_run_is_not_idle(self):
        go = await self.busy()
        await self.rt.set_paused(self.program, True)
        go.set()
        await S.wait_until(lambda: self.rt.status(self.program)["status"] == "paused")
        self.assertEqual(self.rt.busy_programs()[0]["status"], "paused")
        await self.rt.stop(self.program)
        self.assertEqual(self.rt.busy_programs(), [])

    async def test_the_kill_switch_ends_what_an_upgrade_waits_for(self):
        """It stops the runs, so a waiting upgrade starts then (SPEC section 12)."""
        go = await self.busy()
        self.reason = "An upgrade is waiting."
        await self.rt.set_kill(True)
        self.assertEqual(self.rt.busy_programs(), [])
        go.set()
        await self.quiet()
        self.assertEqual(self.runs(), ["stopped"])

    async def test_routines(self):
        self.reason = "An upgrade is waiting."
        self.assertEqual(self.rt.routine_blocked(self.program), "an upgrade is waiting or running")
        routine = self.ctx.db.x("INSERT INTO routines(program_id, name, schedule, prompt, enabled, next_run_at) "
                                "VALUES(?, 'r', 'every 5m', 'p', 1, '2020-01-01T00:00:00Z')", (self.program,))
        self.assertEqual(await self.rt.scheduler.tick(), [])
        self.assertGreater(self.ctx.db.one("SELECT next_run_at FROM routines WHERE id=?", (routine,))["next_run_at"], "2026")
        with self.assertRaisesRegex(RuntimeError, "an upgrade is waiting or running"):
            await self.rt.run_routine(routine)
        self.assertEqual(self.runs(), [])

    async def test_a_runtime_without_upgrades(self):
        del self.ctx.updates
        self.assertEqual(self.rt.held(), "")


if __name__ == "__main__":
    unittest.main()
