"""Program tool schemas (OpenAI function-calling format) — SPEC section 3.

PROGRAM_TOOLS    list of {"type":"function","function":{name, description, parameters}}
TOOL_CLASS   name -> "read" | "write" | "screen"
SCREEN_TOOLS every tool that acts on the program's screen (browser_* and desktop_*)

These are the tools programd executes as the program's Linux user. The control server adds its own
server-side tools (brain_read, ask_user, ...) separately.
"""

from __future__ import annotations


def _fn(name: str, description: str, properties: dict | None = None,
        required: list[str] | None = None) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties or {},
                "required": required or [],
                "additionalProperties": False,
            },
        },
    }


SHELL_TIMEOUT_DEFAULT = 120
SHELL_TIMEOUT_MAX = 1800
BROWSER_WAIT_MAX = 30

PROGRAM_TOOLS: list[dict] = [
    # ---- shell ------------------------------------------------------------------------------
    _fn(
        "shell_exec",
        "Run a bash command on your Linux computer and wait for it to finish. The working "
        "directory persists between calls (cd sticks). Returns the exit code and the merged "
        "stdout+stderr (long output is cut in the middle). Use shell_background for servers "
        "or anything that does not exit on its own.",
        {
            "command": {"type": "string", "description": "Bash command line (run with bash -lc)."},
            "timeout_s": {
                "type": "integer",
                "description": "Seconds before the command is killed. Default 120, max 1800.",
                "minimum": 1, "maximum": SHELL_TIMEOUT_MAX, "default": SHELL_TIMEOUT_DEFAULT,
            },
            "cwd": {"type": "string",
                    "description": "Directory to run in (optional; becomes the new working directory)."},
        },
        ["command"],
    ),
    _fn(
        "shell_background",
        "Start a long-running bash command detached (dev server, download, watcher) and "
        "return immediately. Returns a job_id; read its output or kill it with shell_job.",
        {"command": {"type": "string", "description": "Bash command line to run in the background."}},
        ["command"],
    ),
    _fn(
        "shell_job",
        "Inspect or stop a background job started with shell_background. 'read' returns "
        "whether it is still running, its exit code if finished, and the tail of its output; "
        "'kill' terminates it.",
        {
            "job_id": {"type": "string", "description": "The job_id returned by shell_background."},
            "action": {"type": "string", "enum": ["read", "kill"], "default": "read"},
        },
        ["job_id"],
    ),
    # ---- files ------------------------------------------------------------------------------
    _fn(
        "file_read",
        "Read a text file. Returns the lines prefixed with line numbers. Use offset/limit for "
        "big files. Refuses binary files and files over 1 MB without a range.",
        {
            "path": {"type": "string", "description": "Absolute path, or relative to the shell working directory (starts as your home)."},
            "offset": {"type": "integer", "description": "First line to return, 1-based. Default 1.",
                       "minimum": 1},
            "limit": {"type": "integer", "description": "Maximum number of lines. Default 2000.",
                      "minimum": 1},
        },
        ["path"],
    ),
    _fn(
        "file_write",
        "Create or overwrite a text file with the given content. Parent directories are "
        "created. Returns the number of bytes written.",
        {
            "path": {"type": "string", "description": "Absolute path, or relative to the shell working directory (starts as your home)."},
            "content": {"type": "string", "description": "Full new content of the file."},
        },
        ["path", "content"],
    ),
    _fn(
        "file_edit",
        "Replace an exact string in a text file. 'old' must match exactly (including "
        "whitespace). Fails if 'old' is not found, or is found more than once and replace_all "
        "is not true. Returns how many replacements were made.",
        {
            "path": {"type": "string", "description": "Absolute path, or relative to the shell working directory (starts as your home)."},
            "old": {"type": "string", "description": "Exact text to find."},
            "new": {"type": "string", "description": "Text to put in its place."},
            "replace_all": {"type": "boolean", "description": "Replace every occurrence. Default false.",
                            "default": False},
        },
        ["path", "old", "new"],
    ),
    _fn(
        "file_list",
        "List a directory: one line per entry with type, size and modification time. "
        "Defaults to the shell working directory.",
        {"path": {"type": "string", "description": "Directory to list (optional)."}},
    ),
    _fn(
        "image_view",
        "Look at an image file on your computer (PNG, JPEG, GIF or WebP, at most 10 MB): a "
        "picture the user attached in chat (saved in ~/.cybertron/inbox), a download, a chart "
        "you made. Returns the image itself if your model can see images; otherwise only its "
        "type, size in bytes and pixel dimensions. The file is identified by its content, not "
        "its name.",
        {"path": {"type": "string", "description": "Absolute path, or relative to the shell working directory (starts as your home)."}},
        ["path"],
    ),
    # ---- browser ----------------------------------------------------------------------------
    _fn(
        "browser_navigate",
        "Open a URL in the browser on your desktop (starts the browser if it is not running). "
        "Returns a snapshot of the loaded page: url, title, tabs, numbered interactive "
        "elements like [12] button \"Sign in\", then the visible text.",
        {"url": {"type": "string", "description": "URL to open. https:// is assumed if no scheme is given."}},
        ["url"],
    ),
    _fn(
        "browser_snapshot",
        "Look at the current browser page. Returns url, title, the tab list, numbered "
        "interactive elements ([ref] role \"name\") and the visible page text (truncated). "
        "Refs are only valid until the next navigation or snapshot.",
    ),
    _fn(
        "browser_click",
        "Click an element on the page by its ref number from the latest snapshot (real mouse "
        "click at the element's centre, scrolled into view first). Returns a fresh snapshot. "
        "To upload a file, use browser_type with the file's path on the file input (or click "
        "the upload button, then browser_type the path on that same button).",
        {"ref": {"type": "integer", "description": "Element ref number from the latest snapshot."}},
        ["ref"],
    ),
    _fn(
        "browser_type",
        "Type text into an input, textarea, select or editable element by ref. Replaces the "
        "current value. Set submit=true to press Enter afterwards. Returns a fresh snapshot.",
        {
            "ref": {"type": "integer", "description": "Element ref number from the latest snapshot."},
            "text": {"type": "string", "description": "Text to enter. For a select: the option label or value. For a file input, or for the button you just clicked when the page then asked for a file: the path of the file to upload."},
            "submit": {"type": "boolean", "description": "Press Enter after typing. Default false.",
                       "default": False},
        },
        ["ref", "text"],
    ),
    _fn(
        "browser_press",
        "Press a key or key combination in the browser page, e.g. Enter, Escape, Tab, "
        "ArrowDown, PageDown, Control+a, Shift+Tab. Returns a fresh snapshot.",
        {"key": {"type": "string", "description": "Key name, optionally with modifiers joined by '+'."}},
        ["key"],
    ),
    _fn(
        "browser_scroll",
        "Scroll the current page up or down. Returns a fresh snapshot of what is now visible.",
        {
            "direction": {"type": "string", "enum": ["down", "up"], "default": "down"},
            "amount": {"type": "integer",
                       "description": "Pixels to scroll. Default: about 80% of the viewport height.",
                       "minimum": 1},
        },
    ),
    _fn(
        "browser_back",
        "Go back one page in the current tab's history. Returns a fresh snapshot.",
    ),
    _fn(
        "browser_tabs",
        "Manage browser tabs. list: show open tabs with their index. new: open a tab "
        "(optionally at url). select: switch to the tab at index. close: close the tab at "
        "index (default: current tab). Returns the tab list, plus a snapshot after new/select.",
        {
            "action": {"type": "string", "enum": ["list", "new", "select", "close"], "default": "list"},
            "index": {"type": "integer", "description": "Tab index from the tab list (for select/close).",
                      "minimum": 0},
            "url": {"type": "string", "description": "URL for a new tab (optional)."},
        },
    ),
    _fn(
        "browser_eval",
        "Run JavaScript in the current page and return the result as JSON. The code is "
        "evaluated as an expression or statements; promises are awaited. Use for data "
        "extraction the snapshot does not show.",
        {"js": {"type": "string", "description": "JavaScript to evaluate, e.g. document.title"}},
        ["js"],
    ),
    _fn(
        "browser_wait",
        "Wait for a number of seconds, or until the given text appears on the page (max 30 s). "
        "Returns whether the text appeared, then a fresh snapshot.",
        {
            "seconds": {"type": "number", "description": "How long to wait (or the timeout when text is given). Max 30.",
                        "minimum": 0, "maximum": BROWSER_WAIT_MAX},
            "text": {"type": "string", "description": "Text to wait for (case-insensitive)."},
        },
    ),
    # ---- desktop ----------------------------------------------------------------------------
    _fn(
        "desktop_screenshot",
        "Take a screenshot of your whole desktop. Returns the image (if your model can see "
        "images) and a text list of open windows with their ids and titles.",
    ),
    _fn(
        "desktop_click",
        "Click the mouse at screen pixel coordinates on your desktop (any application, not "
        "just the browser). Prefer browser_click for web pages.",
        {
            "x": {"type": "integer", "description": "X pixel from the left edge of the screen.", "minimum": 0},
            "y": {"type": "integer", "description": "Y pixel from the top edge of the screen.", "minimum": 0},
            "button": {"type": "string", "enum": ["left", "middle", "right"], "default": "left"},
            "double": {"type": "boolean", "description": "Double-click. Default false.", "default": False},
        },
        ["x", "y"],
    ),
    _fn(
        "desktop_type",
        "Type text with the keyboard into whatever window has focus on your desktop.",
        {"text": {"type": "string", "description": "Text to type."}},
        ["text"],
    ),
    _fn(
        "desktop_key",
        "Press a key or key combination on your desktop (xdotool names), e.g. Return, Escape, "
        "ctrl+l, alt+F4, ctrl+shift+t. Several combinations may be separated by spaces.",
        {"keys": {"type": "string", "description": "Key combination(s), e.g. ctrl+l"}},
        ["keys"],
    ),
    _fn(
        "desktop_launch",
        "Start a GUI application on your desktop, detached (e.g. 'xfce4-terminal', "
        "'thunar ~/Downloads', 'libreoffice --calc report.xlsx'). Returns at once with the "
        "process id; use desktop_screenshot or desktop_windows to see it.",
        {"command": {"type": "string", "description": "Command line of the application to start."}},
        ["command"],
    ),
    _fn(
        "desktop_windows",
        "Manage desktop windows. list: ids and titles of open windows. activate: bring the "
        "window with the given id to the front. close: close it.",
        {
            "action": {"type": "string", "enum": ["list", "activate", "close"], "default": "list"},
            "id": {"type": "string", "description": "Window id from the list, e.g. 0x03400007 (for activate/close)."},
        },
    ),
]

