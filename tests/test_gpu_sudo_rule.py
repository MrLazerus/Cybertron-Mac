"""Use GPU and a program with sudo never run at the same time: whichever comes second has to give way."""

from __future__ import annotations

import os
import socket
import unittest
from unittest import mock

import gpu_support as G
import test_runtime_support as S

from cybertron import gpu as gpu_mod
from cybertron.gridctl import GridctlError

KEY = "ab" * 32


class ServerSide(G.GpuCase):
    async def test_sudo_ends_it_first(self):
        await self.turn_on()
        await self.call("PUT", self.url, {"allow_sudo": True})
        calls = [call[:2] for call in self.grid.calls if call[0] in ("gpu-link", "gpu-request", "program-sudo") and call[1:2] != ("status",)]
        self.assertEqual(calls[-3:], [("gpu-request", "put"), ("gpu-link", "off"), ("program-sudo", "scout")])
        # "off" goes two ways at once, and the connection can be gone before it has answered: what counts is that it is
        self.assertEqual((self.sim.key, self.gpu.sudo_block), (None, True))
        self.assertIn("gpu.sudo_block", await self.actions())
        document = await self.document()
        self.assertEqual((document["state"], document["sudo_programs"], document["was_on"]), ("off", ["Scout"], True))

    async def test_on_waits_until_no_program_has_sudo(self):
        await self.call("PUT", self.url, {"allow_sudo": True})
        digest = (await self.document())["offer_digest"]
        on = {"confirm": True, "offer_digest": digest}
        answer = await self.call("POST", "/api/gpu/on", on, expect=409)
        self.assertEqual(answer["code"], "gpu_sudo_block")
        self.assertIn("Scout", answer["error"])
        await self.call("PUT", self.url, {"allow_sudo": False})         # what it has started may still run as root
        self.assertEqual((await self.call("POST", "/api/gpu/on", on, expect=409))["code"], "gpu_sudo_block")
        await self.call("POST", self.url + "/desktop", {"action": "restart"})
        await self.turn_on()
        self.assertFalse(self.gpu.sudo_block)

    async def test_a_new_connection_is_checked_once_more(self):
        """Sudo came on the machine itself, while the connection was being made."""
        self.grid.programs["scout"]["sudo"] = True
        await self.sim.connect()
        await S.wait_until(lambda: self.sim.key is None)
        self.assertEqual([one for one in self.sim.verbs if one["verb"] in ("state", "submit")], [])
        self.assertFalse(self.gpu.linked)

    async def test_a_desktop_with_sudo(self):
        self.ctx.db.x("UPDATE programs SET allow_sudo=1")
        await self.turn_on()
        await self.call("POST", self.url + "/desktop", {"action": "restart"})
        self.assertIsNone(self.sim.key)

    async def test_sudo_that_nobody_told_about(self):
        await self.turn_on()
        self.ctx.programs._correct_access("scout", {"sudo": "on", "internet": "on"})
        await S.wait_until(lambda: self.sim.key is None)
        await S.wait_until(lambda: not self.gpu._background)
        self.assertIn("gpu.sudo_block", await self.actions())

    async def test_no_answer(self):
        """The service still listens and does not say that it has stopped: then no sudo."""
        await self.turn_on()
        self.sim.deaf, self.sim.helper = True, False
        self.grid.cut_gpu = lambda: None
        with mock.patch.object(gpu_mod, "OFF_SECONDS", 0.2):
            answer = await self.call("PUT", self.url, {"allow_sudo": True}, expect=409)
        self.assertEqual(answer["code"], "gpu_bridge_on")
        self.assertFalse(self.grid.programs["scout"]["sudo"])
        self.assertFalse((await self.call("GET", self.url))["program"]["allow_sudo"])

    async def test_what_gridctl_says_is_passed_on(self):
        self.grid.gpu_on = True                 # turned on in this very moment; the server has not seen it
        answer = await self.call("PUT", self.url, {"allow_sudo": True}, expect=409)
        self.assertEqual(answer["code"], "gpu_bridge_on")
        self.assertNotIn("gridctl", answer["error"])
        self.assertEqual(self.ctx.programs.unclear_access(), {})

    async def test_without_use_gpu_nothing_changes(self):
        before = len(self.grid.calls)
        await self.call("PUT", self.url, {"allow_sudo": True})
        self.assertNotIn(("gpu-link", "off"), self.grid.calls[before:])
        self.assertFalse(self.gpu.sudo_block)

    async def test_gridctl_fails(self):
        """The service has confirmed, so this is no reason to refuse."""
        await self.turn_on()
        self.grid.fail["gpu-link"] = "broken"
        await self.gpu.cut("test")
        self.assertFalse(self.gpu.linked)
        with self.assertRaises(GridctlError):
            await self.ctx.gridctl.run("gpu-link", "on")        # the server has no way to do this


    async def test_gridctl_fails_and_the_service_was_quicker(self):
        """Nobody has said that it is off, but nothing listens any more: then it is."""
        await self.turn_on()
        self.grid.fail["gpu-link"] = "broken"

        async def gone(*args, **kw):
            self.sim.cut()
            raise gpu_mod.GpuSilent("no answer")
        with mock.patch.object(self.gpu.link, "ask", gone):
            self.assertFalse(await self.gpu.cut("test"))
        self.assertEqual(self.gpu.state()[0], "off")

    async def test_still_there(self):
        await self.turn_on()
        self.grid.fail["gpu-link"] = "broken"
        self.sim.helper = False
        with mock.patch.object(self.gpu.link, "ask", side_effect=gpu_mod.GpuSilent("no answer")):
            with self.assertRaisesRegex(gpu_mod.GpuError, "turned off completely"):
                await self.gpu.cut("test")


