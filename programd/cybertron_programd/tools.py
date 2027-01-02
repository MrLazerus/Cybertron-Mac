"""Tool dispatcher: validates arguments against the shared schemas and routes each call to
the shell, file, browser or desktop module. Never raises — every outcome is a ToolResult."""

from __future__ import annotations

import asyncio
import logging

from cybertron_common.toolspecs import PROGRAM_TOOLS, SCREEN_TOOLS

from .browser import BrowserManager
from .config import Config
from .desktop import DesktopTools
from .files import FileTools
from .result import ToolError, ToolResult, fail
from .shell import ShellManager

log = logging.getLogger("programd.tools")

_SCHEMAS: dict[str, dict] = {t["function"]["name"]: t["function"]["parameters"] for t in PROGRAM_TOOLS}


def coerce_args(name: str, args) -> dict:
    """Check required arguments and gently coerce the types LLMs commonly get wrong
    ("5" for 5, "true" for true). Unknown arguments are dropped."""
    schema = _SCHEMAS[name]
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise ToolError("arguments must be a JSON object")
    props: dict = schema.get("properties", {})
    out: dict = {}
    for key, spec in props.items():
        if key not in args or args[key] is None:
            continue
        value = args[key]
        kind = spec.get("type")
        if kind == "integer":
            if isinstance(value, bool):
                raise ToolError(f"{key} must be an integer")
            if isinstance(value, float) and value == int(value):
                value = int(value)
            elif isinstance(value, str):
                try:
                    value = int(float(value.strip()))
                except ValueError:
                    raise ToolError(f"{key} must be an integer, got {value!r}") from None
            elif not isinstance(value, int):
                raise ToolError(f"{key} must be an integer")
        elif kind == "number":
            if isinstance(value, str):
                try:
                    value = float(value.strip())
                except ValueError:
                    raise ToolError(f"{key} must be a number, got {value!r}") from None
            elif isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ToolError(f"{key} must be a number")
        elif kind == "boolean":
            if isinstance(value, str):
                low = value.strip().lower()
                if low in ("true", "1", "yes"):
                    value = True
                elif low in ("false", "0", "no", ""):
                    value = False
                else:
                    raise ToolError(f"{key} must be true or false")
            else:
                value = bool(value)
        elif kind == "string":
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                value = str(value)
            elif not isinstance(value, str):
                raise ToolError(f"{key} must be a string")
            enum = spec.get("enum")
            if enum and value not in enum:
                if value.lower() in enum:
                    value = value.lower()
                else:
                    raise ToolError(f"{key} must be one of: {', '.join(enum)}")
        out[key] = value
    missing = [k for k in schema.get("required", []) if k not in out]
    if missing:
        raise ToolError(f"missing required argument{'s' if len(missing) > 1 else ''}: {', '.join(missing)}")
    return out


class ToolRunner:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.shell = ShellManager(cfg)
        self.files = FileTools(cfg, lambda: self.shell.cwd)
        self.browser = BrowserManager(cfg)
        self.desktop = DesktopTools(cfg)
        self._active: dict[str, tuple[asyncio.Task, str]] = {}   # call_id -> (task, tool name)
        self._cancel_requested: set[str] = set()

    async def run(self, call_id: str, name: str, args) -> ToolResult:
        if name not in _SCHEMAS:
            return fail(f"Unknown tool {name!r}. Available tools: {', '.join(sorted(_SCHEMAS))}")
        task = asyncio.current_task()
        entry = (task, name)
        if task is not None:
            self._active[call_id] = entry
        try:
            clean = coerce_args(name, args)
            if isinstance(args, dict) and args.get("plain_only"):
                clean["plain_only"] = True      # from the server, not a part of the tool: files.py, _plain
            return await self._dispatch(call_id, name, clean)
        except ToolError as exc:
            return fail(str(exc))
        except asyncio.CancelledError:
            if call_id not in self._cancel_requested:
                raise                       # not ours: the daemon is shutting down
            # /v1/cancel stopped this call: that is an ordinary tool outcome, not an error
            # that should tear down the HTTP response.
            if task is not None and hasattr(task, "uncancel"):
                task.uncancel()
            return fail(f"{name} was cancelled before it finished.", cancelled=True)
        except Exception as exc:                                   # noqa: BLE001 - never raise to the wire
            log.exception("tool %s crashed", name)
            return fail(f"Internal error in {name}: {type(exc).__name__}: {exc}")
        finally:
            if self._active.get(call_id) is entry:
                del self._active[call_id]
            self._cancel_requested.discard(call_id)

    async def _dispatch(self, call_id: str, name: str, a: dict) -> ToolResult:
        if name == "shell_exec":
            return await self.shell.exec(call_id, a["command"], a.get("timeout_s") or 120, a.get("cwd"))
        if name == "shell_background":
            return await self.shell.background(a["command"])
        if name == "shell_job":
            return await self.shell.job(a["job_id"], a.get("action") or "read")
        if name == "file_read":
            return await asyncio.to_thread(self.files.read, a["path"], a.get("offset"), a.get("limit"))
        if name == "file_write":
            return await asyncio.to_thread(self.files.write, a["path"], a["content"], "plain_only" in a)
        if name == "file_edit":
            return await asyncio.to_thread(self.files.edit, a["path"], a["old"], a["new"],
                                           bool(a.get("replace_all")), "plain_only" in a)
        if name == "file_list":
            return await asyncio.to_thread(self.files.list, a.get("path"))
        if name == "image_view":
            return await asyncio.to_thread(self.files.image_view, a["path"])
        if name.startswith("browser_"):
            return await self.browser.run(name, a)
        if name == "desktop_screenshot":
            return await self.desktop.screenshot()
        if name == "desktop_click":
            return await self.desktop.click(a["x"], a["y"], a.get("button") or "left", bool(a.get("double")))
        if name == "desktop_type":
            return await self.desktop.type(a["text"])
        if name == "desktop_key":
            return await self.desktop.key(a["keys"])
        if name == "desktop_launch":
            return await self.desktop.launch(a["command"])
        if name == "desktop_windows":
            return await self.desktop.windows(a.get("action") or "list", a.get("id"))
        raise ToolError(f"tool {name} is not implemented")

    async def cancel(self, call_id: str) -> bool:
        """Stop a running call. True only when something was actually stopped.

        shell_exec: its process group is killed and the call returns its partial output.
        Screen tools (browser_*, desktop_*): the task is cancelled; the handlers kill their
        xdotool child, release held keys/buttons and free the browser lock on the way out.
        File tools and the instant shell_background/shell_job are not interruptible (a worker
        thread cannot be stopped, and claiming a cancel while the write still happens would
        be a lie), so they report False."""
        if await self.shell.cancel(call_id):
            return True
        entry = self._active.get(call_id)
        if entry is None:
            return False
        task, name = entry
        if name not in SCREEN_TOOLS or task.done():
            return False
        self._cancel_requested.add(call_id)
        task.cancel()
        return True

    async def close(self) -> None:
        """Daemon shutdown: nothing may keep typing or clicking once programd is gone."""
        for call_id, (task, name) in list(self._active.items()):
            if name in SCREEN_TOOLS and task is not asyncio.current_task():
                await self.cancel(call_id)
        await self.shell.close()
        await self.browser.close()