TOOL_NAMES: list[str] = [t["function"]["name"] for t in PROGRAM_TOOLS]

TOOL_CLASS: dict[str, str] = {
    "shell_exec": "write",
    "shell_background": "write",
    "shell_job": "write",
    "file_read": "read",
    "file_write": "write",
    "file_edit": "write",
    "file_list": "read",
    "image_view": "read",
    "browser_navigate": "screen",
    "browser_snapshot": "screen",
    "browser_click": "screen",
    "browser_type": "screen",
    "browser_press": "screen",
    "browser_scroll": "screen",
    "browser_back": "screen",
    "browser_tabs": "screen",
    "browser_eval": "screen",
    "browser_wait": "screen",
    "desktop_screenshot": "screen",
    "desktop_click": "screen",
    "desktop_type": "screen",
    "desktop_key": "screen",
    "desktop_launch": "screen",
    "desktop_windows": "screen",
}

SCREEN_TOOLS: set[str] = {n for n in TOOL_NAMES if n.startswith(("browser_", "desktop_"))}

assert set(TOOL_CLASS) == set(TOOL_NAMES), "TOOL_CLASS must cover exactly PROGRAM_TOOLS"


def tool_spec(name: str) -> dict | None:
    """Return the schema entry for a program tool, or None."""
    for t in PROGRAM_TOOLS:
        if t["function"]["name"] == name:
            return t
    return None