class RootSide(G.RootCase):
    """The same rule in gridctl, where it cannot be got around."""

    def socket(self):
        self.ok("gpu-link", "prepare", "somebody")
        sock = socket.socket(socket.AF_UNIX)
        self.addCleanup(sock.close)
        sock.bind(str(self.root / "run/cybertron-hostgpu/link/link.sock"))

    def on(self):
        self.socket()
        return self.ok("gpu-link", "on", stdin=KEY.encode())

    def sudo(self, slug="scout"):
        self.ok("program-sudo", slug, "on")

    def test_on_and_off(self):
        self.assertEqual(self.ok("gpu-link", "status")["on"], False)
        self.on()
        folder = self.root / "run/cybertron-hostgpu"
        self.assertEqual((folder / "key").read_text(), KEY + "\n")
        self.assertEqual((folder / "key").stat().st_mode & 0o777, 0o640)
        self.assertEqual(self.ok("gpu-link", "status")["on"], True)
        self.ok("gpu-link", "off")
        self.assertEqual([(folder / name).exists() for name in ("key", "linked", "link/link.sock")], [False] * 3)
        self.ok("gpu-link", "off")              # again does no harm

    def test_a_running_program_with_sudo_blocks(self):
        self.sudo()
        unit = self.ctl.unit_desktop("scout")
        self.states = {unit: ("activating", "")}
        self.socket()
        self.assertEqual(self.refused("gpu-link", "on", stdin=KEY.encode()), "sudo: scout")
        folder = self.root / "run/cybertron-hostgpu"
        self.assertEqual([(folder / name).exists() for name in ("key", "linked")], [False] * 2)
        self.states = {unit: ("inactive", "")}
        self.on()                               # it has sudo, and does not run

    def test_sudo_that_was_taken_away_counts_until_the_desktop_was_stopped(self):
        self.sudo()
        self.ok("program-sudo", "scout", "off")
        self.runs.add("scout")
        self.assertEqual(self.ok("gpu-link", "status")["sudo_programs"], ["scout"])
        self.runs.clear()
        self.ok("desktop-stop", "scout")
        self.runs.add("scout")
        self.assertEqual(self.ok("gpu-link", "status")["sudo_programs"], [])

    def test_something_that_runs_as_root(self):
        unit = self.ctl.unit_programd("nova")
        self.states = {unit: ("active", "/group/root")}
        self.assertEqual(self.ok("gpu-link", "status")["sudo_programs"], ["nova"])
        self.states = {unit: ("activating", "/group/root")}         # session-prep, for a moment
        self.assertEqual(self.ok("gpu-link", "status")["sudo_programs"], [])

    def test_a_sudo_that_waits_for_a_password_is_not_root(self):
        """Everybody can start one, and could turn Use GPU off with it."""
        ctl = G.load_module(self.root)          # with the real root_in_group
        (self.root / "cgroup.procs").write_text("7\n")
        (self.root / "sudo").write_text("")
        (self.root / "shell").write_text("")
        real, exe = os.stat, ["sudo"]

        def stat(path, *args, **kw):
            return real({"/proc/7/exe": self.root / exe[0], "/usr/bin/sudo": self.root / "sudo"}.get(path, path), *args, **kw)
        with mock.patch.object(ctl, "process_uid", lambda pid: 0), mock.patch.object(ctl.os, "walk", lambda path: [(str(self.root), [], [])]), \
                mock.patch.object(ctl.os, "stat", stat):
            for exe[0], wanted in (("sudo", False), ("shell", True), ("missing", True)):
                self.assertIs(ctl.root_in_group("/group"), wanted, exe[0])

    def test_the_other_way_round(self):
        self.sudo("nova")
        self.on()
        self.assertIn("Use GPU is on", self.refused("program-sudo", "scout", "on"))
        for command in ("desktop-start", "desktop-restart", "session-prep"):
            self.assertIn("Use GPU is on", self.refused(command, "nova"))
            self.ok(command, "scout")
        self.ok("desktop-stop", "nova")
        self.ok("program-sudo", "nova", "off")
        self.ok("gpu-link", "off")
        self.sudo()

    def test_an_off_while_it_is_turned_on(self):
        self.socket()
        write = self.ctl.write_for_server

        def late(path, data):
            self.ctl.cmd_gpu_link_off()
            write(path, data)

        with mock.patch.object(self.ctl, "write_for_server", late):
            self.assertIn("ended in the meantime", self.refused("gpu-link", "on", stdin=KEY.encode()))
        self.assertFalse((self.root / "run/cybertron-hostgpu/key").exists())

    def test_a_lock_ends_it(self):
        self.on()
        self.ok("feature-lock", "gpu", "on")
        self.assertEqual(self.ok("gpu-link", "status")["on"], False)
        self.socket()
        self.assertIn("locked", self.refused("gpu-link", "on", stdin=KEY.encode()))

    def test_not_without_a_socket_or_a_key(self):
        self.ok("gpu-link", "prepare", "somebody")
        self.assertIn("no connection", self.refused("gpu-link", "on", stdin=KEY.encode()))
        link = self.root / "run/cybertron-hostgpu/link/link.sock"
        link.symlink_to("/etc/passwd")
        self.assertIn("no connection", self.refused("gpu-link", "on", stdin=KEY.encode()))
        for key in (b"", b"ab" * 31, b"AB" * 32, b"ab" * 40):
            self.socket()
            self.assertTrue(self.refused("gpu-link", "on", stdin=key))

    def test_what_waits_for_the_long_lock(self):
        self.assertEqual([self.ctl.needs_lock("gpu-link", [word]) for word in ("on", "off", "status")], [True, False, False])
        self.assertFalse(self.ctl.needs_lock("gpu-request", ["put"]))

    def test_the_folder_lets_one_more_user_through(self):
        acl = self.ctl.pass_acl(1000)
        self.assertEqual(len(acl), 4 + 5 * 8)
        self.assertEqual(acl[12:20], b"\x02\x00\x01\x00\xe8\x03\x00\x00")       # user 1000: only through


if __name__ == "__main__":
    unittest.main()
