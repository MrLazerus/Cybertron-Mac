"""Desktop tools: screenshots (ImageMagick `import`), mouse/keyboard (xdotool), windows
(wmctrl), launching GUI apps. Every tool reports a clear message when its binary is missing."""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import secrets
import shutil
import signal
from pathlib import Path

from .config import Config
from .result import ToolError, ToolResult

APT_HINT = {
    "xdotool": "xdotool",
    "wmctrl": "wmctrl",
    "import": "imagemagick",
    "convert": "imagemagick",
}
_KEY_RE = re.compile(r"^[A-Za-z0-9_+]+$")
_WIN_ID_RE = re.compile(r"^(0x[0-9a-fA-F]{1,16}|[0-9]{1,12})$")
CMD_TIMEOUT_S = 15
TYPE_MAX_CHARS = 5000


class DesktopTools:
    def __init__(self, cfg: Config):
        self.cfg = cfg

    # ---- plumbing ---------------------------------------------------------------------------
    def _need(self, binary: str) -> str:
        path = shutil.which(binary)
        if not path:
            raise ToolError(f"'{binary}' is not installed on this machine "
                            f"(apt package: {APT_HINT.get(binary, binary)}).")
        return path

    def _need_display(self) -> None:
        if not self.cfg.display:
            raise ToolError("No X display is configured for this program (DISPLAY is empty); "
                            "the desktop is not available.")

    def _env(self) -> dict[str, str]:
        return self.cfg.child_env(with_secrets=False)

    async def _run(self, argv: list[str], stdin: bytes | None = None,
                   timeout: float = CMD_TIMEOUT_S) -> tuple[int, bytes, bytes]:
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                env=self._env(), start_new_session=True,
            )
        except OSError as exc:
            raise ToolError(f"could not run {argv[0]}: {exc}") from exc
        try:
            out, err = await asyncio.wait_for(proc.communicate(stdin), timeout)
        except asyncio.TimeoutError:
            await self._kill(proc)
            raise ToolError(f"{os.path.basename(argv[0])} timed out after {int(timeout)} s") from None
        except BaseException:
            # The call was cancelled (/v1/cancel: Stop, takeover). Cancelling communicate() does
            # not stop the child, so do it here: xdotool must not keep typing or clicking.
            await asyncio.shield(self._kill(proc))
            raise
        return proc.returncode or 0, out, err

    @staticmethod
    async def _kill(proc: asyncio.subprocess.Process) -> None:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
        with contextlib.suppress(Exception):
            await asyncio.wait_for(proc.wait(), 5)

    async def _release_modifiers(self, xdo: str) -> None:
        """Best effort after an interrupted `xdotool type/key`: a killed xdotool cannot undo
        --clearmodifiers or release the key it was holding, which would leave Shift/Ctrl
        logically pressed for the human who just took over."""
        with contextlib.suppress(ToolError, Exception):
            await self._run([xdo, "keyup", "Shift_L", "Shift_R", "Control_L", "Control_R",
                             "Alt_L", "Alt_R", "Super_L", "Super_R"], timeout=3)

    async def _checked(self, argv: list[str], what: str, stdin: bytes | None = None) -> bytes:
        code, out, err = await self._run(argv, stdin)
        if code != 0:
            detail = (err or out).decode("utf-8", "replace").strip()[:500]
            if "open display" in detail.lower() or "can't open" in detail.lower():
                detail += f" — is the desktop for display {self.cfg.display} running?"
            raise ToolError(f"{what} failed (exit {code}): {detail or 'no error output'}")
        return out

    # ---- screenshots ------------------------------------------------------------------------
    async def capture_png(self) -> bytes:
        """Full-screen PNG of the program's display."""
        self._need_display()
        imp = self._need("import")
        data = await self._checked([imp, "-silent", "-window", "root", "png:-"], "screenshot")
        if not data.startswith(b"\x89PNG"):
            raise ToolError("screenshot failed: the capture tool returned no image")
        return data

    async def capture(self, max_width: int | None = None, fmt: str = "png") -> tuple[bytes, str]:
        """Screenshot, optionally scaled down (never up) and/or converted to JPEG."""
        png = await self.capture_png()
        fmt = "jpeg" if fmt in ("jpeg", "jpg") else "png"
        if fmt == "png" and not max_width:
            return png, "image/png"
        conv = self._need("convert")
        argv = [conv, "png:-"]
        if max_width:
            argv += ["-resize", f"{int(max_width)}x>"]
        if fmt == "jpeg":
            argv += ["-strip", "-quality", "72", "jpeg:-"]
        else:
            argv += ["-strip", "png:-"]
        data = await self._checked(argv, "image conversion", stdin=png)
        return data, ("image/jpeg" if fmt == "jpeg" else "image/png")

    async def window_list_text(self) -> str:
        if not shutil.which("wmctrl"):
            return "(window list unavailable: wmctrl is not installed — apt package wmctrl)"
        if not self.cfg.display:
            return "(window list unavailable: no display)"
        try:
            code, out, err = await self._run(["wmctrl", "-l"])
        except ToolError as exc:
            return f"(window list unavailable: {exc})"
        if code != 0:
            return f"(window list unavailable: {err.decode('utf-8', 'replace').strip()[:200]})"
        lines = []
        for raw in out.decode("utf-8", "replace").splitlines():
            parts = raw.split(None, 3)
            if len(parts) >= 3:
                title = parts[3] if len(parts) > 3 else ""
                lines.append(f"{parts[0]}  {title}")
        return "\n".join(lines) if lines else "(no open windows)"

    async def _active_window_title(self) -> str:
        if not shutil.which("xdotool"):
            return ""
        with contextlib.suppress(ToolError):
            code, out, _ = await self._run(["xdotool", "getactivewindow", "getwindowname"], timeout=5)
            if code == 0:
                return out.decode("utf-8", "replace").strip()
        return ""

    async def screenshot(self) -> ToolResult:
        png = await self.capture_png()
        windows = await self.window_list_text()
        active = await self._active_window_title()
        w, h = self.cfg.screen_size
        if len(png) >= 24:                       # real size from the PNG header
            w = int.from_bytes(png[16:20], "big") or w
            h = int.from_bytes(png[20:24], "big") or h
        text = f"Screenshot of the desktop ({w}x{h} px).\n"
        if active:
            text += f"Active window: {active}\n"
        text += f"Open windows (id  title):\n{windows}"
        res = ToolResult(ok=True, text=text, meta={"width": w, "height": h})
        res.add_image(png, "image/png")
        return res

    # ---- input ------------------------------------------------------------------------------
    async def click(self, x: int, y: int, button: str = "left", double: bool = False) -> ToolResult:
        self._need_display()
        xdo = self._need("xdotool")
        buttons = {"left": "1", "middle": "2", "right": "3"}
        if button not in buttons:
            raise ToolError("button must be left, middle or right")
        w, h = self.cfg.screen_size
        if not (0 <= x < 10000 and 0 <= y < 10000):
            raise ToolError(f"coordinates out of range (screen is about {w}x{h})")
        # No `mousemove --sync`: it waits for the pointer to *move* and so hangs until the
        # timeout (and never clicks) when the pointer is already at the target. The warp and
        # the button events travel on one X connection and are processed in order; the short
        # sleep lets hover-sensitive toolkits see the pointer arrive before the press.
        argv = [xdo, "mousemove", str(x), str(y), "sleep", "0.05", "click"]
        if double:
            argv += ["--repeat", "2", "--delay", "90"]
        argv.append(buttons[button])
        await self._checked(argv, "click")
        kind = "Double-clicked" if double else "Clicked"
        return ToolResult(ok=True, text=f"{kind} {button} button at ({x}, {y}). "
                                        "Take a desktop_screenshot to see the result.")

    async def type(self, text: str) -> ToolResult:
        self._need_display()
        xdo = self._need("xdotool")
        if not isinstance(text, str) or text == "":
            raise ToolError("text must be a non-empty string")
        if len(text) > TYPE_MAX_CHARS:
            raise ToolError(f"text too long ({len(text)} chars; limit {TYPE_MAX_CHARS}). "
                            "Write long content to a file instead.")
        # xdotool reads the text from stdin so it never appears in the process list
        try:
            code, out, err = await self._run(
                [xdo, "type", "--clearmodifiers", "--delay", "8", "--file", "-"],
                stdin=text.encode("utf-8"), timeout=max(CMD_TIMEOUT_S, 10 + len(text) * 0.03))
        except BaseException:                       # cancelled or timed out mid-typing
            await asyncio.shield(self._release_modifiers(xdo))
            raise
        if code != 0:
            raise ToolError(f"typing failed (exit {code}): {(err or out).decode('utf-8', 'replace').strip()[:300]}")
        return ToolResult(ok=True, text=f"Typed {len(text)} characters into the focused window.")

    async def key(self, keys: str) -> ToolResult:
        self._need_display()
        xdo = self._need("xdotool")
        combos = str(keys or "").split()
        if not combos:
            raise ToolError("keys is required, e.g. ctrl+l")
        if len(combos) > 20:
            raise ToolError("too many key combinations in one call (max 20)")
        for combo in combos:
            if not _KEY_RE.match(combo):
                raise ToolError(f"invalid key combination {combo!r}; use xdotool names such as "
                                "Return, Escape, ctrl+l, alt+F4")
        try:
            code, out, err = await self._run([xdo, "key", "--clearmodifiers", "--delay", "40", "--", *combos])
        except BaseException:                       # cancelled or timed out mid-press
            await asyncio.shield(self._release_modifiers(xdo))
            raise
        detail = (err or out).decode("utf-8", "replace").strip()
        if code != 0 or "No such key name" in detail:
            raise ToolError(f"key press failed: {detail[:300] or 'exit ' + str(code)}")
        return ToolResult(ok=True, text=f"Pressed {' '.join(combos)}.")

    # ---- launch -----------------------------------------------------------------------------
    async def launch(self, command: str) -> ToolResult:
        self._need_display()
        if not isinstance(command, str) or not command.strip():
            raise ToolError("command must be a non-empty string")
        if not os.access("/bin/bash", os.X_OK):
            raise ToolError("bash is not installed at /bin/bash on this machine.")
        self.cfg.jobs_dir.mkdir(parents=True, exist_ok=True)
        log_path: Path = self.cfg.jobs_dir / f"launch-{secrets.token_hex(3)}.log"
        env = self.cfg.child_env()
        try:
            with open(log_path, "wb") as out:
                proc = await asyncio.create_subprocess_exec(
                    "/bin/bash", "-lc", command,
                    stdin=asyncio.subprocess.DEVNULL, stdout=out, stderr=asyncio.subprocess.STDOUT,
                    cwd=str(self.cfg.home), env=env, start_new_session=True,
                )
        except OSError as exc:
            raise ToolError(f"could not launch: {exc}") from exc
        # Catch immediate failures (typo, missing command) so the model hears about them.
        try:
            code = await asyncio.wait_for(proc.wait(), 1.2)   # output goes to a file: no pipe to wait on
        except asyncio.TimeoutError:
            return ToolResult(ok=True, text=f"Launched (pid {proc.pid}). Output is logged to {log_path}. "
                                            "Use desktop_windows or desktop_screenshot to see the window.",
                              meta={"pid": proc.pid})
        try:
            output = log_path.read_text(encoding="utf-8", errors="replace").strip()[-1500:]
        except OSError:
            output = ""
        if code == 0:
            with contextlib.suppress(OSError):
                if not output:
                    log_path.unlink()
            return ToolResult(ok=True, text="Command started and exited at once with code 0 "
                                            "(the application may have handed over to an already "
                                            f"running instance).{chr(10) + output if output else ''}",
                              meta={"exit_code": 0})
        raise ToolError(f"launch failed, exit code {code}: {output or '(no output)'}")

    # ---- windows ----------------------------------------------------------------------------
    async def windows(self, action: str = "list", win_id: str | None = None) -> ToolResult:
        self._need_display()
        wm = self._need("wmctrl")
        action = action or "list"
        if action == "list":
            out = await self._checked([wm, "-l"], "window list")
            lines = []
            for raw in out.decode("utf-8", "replace").splitlines():
                parts = raw.split(None, 3)
                if len(parts) >= 3:
                    lines.append(f"{parts[0]}  {parts[3] if len(parts) > 3 else ''}")
            active = await self._active_window_title()
            text = "Open windows (id  title):\n" + ("\n".join(lines) if lines else "(no open windows)")
            if active:
                text += f"\nActive window: {active}"
            return ToolResult(ok=True, text=text, meta={"count": len(lines)})
        if action not in ("activate", "close"):
            raise ToolError("action must be list, activate or close")
        if not win_id or not _WIN_ID_RE.match(str(win_id).strip()):
            raise ToolError("id is required for activate/close and must be a window id from the "
                            "list, e.g. 0x03400007")
        wid = str(win_id).strip()
        flag = "-a" if action == "activate" else "-c"
        await self._checked([wm, "-i", flag, wid], f"window {action}")
        await asyncio.sleep(0.3)
        listing = await self.window_list_text()
        done = "Activated" if action == "activate" else "Asked to close"
        return ToolResult(ok=True, text=f"{done} window {wid}.\nOpen windows (id  title):\n{listing}")
