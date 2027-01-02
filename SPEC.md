# CYBERTRON — build contract

Self-hosted AI programs that each own a live Linux desktop. Runs locally: a **Windows** host shows the
GUI; one **Ubuntu 24.04 VM** (WSL2, Hyper-V, VMware, VirtualBox or Parallels) holds everything
else. Every program is a separate Linux account with its own XFCE desktop, Chrome and terminal. The
user watches each desktop live, takes control when needed, chats with programs, feeds them markdown
"brain" files, and points them at any OpenAI-compatible LLM endpoint (DeepSeek, a datacenter
vLLM/TGI/Ollama, etc.). Look: Tron — dark grid, glowing cyan + orange tracers.

This file is the single source of truth for cross-component interfaces. If you need to deviate,
keep the interface and note the deviation at the bottom under "Deviations".

## 0. Ground rules

- Ubuntu 24.04, Python 3.12, **apt packages only, no pip, no node, no build step**.
  Python deps: `python3-aiohttp` (3.9, HTTP+WS server and client). Stdlib for everything else
  (sqlite3, asyncio, hashlib/scrypt, secrets, json).
- Works on amd64 and arm64.
- Web UI: vanilla ES modules, no framework, no bundler, no CDN. CSP `default-src 'self'`, so
  **no inline scripts or inline style attributes** (set styles through classes or CSSOM in JS).
- Code is installed at `/opt/cybertron` (root-owned, world-readable). Layout == repo layout.
- Repo layout:

```
SPEC.md  README.md
docs/                         screenshots/ RELEASING.md releases/ (notes and limits of releases, §11)
common/cybertron_common/      toolspecs.py (program tool schemas), paths.py (constants below), release.py (§11)
server/cybertron/             control server package  (python3 -m cybertron)
programd/cybertron_programd/  per-program tool daemon  (python3 -m cybertron_programd)
web/                          index.html login.html css/tron.css js/*.js
vm/                           provision.sh gridctl cybertron-update (§12) systemd/*.service session/* nft/*
windows/                      Install-Cybertron.ps1 Start-Cybertron.ps1 README.md
scripts/                      mock_llm.py dev-parallels.sh make_release.py check_compat.py
tests/                        pytest (stdlib unittest style is fine; run with python3 -m pytest)
```

`PYTHONPATH=/opt/cybertron/common:/opt/cybertron/server:/opt/cybertron/programd`.

## 1. Machine layout (constants live in `cybertron_common/paths.py`)

| Thing | Value |
|---|---|
| Service user / group | `cybertron` / `cybertron` (runs the control server; NOT root) |
| Program Linux user | `program-<slug>`, home `/home/program-<slug>`, primary group `program-<slug>`, also in `cybertron-programs` |
| slug | `^[a-z][a-z0-9-]{0,23}$`, unique, derived from program name |
| Data dir | `/var/lib/cybertron` (0750 cybertron) — `grid.db`, `brain/shared/*.md`, `programs/<slug>/brain/*.md` |
| Config | `/etc/cybertron/cybertron.env` (`CYBERTRON_BIND=` `127.0.0.1` under WSL, `0.0.0.0` on any other VM; `CYBERTRON_PORT=7717`, `CYBERTRON_DATA=...`, `CYBERTRON_AUTH=none`, `CYBERTRON_ALLOW_FROM=<ips/cidrs>`; see §4.1. `CYBERTRON_WEB_UPDATES=on\|off`, no such line = off; see §12) |
| Setup token | `/etc/cybertron/setup-token` (0640 root:cybertron) — only with `CYBERTRON_AUTH=password`: needed once to set the admin password. Not created otherwise. |
| Layout record | `/etc/cybertron/layout` (0644 root): `2`. Written by `provision.sh` before anything else; see §8 |
| Version record | `/opt/cybertron/VERSION.json` (0644 root): what is installed. Written by `provision.sh` together with the code; see §9 |
| Updater | `/usr/local/lib/cybertron-update/current` (root): the updater, its checks and the release keys in force. State in `/var/lib/cybertron-update` (root; only `status.json` is readable by others). The version before the last upgrade: `/opt/cybertron.prev`. See §12 |
| Per-program config | `/etc/cybertron/programs/<slug>.conf` (0644): `DISPLAY_NUM=`, `CDP_PORT=`, `GEOMETRY=1440x900` |
| Per-program secrets env | `/run/cybertron-env/<slug>.env` (0640 root:program-<slug>, memory only): `KEY=value` lines for resources. `/etc/cybertron/programs/<slug>.env` stays, empty |
| Key of the stored secrets | `/run/cybertron-secrets/` (memory only): `host.key` from the launcher, or `local.key`; see §15 |
| Per-program run dir | `/run/cybertron/<slug>/` (2770 program-<slug>:cybertron) |
| VNC socket | `/run/cybertron/<slug>/vnc.sock` (0660) — Xtigervnc `-rfbunixpath`, no TCP listener, SecurityTypes None |
| programd socket | `/run/cybertron/<slug>/programd.sock` (0660) |
| Display | `:<DISPLAY_NUM>` — allocated by the server from 10 upward; `CDP_PORT = 9300 + DISPLAY_NUM` |
| Program state dir | `~/.cybertron/` — `terminal.log` (shell transcript), `chrome-profile/`, `inbox/` (user uploads) |
| systemd units | `cybertron.service`, `cybertron-desktop@<slug>.service`, `cybertron-programd@<slug>.service`, `cybertron-firewall.service`; `cybertron-update.service`, `cybertron-update-boot.service`, `cybertron-update-recover.service` (§12) |
| Server port | 7717 |

The LLM API key never leaves the server process: programs (which have a shell) cannot read it. The
LLM loop runs in the server; `programd` only executes tools as the program's user.

## 2. gridctl (root helper) — `vm/gridctl`, installed `/opt/cybertron/vm/gridctl`

Bash or Python, root-only, invoked by the server as `sudo -n /opt/cybertron/vm/gridctl <cmd> ...`
(sudoers rule: `cybertron ALL=(root) NOPASSWD: /opt/cybertron/vm/gridctl`). Validates every
argument strictly (slug regex, integers) — it is the privilege boundary. Exit 0 on success and
print one JSON object on stdout; non-zero and `{"error": "..."}` on failure.

| Command | Effect |
|---|---|
| `program-create <slug> <display_num> [on\|off]` | the optional third argument sets `INTERNET=` before the desktop first starts (default: keep the conf's value, `on` for a new program); create user/group/home, `.conf`, empty `.env`, run dir, XFCE defaults (Tron wallpaper/theme, panel, desktop launchers for Chrome + Terminal), enable+start desktop and programd units, firewall-sync. Idempotent. |
| `program-delete <slug>` | stop+disable units, kill the user's processes, `userdel -r`, remove conf/env/run dir, firewall-sync |
| `desktop-start|desktop-stop|desktop-restart <slug>` | start/stop/restart both units (desktop then programd) |
| `program-status <slug>` | `{"desktop":"active|inactive|failed|activating","programd":"...","display":N}` |
| `program-env <slug>` | replace `<slug>.env` with stdin (validated `^[A-Z_][A-Z0-9_]*=.*$` lines), restart programd |
| `secrets-status` | read-only: `{"store":"host|local|none|unknown","key_id","pending_id","replaceable":bool,"local":bool,"host":bool,"host_id","env":{slug:"run|etc|none"}}` (§15) |
| `secrets-key` | takes the key of the user's keystore from stdin into `/run`; as long as none is recorded, its id is written down first (`pending_id`) |
| `secrets-adopt <key id>` | the stored secrets use that key now: it is recorded, and the one of this machine, if there is one, is deleted |
| `secrets-settle` | the server says that nothing depends on the key of `pending_id`: the note goes, unless that key is in `/run` |
| `secrets-forget` | a new key, after the user gave up what cannot be read; where none can be made, the one of the keystore that is in `/run`, or none until a launcher brings one |
| `secrets-load` | `ExecStartPre` of the server: the key of this machine into `/run`, made when there is none yet |
| `program-sudo <slug> on|off` | add/remove `/etc/sudoers.d/cybertron-program-<slug>` (NOPASSWD ALL) |
| `program-internet <slug> on|off` | record in conf (`INTERNET=on|off`), firewall-sync |
| `program-localnet <slug>` | replace the program's local network allow-list with stdin (one entry per line, at most 16; see Deviations "Local network"), record in conf (`LOCALNET=a,b`), firewall-sync; exit 2 on an invalid entry, nothing changed |
| `firewall-sync` | rebuild nft table `inet cybertron` from all `.conf` files: (a) each `CDP_PORT` on loopback reachable only by that program's uid; (b) programs with `INTERNET=off` may only reach loopback; (c) program uids may not connect to the server port 7717 (programs do not need it: blocked for `cybertron-programs`), nor to port 11434 or the VNC/X11 TCP range. Any other port that one program opens on loopback **can** be reached by the others, also with `INTERNET=off` (which closes only the ports of name services on top of these): nft cannot match the owner of a listening socket; (d) the UI port restriction of §4.1 (chain `input`), from `cybertron.env`. |
| `access` | read-only: `{"auth","bind","port","restricted":bool,"allow_from":[..],"invalid":[..],"summary":str}` — who may reach the UI port (§4.1) |
| `allow-from-check <list>` | read-only: validate a `CYBERTRON_ALLOW_FROM` value strictly → `{"allow_from":"a,b","entries":[..]}`, exit 2 on an invalid entry |
| `update-policy` | read-only: `{"allowed":bool,"reason":str,"locked":bool,"can_switch":bool}`, may this grid be upgraded from the web (§12) |
| `update-web on\|off` | the switch "Upgrades from this page" (§12): writes `/etc/cybertron/web-updates`. `on` is refused while it is locked and while an upgrade works; `off` always works and waits for nothing |
| `feature-lock` | read-only: `{"locks":{"web-updates":bool,"gpu":bool,"sudo":bool}}` |
| `feature-lock <name> on\|off` | sets or removes a lock (`/etc/cybertron/lock-<name>`). Refused for the control server and for programs (`SUDO_UID`), which is a guard against mistakes and not a wall. `sudo on` is refused while a program has sudo, and makes `program-sudo … on` refuse |
| `update-wait <tag>` | writes `waiting` into `status.json`, with a deadline two hours from now that the caller cannot choose or extend → `{"state","tag","deadline"}` |
| `update-cancel` | ends that wait. Refused once the upgrade has started |
| `update-apply <tag>` | writes the tag for the updater and starts `cybertron-update.service`; returns at once |
| `storage-usage` | read-only: `{"programs":{slug:{"home","browser","inbox","temp","more":bool}}}` in bytes. `browser` and `inbox` are parts of `home`; `more` = it is at least that much; a program that could not be measured is missing |
| `gpu-link status\|off` | Use GPU (§14): `{"on":bool,"sudo_programs":[slug]}`; `off` ends the connection and waits for nothing |
| `gpu-link prepare <login user>` / `gpu-link on` | only for the computer's launcher: the folder for the socket; then the key on stdin. `on` is refused while `gpu` is locked or a program with sudo runs |
| `gpu-request put` / `gpu-request wait <1-50>` | one line from a closed list, on stdin, for the computer; `wait` takes it out (only the launcher) → `{"request":"..."}`, empty when there was none |
| `gpu-host-state offer\|beside\|progress` | only for the launcher: what the computer says about its GPU, one JSON object on stdin |
| `gpu-host-bundle` | only for the launcher: the signed files of an upgrade for the computer, as a tar file on stdout (no JSON) |
| `devices` | read-only: `{"rule":"on\|off\|unknown","private":bool,"checked_at","summary":str,"restart":[slug]}`, are GPUs and other devices closed for programs (§14). `restart`: desktops that still run with an older `/dev`. Under WSL also `"wsl":{"kept","libraries_off","gpu_off"}`, which is what `/etc/wsl.conf` says, not what is in effect |
| `devices-check` | tries both layers in a unit of its own and writes `/etc/cybertron/program-devices.json`; run by `provision.sh` |
| `devices-probe` | internal, the only command that runs without root: what `devices-check` starts in that unit |
| `list` | `{"programs":[{"slug":..,"display":..,"desktop":..,"programd":..,"sudo":bool}]}` |

`update-apply` also refuses while `grid.db-wal` is larger than 64 MiB (§4.6, Storage; only its size is looked at).
`storage-usage` walks each home folder and private temporary folder in a child that has the rights of that program and no
others: no link is followed, no file opened, one filesystem, at most 2 million entries and 64 levels for each program and
120 s for all, one call at a time. It prints numbers only, never a name of a file.

Desktop unit (`cybertron-desktop@.service`, `User=program-%i`, `PAMName=login`): runs
`/opt/cybertron/vm/session/desktop-session.sh %i` which starts
`Xtigervnc :N -geometry $GEOMETRY -depth 24 -SecurityTypes None -rfbunixpath .../vnc.sock -rfbunixmode 0660 -rfbport -1`
(verify the flag that disables the TCP listener on the real machine) then
`dbus-run-session -- startxfce4`. XFCE autostarts a terminal window titled "PROGRAM TERMINAL" running
`tail -n 200 -F ~/.cybertron/terminal.log`, so the user sees every shell command the program runs.
programd unit (`cybertron-programd@.service`, `User=program-%i`, `After=`/`BindsTo=` the desktop unit,
`EnvironmentFile=` both conf and env, `Environment=DISPLAY=:N` via a wrapper): runs
`python3 -m cybertron_programd --slug %i`.

Browser binary: amd64 → `google-chrome-stable` (official Google apt repo); arm64 → `chromium`
from `ppa:xtradeb/apps` (real deb, not snap). provision writes the chosen path to
`/etc/cybertron/browser` (single line); programd reads it.

## 3. programd — `python3 -m cybertron_programd --slug <slug>`

aiohttp server on the unix socket. JSON in/out.

- `GET /v1/health` → `{"ok":true,"slug":..,"display":":N","browser":"up|down"}`
- `POST /v1/tool` `{"call_id":str,"name":str,"args":{}}` →
  `{"ok":bool,"text":str,"images":[{"mime":"image/png","b64":str}],"meta":{}}`.
  `ok:false` puts the error in `text`. Never raises to the wire. `text` is capped at ~16 000
  chars (keep head+tail, mark the cut).
- `POST /v1/cancel` `{"call_id":str}` → kills the process group of a running shell call.
- `POST /v1/code` `{"call_id":str,"op":str,"args":{}}` → `{"ok":bool,"text":str,"meta":{},"changes":[..]}`: files and commands for the
  Code tab, as the program's own user. See Deviations "Code tab".
- `GET /v1/screenshot?max_width=640&format=jpeg` → image bytes (used for thumbnails).
- `GET /v1/files?path=` → `{"path":..,"entries":[{"name","type":"file|dir","size","mtime"}]}`;
  `GET /v1/file?path=` → bytes; `PUT /v1/file?path=` body bytes (default dir `~/.cybertron/inbox`).
- `POST /v1/clipboard` raw body, `text/plain` (UTF-8, ≤ 400 000 bytes) or an image (≤ 10 MiB) → sets the X
  clipboard: `{"ok":true,"size":int,"saved_path":str|null}`; see Deviations "Desktop paste".

- stdio MCP servers (`cybertron_programd/mcp.py`; see Deviations "MCP servers and shared resources").
  programd only starts the processes (as the program's user) and shuttles JSON-RPC lines; the protocol
  lives in the control server.
  - `POST /v1/mcp/start` `{"id":str,"command":str,"args":[str],"env":{K:V},"cwd":str}` →
    `{"ok":true,"id","pid","started":bool}` (idempotent while the same command line is alive;
    restarts a dead or changed one). No shell: `command` is looked up on PATH (plus `~/.local/bin`,
    `~/bin`), `cwd` is confined to the home. 400 `{"error"}` for a bad body or unknown command,
    409 when 8 servers already run.
  - `POST /v1/mcp/request` `{"id","send":[message],"wait_id":id|null,"timeout":seconds}` writes
    the messages (one JSON line each) and waits for the response with that id →
    `{"ok":true,"response":message|null,"messages":[other server messages],"timeout"?:true}`. It
    returns early with `response:null` when the server sent requests/notifications of its own;
    the caller answers them in the next call with the same `wait_id`. A dead server is HTTP 200
    `{"ok":false,"dead":true,"delivered":bool,"error","stderr","exit_code"}`.
  - `POST /v1/mcp/stop` `{"id"?}` → `{"ok":true,"stopped":n}` (no id: all).
    `GET /v1/mcp/status` → `{"ok":true,"max":8,"servers":[{"id","command","pid","alive","exit_code","started_at","error","stderr"}]}`.
  - Limits: 8 servers per program, 8 MiB per line (a longer one kills the server), stderr and
    non-JSON stdout kept in a 60-line ring buffer for error messages, process group SIGTERM
    then SIGKILL on stop and when programd exits.

Tool schemas (OpenAI function format) live in `cybertron_common/toolspecs.py` as
`PROGRAM_TOOLS: list[dict]` plus `TOOL_CLASS: dict[name, "read"|"write"|"screen"]` and
`SCREEN_TOOLS: set` (tools that act on the screen: every `browser_*` and `desktop_*`).
Implement exactly these:

| Tool | Args | Notes |
|---|---|---|
| `shell_exec` | `command`, `timeout_s`=120 (max 1800), `cwd`? | `bash -lc`; persistent cwd across calls; merged stdout+stderr; returns `exit code`, output; appends `$ command` + output to `terminal.log`; env includes `<slug>.env` |
| `shell_background` | `command` | detached; returns `job_id` |
| `shell_job` | `job_id`, `action`=`read|kill` | tail of job output / kill |
| `file_read` | `path`, `offset`?, `limit`? | text with line numbers; refuses binaries > 1 MB |
| `file_write` | `path`, `content` | creates parents |
| `file_edit` | `path`, `old`, `new`, `replace_all`? | exact-match replace; error if 0 or (>1 and not replace_all) |
| `file_list` | `path`? | |
| `image_view` | `path` | an image file for the model to look at: PNG/JPEG/GIF/WebP judged by content (not name), ≤ 10 MB; path resolved like `file_read`. Returns the picture in `images` plus text `<path>: <TYPE> image, <w>x<h> px, <n> bytes.` (class `read`, never needs approval) |
| `browser_navigate` | `url` | launches the browser on the program's desktop if needed (visible, maximized, `--remote-debugging-port=$CDP_PORT --remote-debugging-address=127.0.0.1 --user-data-dir=~/.cybertron/chrome-profile --no-first-run --no-default-browser-check`); returns a snapshot |
| `browser_snapshot` | — | url, title, tab list, numbered interactive elements `[12] button "Sign in"`, then visible page text (truncated). Refs are valid until the next navigation/snapshot. |
| `browser_click` | `ref` | real mouse events via CDP `Input.dispatchMouseEvent` at the element centre (scroll into view first); returns a fresh snapshot |
| `browser_type` | `ref`, `text`, `submit`? | focus, select-all, `Input.insertText`, optional Enter; fresh snapshot |
| `browser_press` | `key` | e.g. `Enter`, `Escape`, `Control+a` |
| `browser_scroll` | `direction`=`down|up`, `amount`? | |
| `browser_back` | — | |
| `browser_tabs` | `action`=`list|new|select|close`, `index`?, `url`? | |
| `browser_eval` | `js` | `Runtime.evaluate`, returns JSON result |
| `browser_wait` | `seconds`? `text`? | wait for time or for text to appear (max 30 s) |
| `desktop_screenshot` | — | PNG in `images` + text list of open windows (`wmctrl -l`) |
| `desktop_click` | `x`,`y`,`button`=`left`,`double`? | xdotool |
| `desktop_type` | `text` | xdotool type |
| `desktop_key` | `keys` | xdotool key, e.g. `ctrl+l` |
| `desktop_launch` | `command` | start a GUI app detached on the program's display |
| `desktop_windows` | `action`=`list|activate|close`, `id`? | wmctrl |

CDP is spoken directly over aiohttp websockets (no Playwright/Selenium).

## 4. Control server — `python3 -m cybertron`

aiohttp, single process, asyncio. SQLite at `$CYBERTRON_DATA/grid.db` (WAL). Serves `web/` at `/`
and noVNC ES modules from `/usr/share/novnc/` at `/novnc/` (apt `novnc`).

### 4.1 Auth

Setting `CYBERTRON_AUTH` (env / `cybertron.env`): `none` — the **default**, also when unset — or
`password`. Any other value is a startup error.

**`none`: there is no login.** The machine the UI runs on is already protected by its owner's own
sign-in, so the UI opens straight into the grid, on first run and ever after.

- Every request is the admin. No cookie is set or read, no session key or ticket is required
  (`POST /api/ticket` still issues one and `?ticket=` is ignored, so clients need no special
  case). Audit actor stays `user`.
- `GET /api/auth` → `{"setup_required":false,"authenticated":true,"auth":"none"}`.
- `POST /api/login|setup|password|logout` → `409` (`Login is disabled ...`).
- `/` always serves `index.html`. No setup token is read or generated.
- What replaces the password is **where the UI can be reached from**:
  - bind address loopback (`CYBERTRON_BIND=127.0.0.1`, what `provision.sh` writes under WSL;
    Windows reaches it through WSL localhost forwarding): nothing else to enforce;
  - any other bind address (`0.0.0.0` on every other VM): only loopback and the sources in
    `CYBERTRON_ALLOW_FROM` (comma separated IPs / CIDRs, strictly validated with `ipaddress`:
    an invalid entry allows nothing) may connect to the server port. Enforced twice:
    `gridctl firewall-sync` puts `iifname "lo" tcp dport P accept`, `ip saddr {..} tcp dport P
    accept`, `ip6 saddr {..} tcp dport P accept`, `tcp dport P drop comment "ui <digest>"` into
    chain `input` of table `inet cybertron` (`firewall-check` reloads when the digest of port +
    list no longer matches), and the server refuses other peers itself with `403` plain text
    (first middleware, every path). IPv6: `::1` only unless listed. Programs stay blocked from the
    port by the `skuid` rules in chain `output`: `fib daddr type local tcp dport P` (every
    address of this machine) and, because a port forward on the host hands a connection back
    with the host's (allowed) address as its source, `tcp dport P ... comment "ui-port any"`
    (that port number on any address). Both are required by `firewall-check`. These kernel
    rules are the ONLY thing that keeps a program off the UI: the server cannot tell a program's
    loopback connection from the admin's. Not covered: a host-side forward listening on a
    different port number (README, Security model).
  - a server bound to `127.0.0.1` also listens on `[::1]` (when IPv6 loopback exists and the
    port is free there; otherwise it logs an error and stays on IPv4), so that no other local
    program can answer `http://localhost:P`.
  - `provision.sh` writes `CYBERTRON_ALLOW_FROM` once, when the line does not exist yet: the SSH
    client it is run from (`SSH_CONNECTION`/`SSH_CLIENT`, also looked up in the environment of
    its parent processes because `sudo` drops them; `--allow-from-default <list>` overrides the
    detection), otherwise the directly connected RFC1918 IPv4 subnets (`ip -4 route show scope
    link`). An existing line is only replaced by `--allow-from <list>`. `--auth none|password`
    sets the mode (kept on re-runs; an env file without `CYBERTRON_AUTH` gets `none`, and under
    WSL its bind address becomes `127.0.0.1`). The end of the run prints `UI reachable from: ...`.
- These checks are the only browser-side protection and apply in **both** modes:
  - `Host` allow-list on every path (`421`), see Deviations;
  - every `/api/*` request, `GET`s, the SSE stream and the VNC WebSocket included: an `Origin`
    header, when present, must match `Host`, and a `Sec-Fetch-Site` header, when present, must be
    `same-origin` or `none` (`403` otherwise). The VNC WebSocket requires `Origin`; more than
    one `Origin` header is refused. A request with no `Origin` at all is accepted elsewhere on
    purpose (curl, scripts, same-origin `GET`s): a foreign page cannot send a mutating request
    without one, because the mandatory `X-Cybertron` header forces a CORS preflight (never
    answered: the server sends no `Access-Control-*` header) and CORS requests always carry
    `Origin`. `GET`/`HEAD` routes never change state (a foreign `<img>` can send those without
    `Origin` to a plain-http address); responses carry `Cross-Origin-Resource-Policy:
    same-origin` and `nosniff`, so they cannot be embedded or read either;
  - every mutating request must carry header `X-Cybertron: 1` (`403` otherwise).
- `GET /api/state` additionally returns the non-secret `"auth"`, `"bind"`, `"allow_from":[..]`.

**`password`: opt-in** (for people who open the UI to a LAN; `provision.sh --auth password`).

- First run: no admin password. `POST /api/setup {"token","password"}` (token = setup-token
  file content) sets it (scrypt). After that setup returns 409.
- `POST /api/login {"password"}` → cookie `cybertron_session` (HttpOnly, SameSite=Strict, 30 days,
  random 32 bytes, stored hashed). `POST /api/logout`.
- Every other `/api/*` route needs the cookie (401 JSON otherwise), plus the session key / ticket
  described under Deviations. `/api/login` and `/api/setup` do not need `X-Cybertron: 1`.
- Login rate limit: 5 failures / minute / IP → 429.
- `GET /api/auth` (no auth needed) → `{"setup_required":bool,"authenticated":bool,"auth":"password"}`.
- Unauthenticated requests for `/` get `login.html`.
- `CYBERTRON_ALLOW_FROM` only restricts when it is set (unset = any address that can reach the
  bind address).

### 4.2 Objects

```jsonc
// Provider (api_key is write-only)
{"id":1,"name":"DeepSeek","protocol":"openai|anthropic",   // wire protocol, default "openai"
 "base_url":"https://api.deepseek.com/v1","model":"deepseek-chat",
 "has_key":true,"headers":{},"verify_tls":true,"vision":false,"context_tokens":64000,
 "max_output_tokens":8192,"temperature":null,"extra_body":{},"is_default":true}

// Program
{"id":1,"slug":"scout","name":"Scout","role":"Research analyst","color":"cyan|orange|green|magenta|yellow|red",
 "provider_id":1,"model":null,                    // null = provider default
 "approval_mode":"auto|ask|outside",              // ask = confirm write/screen tools; outside = what can leave Cybertron (Deviations "Team templates")
 "template":{"id":"sales","role":"sales-lead","variant":"large|small","team_id":2,"lead":true}|null,   // made from a team template
 "allowed_tools":["shell_exec"],                  // "always allow" list used in ask mode
 "allow_sudo":false,"allow_internet":true,"max_steps":80,
 "local_network":["192.168.1.20:631"],            // home/office addresses it may reach (Deviations "Local network")
 "status":"offline|starting|idle|working|waiting_user|waiting_approval|paused|error",
 "status_detail":"",                              // e.g. current tool, or error text
 "desktop":"running|stopped|starting|failed","display":10,
 "position":1,                                    // place in the program list (ascending; gaps allowed)
 "avatar_version":"3f9c…"|null,                   // the program's picture (GET /api/programs/{id}/avatar); null = initials
 "control":"program|user","paused":false,
 "paused_by":["Coding"],                          // the paused units that cover it: it resumes with them (covered_by_unit)
 "own_paused":true|false|null,                    // is it paused also without them? null = no paused unit covers it
 "team_hold":"stopped|restart|failing"|null,      // messages from other programs wait until POST /api/teams/release
 "team_run":{"started_by":"message|outcome|answer","level":"read|full","chain_id":4,
             "from":[{"name":"Nova","kind":"question"}]}|null,      // while a message of another program makes it work, or
                                                                    // the user's answer to an item it put on their list;
                                                                    // from leaves out the word that such an item was closed
 "last_message":"preview text","last_activity_at":"ISO","created_at":"ISO"}

// Message (UI timeline entry; ids ascend)
{"id":12,"program_id":1,"run_id":5,"role":"user|assistant|tool|system",
 "kind":"text|tool_call|notice|question|error",
 "content":"markdown text","reasoning":"model thinking text or ''",
 "tool":{"call_id":"..","name":"shell_exec","args":{...},
         "status":"awaiting_approval|running|ok|error|denied|cancelled",
         "result":"truncated result text","has_image":true,"approval_id":3,
         "to":{"id":2,"slug":"atlas","name":"Atlas"}},                         // only kind=tool_call; "to" only when a message
                                                                               // to another program had to be approved
 "images":[{"id":4,"mime":"image/png","name":"photo.png","size":51234,"width":800,"height":600,
            "saved_path":"/home/program-x/.cybertron/inbox/chat-…-1.png"|null}],  // pictures the user attached; [] otherwise
 "origin":Origin|null,                            // of a tool call or a question
 "source":"user|routine|system|team","streaming":false,"created_at":"ISO"}   // team: in a run that another program's message started,
                                                                               // or the answer to an item (which itself is "user")

// Origin: the run has read messages of other programs, so what it asks for may come from them. null = it has read none
{"started_by":"user|routine|message|outcome|answer","always":false, // may the approval be for always?
 "messages":[{"name":"Nova","kind":"note|question|task|reply|outcome","message_id":7}]}

// Approval
{"id":3,"program_id":1,"message_id":12,"tool":"shell_exec","args":{...},"status":"pending|approved|denied|expired",
 "origin":Origin|null,"to":{"id","slug","name"}|null,"created_at":"ISO",     // to: who gets the message that is to be approved
 "can_always":true}                                       // false: "always" is refused for this call (409 never_always)

// Brain file
{"name":"IDENTITY.md","size":1200,"mode":"always|reference","enabled":true,"scope":"program|shared","updated_at":"ISO","writable_by_program":false,
 "audience":null}                                         // shared files only: null = every program, else [program id] ([] = none)

// Resource (per program, or shared: with every program or with the programs of its audience)
{"id":1,"name":"Build NAS","kind":"url|ssh|smb|api|database|note|mcp","location":"smb://nas/builds",
 "notes":"how/when to use it","env":{"NAS_USER":"..."},  // env values are returned as "" with env_keys list
 "env_keys":["NAS_USER"],"scope":"program|shared",
 "delivery":"program|server",                           // server: the program never gets the values (§15); in a PUT: absent = as it is
 "audience":null,                                         // shared resources only: null = every program, else [program id] ([] = none)
 "mcp":McpConfig}                                         // only when kind == "mcp"

// McpConfig (the "mcp" object of a Resource of kind "mcp")
{"transport":"http|stdio","enabled":true,"timeout_seconds":60,   // 5..600, per request
 "disabled_tools":["tool name as the server calls it"],
 // transport "http" (Streamable HTTP; the control server connects):
 "url":"https://mcp.example.com/mcp",                    // http/https only, no user:password@, no #fragment
 "headers":{"Authorization":""},"header_keys":["Authorization"],   // values are write-only, like env
 "verify_tls":true,
 // transport "stdio" (runs as the program's Linux user):
 "command":"npx","args":["-y","@scope/server"],          // one argument per item, no shell
 "env":{"API_TOKEN":""},"env_keys":["API_TOKEN"],        // only for this process; write-only
 "cwd":"projects/tools",                                 // optional, relative to the program's home (or ~/...)
 // read-only, ignored on PUT:
 "status":"ok|error|untested","last_error":"","fetched_at":"ISO|null",
 "server":{"name","version","protocol"}|null,
 "tools":[{"name","description","enabled":bool,"exposed_as":"mcp__<slug>__<tool>","note"?,"changed"?:true,"new"?:bool,"digest"?,"input_schema"?}],
 "tool_count":5,"dropped_tools":0,"slug":"server_slug",
 "changed_tools":["name"],                               // definition differs from the accepted one (Deviations "MCP tool pins")
 "state_program_id":1|null}                              // stdio only: the program whose instance the state above describes

// Routine
{"id":1,"program_id":1,"name":"Morning scan","schedule":"0 9 * * 1-5" | "every 30m","prompt":"..",
 "enabled":true,"last_run_at":"ISO|null","next_run_at":"ISO|null","last_status":"ok|error|null"}
```

### 4.3 HTTP API (all JSON; errors are `{"error":"message"}` with a 4xx/5xx status)

Errors about program teams that the UI has to react to differently also have a `code`:
`{"error":"message","code":"stale_revision"}`. Every other error keeps the form above, also on the team routes. A
client shows the text in every case, and treats a missing or unknown code as an ordinary error.

| code | status | when |
|---|---|---|
| `stale_revision` | 409 | the organisation has changed since the revision the request is based on |
| `unit_loop` | 409 | units would contain each other |
| `manager_loop` | 409 | programs would manage each other, directly or through others |
| `unit_not_empty` | 409 | a unit with units below it is to be deleted |
| `limit_reached` | 409 | too many units, levels or rules |
| `reach_changed` | 409 | the fingerprint that was shown is no longer true, or the pair no longer needs a confirmation |
| `not_available` | 409 | messages are to be switched on in a version without a page that shows them (`teams.UI_AVAILABLE`) |
| `open_routes` | 409 | messages are to be switched on without `accept_open_routes` while programs can still reach each other in other ways |
| `covered_by_unit` | 409 | a program is to resume, but a unit that covers it is paused |
| `always_refused` | 403 | "always" for an approval in a run where it is not offered (`Origin.always`) |
| `escalation_closed` | 409 | an item on the user's list is to be answered or closed, and it has been answered or closed already |

```
GET  /api/auth | POST /api/setup | POST /api/login | POST /api/logout
GET  /api/state                         → {"version","kill":bool,"programs":[Program],"providers":[Provider],"pending_approvals":[Approval],"browser":"chrome|chromium","hostname","speech":Speech,
                                           "teams":{"enabled":bool,"needs_you":int}}
GET  /api/settings                      → {"speech":Speech}   grid-wide preferences (server/cybertron/api_speech.py)
PUT  /api/settings {"speech":{..}}      partial: only the fields sent change → {"speech":Speech}; publishes settings.updated.
                                        Speech = {"engine":"browser|provider","provider_id":int|null,"model":str,"language":str}.
                                        400 = engine "provider" without a provider, an unknown provider, a Claude-protocol
                                        provider (no transcription API), a language that is not a BCP-47 tag (en, en-US;
                                        "" = automatic), a model over 200 chars, an unknown setting. "" model = "whisper-1".
                                        Stored in the settings table: speech_engine, speech_provider_id, speech_model,
                                        speech_language. Audited as settings.update.
POST /api/transcribe                    raw audio body, Content-Type = the recording's type (audio/webm, audio/ogg,
                                          audio/mp4, audio/mpeg, audio/wav, audio/flac; codecs parameter allowed),
                                          ≤ 25 MB (read by this route; the app-wide body limit is 4 MB) → {"text":str}.
                                        Forwards to {provider base_url}/audio/transcriptions as multipart/form-data
                                          (file "speech.<ext>", model, language = first part of the tag when set,
                                          response_format json) with the provider's key, headers, verify_tls and the
                                          portguard check, like chat requests (llm.transcribe; 120 s timeout).
                                        400 empty body, 413 too large, 415 not audio, 409 engine is "browser" / no provider
                                          chosen / it no longer exists / it is Claude-protocol; 502 the provider failed
                                          (404/405/501 → "This provider does not offer speech to text", 401/403 → check its
                                          API key, unreachable, TLS), 504 no answer in time. Never 401 for a provider error.
                                        The audio stays in memory for the request; neither it nor the text is logged,
                                          audited or stored. Same session, CSRF header and Origin/Host checks as every /api route.
POST /api/kill {"on":bool}              → kill switch: stops every run, refuses new ones while on
GET  /api/host                          → {"platform":"lima|wsl|linux","cpus":int|null,"load":[1m,5m,15m]|null,
                                           "memory":{"total_mb","available_mb","used_pct"},"swap":{"total_mb","used_mb"},
                                           "disks":[{"label":"system|data","total_gb","free_gb","used_pct"}],
                                           "programs_running":int,"pressure":{"memory":bool,"disk":bool,"cpu":bool}}
                                        Usage of the grid machine (server/cybertron/hostinfo.py): /proc/meminfo,
                                        os.cpu_count, os.getloadavg, os.statvfs of / (and of the data dir when it
                                        is another device); no subprocess, cached 5 s; a missing source is null.
                                        No paths or host names. pressure: memory < 15 % or < 768 MB available;
                                        disk < 10 % or < 3 GB free; cpu 5-min load > 1.5 x cpus. Same auth and
                                        Origin/Host checks as every /api route. Not part of /api/state.

GET  /api/update                        → {"installed":{"version","platform":"lima|wsl|linux","launcher":{"kind","version"}|null,
                                           "commit","source","installed_at","released_at" (each null when not recorded)},
                                           "policy":{"allowed":bool,"reason":str,"locked":bool,"can_switch":bool},"last_check":Check|null,
                                           "launcher":{"kind","version":str|null,"wanted":str|null,"command"}|null,
                                           "running":[{"id","name","status","queued":int}],
                                           "storage":{"empty_bytes":int,"first":bool},"status":UpdateStatus}
                                        storage: empty space that would be in the backup (0 when it is little), and whether it
                                        is given back first.
                                        Settings > Updates (server/cybertron/api_update.py, §12). Sends nothing to the
                                        internet. policy.can_switch = the page shows the switch (POST /api/update/web);
                                        false when locked, or when there is no updater. gridctl is asked for the policy at most every 5 s. launcher = the one on
                                        the Mac or PC when it is older than the newest release wants, or unknown.
                                        running = the programs with a run.
POST /api/update/check {}               asks GitHub for the newest release and checks its signature → {"last_check":Check}
                                        Check = {"at","outcome","message","tag"?,"version"?,"notes"?,"released_at"?,"expires_at"?}
                                        outcome: "available"; "current", "older", "none" (no release), "expired", "replay",
                                          "future" (the newest release cannot be confirmed), "manual" (by hand only),
                                          "no_key". In last_check also "error", the message of a check that answered with one
                                          of these. It is in plain words; what the system reported is only in the server's log.
                                        409 = not genuine, not made for this grid, or the files that say what this grid trusts
                                          cannot be read; 502 = the check could not be made (GitHub was not reached, its
                                          certificate or answer could not be used, ssh-keygen is missing).
                                        Also 409 during an upgrade or another check, 429 within 10 s of the last one.
POST /api/update/apply {"tag","confirm":true,"running":"refuse|wait|stop"}  → 202 {"status":UpdateStatus}
                                        tag = the one the last check offered. Default "refuse": 409 while programs work;
                                          "wait" = start when they have finished, "stop" = stop them now.
                                        400 no confirmation, a malformed tag or another value of running, 403 upgrades are
                                          switched off, 409 another tag, or an upgrade waits or runs already, 502 gridctl
                                          could not start it.
POST /api/update/web {"on":bool,"confirm":true}  the switch "Upgrades from this page" (§12) → {"policy":Policy}. confirm only for on;
                                        400 without it, 403 when locked, 409 while an upgrade works. Off always works
GET  /api/features                      → {"locks":{"web-updates","gpu","sudo": bool}|null}: what somebody has locked on this computer
POST /api/update/cancel {}              ends a wait → {"status":UpdateStatus}; 409 when none waits or the upgrade has started,
                                          502 gridctl could not cancel it
GET  /api/update/status                 → UpdateStatus = {"state","active":bool,"frozen":bool,"interrupted":bool,
                                           "installed":version,"warnings":[str],"details":[str],"lines":[str]} and, when known,
                                           "tag","version","from_version","started_at","finished_at","message","requested_at",
                                           "deadline","heartbeat"; while waiting "resumed":bool,"starts_in":seconds,"running",
                                           "preparing":"space|tidying|" (§4.6, Storage);
                                           "command" for root when interrupted (starts the recovery), or never begun or "starting"
                                           for more than a minute (shows the updater's log); "web_upgrades":bool = policy.allowed
                                           when it was last asked for, so that another open page follows the switch.
                                           details: what message and warnings leave out, §12. The page folds it away.
                                           state: "none", "waiting", "cancelled", "starting", one of §12, or "unknown" = an
                                           upgrade is going on, but status.json cannot be read.
                                        Polled: there is no SSE event, because the server restarts in the middle.

GET  /api/storage                       → StorageStatus = {"database":{"bytes","free_bytes","wal_bytes","converted":bool,
                                           "mode":"steps|full","worth_it":bool},"disk":{"free_bytes","total_bytes"},
                                           "copies":{"previous_bytes","replaced_bytes"},"measured":{"at","programs":[{"id","slug",
                                           "name","text","details","details_count","pictures","pictures_count","attached",
                                           "attached_count","mind","approvals","brain","imports","home":{"home","browser","inbox",
                                           "temp","more"}|null}],"shared_brain","homes_error"}|null,"measuring":bool,
                                           "measure_error","settings":{"auto":bool,"limit":bool,"limit_mb":50|100|250|500},
                                           "job":{"id","kind":"compact|cleanup|limit","mode","phase","automatic","done","total",
                                           "seconds","stoppable","stopping"}|null,"owed":bool,"results":[..],
                                           "cannot":{"measure","cleanup","limit","compact"}}
                                        Settings > Storage (server/cybertron/storage.py, §4.6). cannot: why not, in plain words,
                                        "" = it can be done. results: what ended last, in memory only.
POST /api/storage/measure|compact|stop {}   → 202 (stop: 200) StorageStatus
POST /api/storage/preview {"days":{"details"?,"pictures"?,"attached"?: int},"programs":null|[id]}, or {"limit_mb":n}
                                        counts, changes nothing → {"plan","kind","choice","totals":{what:{"count","bytes"}},
                                        "bytes","programs":[{"id","name","busy","details","pictures","attached"}]}
POST /api/storage/cleanup {"plan","compact":bool}, POST /api/storage/limit {"plan"}   → 202 StorageStatus
                                        does what the preview with this plan has shown, and never more. 409 with
                                        "code":"plan_gone" when it is older than 10 minutes or not known.
PUT  /api/storage/settings {"auto"?,"limit"?,"limit_mb"?}   → StorageStatus. Switching the limit on, or lowering it while it is on,
                                        is 409: it removes something, so it takes a preview and its plan.

GET/POST /api/providers                 PUT/DELETE /api/providers/{id}
POST /api/providers/{id}/test           → {"ok":bool,"detail":"reply text or error","latency_ms":int,"tools_ok":bool}
GET  /api/providers/{id}/models         → {"models":["..."]}   (GET {base_url}/models; [] on failure)

GET/POST /api/programs                  POST body: {"name","role","color","provider_id","model","approval_mode","identity"?,"brain_review"?: bool}
                                        Every program list (this one, /api/state) is in list order: position, then id. A new program goes last.
PUT  /api/programs/order {"order":[id,..]}  → {"programs":[Program] in the new order}; order = every program id exactly once, saved
                                          atomically as positions 1..n. 400 = not a list of ids / an id twice,
                                          409 = not the current set of programs (one was added or removed meanwhile).
GET/PUT/DELETE /api/programs/{id}       PUT accepts any of the editable Program fields (incl. allow_sudo, allow_internet, local_network → gridctl; host_gpu_tools, §14)
GET/PUT/DELETE /api/programs/{id}/avatar   the program's picture, shown instead of the initials (never given to the model).
                                        PUT: raw body, PNG/JPEG/WebP by content (not GIF/SVG), ≤ 200 KB, ≤ 512×512 px
                                          → {"ok":true,"program":Program}; 400 = not acceptable, 413 = too large.
                                        DELETE → {"ok":true,"program":Program} (initials again; no picture is fine).
                                        GET: the bytes, ETag = avatar_version, If-None-Match → 304; 404 = none.
POST /api/programs/{id}/desktop {"action":"start|stop|restart"}
POST /api/programs/{id}/control {"holder":"user|program"}
POST /api/programs/{id}/clipboard       puts the user's clipboard on the desktop's: {"text"} (JSON, ≤ 400 000 bytes of
                                          UTF-8) or a raw image body (Content-Type image/png|jpeg|gif|webp, type
                                          judged by content, ≤ 10 MiB) → {"ok":true,"type":mime,"size":int,
                                          "saved_path":str|null} (the image's copy in the inbox). 409 = the user does
                                          not have control, 400 = empty, NUL, not Unicode / not an acceptable image,
                                          413 = too large, 415 = another type, 503 = desktop not running.
GET  /api/programs/{id}/vnc             WebSocket (binary) ↔ vnc.sock, raw RFB byte proxy; cookie auth
GET  /api/programs/{id}/screenshot      JPEG thumbnail (proxied from programd, cached ≥2 s); 503 if desktop down

GET  /api/programs/{id}/messages?before=<id>&limit=100  → {"messages":[Message] ascending,"has_more":bool}
POST /api/programs/{id}/messages {"text"}  → {"message":Message}; starts a run, or is delivered to the
                                          running run at its next step (steering). Answers a pending question.
                                          With pictures: multipart/form-data, field "text" (may be empty) and
                                          1-8 parts "image" (PNG/JPEG/GIF/WebP by content, ≤ 10 MB each) →
                                          {"message","attachments":{"count","saved","vision","seen","note"}}; see
                                          Deviations "Pictures".
POST /api/programs/{id}/model-test {}   → {"ok","tools_ok","detail","latency_ms","provider_id":int|null,"provider_name","model","override":bool}
                                          the provider test with the provider and model a run would use; see
                                          Deviations "Model choice and local setup"
POST /api/programs/{id}/stop            stop current run (cancel LLM stream + running tool)
POST /api/programs/{id}/pause | /resume  paused programs finish nothing new until resumed; /resume (and PUT "paused":false) →
                                          409 covered_by_unit while a paused unit covers it
POST /api/programs/{id}/reset           new conversation (history cleared, brain kept)
GET  /api/programs/{id}/messages/{mid}/image  PNG of a screenshot tool result (or the picture of an image_view call)
GET  /api/programs/{id}/messages/{mid}/images/{iid}  one picture the user attached to that message

GET  /api/approvals                     → {"approvals":[Approval pending]}
POST /api/approvals/{id} {"decision":"approve|deny","always":bool}

GET  /api/programs/{id}/brain           → {"files":[BrainFile (program + the shared files shared with it)],"always_chars":int,"budget_chars":48000}
GET  /api/programs/{id}/brain/{name}    → {"name","content","mode","enabled"}
PUT  /api/programs/{id}/brain/{name} {"content"?, "mode"?, "enabled"?}  (create or update; name ^[A-Za-z0-9._ -]{1,80}\.md$)
DELETE /api/programs/{id}/brain/{name}
GET/PUT/DELETE /api/brain/shared[/{name}]   same shapes (+ "audience"; PUT also takes {"audience"?}); a shared file applies to the programs of its audience
PUT  /api/brain/shared/{name}/audience {"audience": null | [program id]}  who the file is shared with → BrainFile + "content"; 400 bad/unknown ids, 404 no file
POST /api/programs/{id}/brain/import?filename=<name>.zip  raw zip body (application/zip, ≤ 50 MB) → {"archive","imported":[{"name","source","chars"}],
POST /api/brain/shared/import?filename=<name>.zip        "skipped":[{"source","reason"}],"delivered":bool}; 400 = refused archive, 413 = too large
POST /api/programs/{id}/brain/review    start the brain structure review run now → {"ok":true,"message":Message}; 409 if busy or kill switch on,
                                          also if a run that another program has started begins meanwhile

GET/PUT /api/programs/{id}/resources    PUT {"resources":[Resource]} replaces the program's list (env "" = keep existing value)
                                        → {"resources":[own],"shared":[the shared ones shared with this program, read-only here]}
GET/PUT /api/resources/shared           same, for the shared resources (each with "audience"; a PUT item may carry "audience",
                                        without it the stored one is kept) → {"resources":[..],"warnings"?:[str]}
PUT  /api/resources/shared/{rid}/audience {"audience": null | [program id]}  who it is shared with; env files rewritten at once
                                        → same as GET /api/resources/shared (+ "warnings"); 400 bad/unknown ids or stdio limit, 404
POST /api/programs/{id}/resources/{rid}/mcp/test        connect to an MCP server (own or shared with it) as that program, list its tools, cache them (404 for a shared one not shared with it)
POST /api/resources/shared/{rid}/mcp/test[?program=<id>]  same for a shared one; ?program is required for transport "stdio"; 403 when not shared with that program
                                        → {"ok":bool,"server":{"name","version","protocol"}|null,"tools":[..],"error":str|null,"resource":Resource}
POST /api/programs/{id}/resources/{rid}/mcp/accept      accept the changed definitions shown, body {"digests":{name: digest}}; 409 when one changed again
POST /api/resources/shared/{rid}/mcp/accept             same for a shared one (a command server: each instance whose pending definition is the one shown)
                                        → {"ok":true,"accepted":[name],"resource":Resource}

GET  /api/secrets                       → {"state":"ready|plain|locked","store","message","unreadable":[{"kind":"provider|resource","id","name","fields":[..]}],"lost":[same]}
POST /api/secrets/reset                 {"confirm":true}: remove what cannot be read, so that it can be entered again → same
POST /api/secrets/seen                  {}: the user has read "lost" → same
                                        what would store a secret without a key: 503 {"error","code":"secrets_locked"}

GET/POST /api/programs/{id}/routines    PUT/DELETE /api/routines/{id}     POST /api/routines/{id}/run
GET  /api/programs/{id}/files?path=     GET /api/programs/{id}/file?path=  PUT /api/programs/{id}/file?path= (upload, raw body, ≤ 200 MB)

GET  /api/teams                         the organisation of the programs (server/cybertron/api_teams.py, Deviations "Program teams")
                                        → {"revision":int,"enabled":bool,"available":bool,"problem":str|null,"needs_you":int,
                                           "units":[{"id","parent_id":int|null,"name","purpose","manager_id":int|null,
                                             "template":"managers_peers|managers|none","position","member_ids":[id],"report_ids":[id]}],
                                           "rules":[{"id","effect":"allow|deny","from":Side,"to":Side,"kinds":[kind],"all_kinds":bool,
                                             "created_at","readable":bool}],
                                           "confirmations":{"open":[Waiting|Pass],"given":[{"type":"reach|pass","program_ids","names","confirmed_at",
                                             "valid":bool, and for a pass "carrier_id","carrier_name"}]},
                                           "paused_unit_ids":[id],"held":[{"program_id","reason":"stopped|restart|failing"}],
                                           "unclear":[{"program_id","what":"access|environment"}],
                                           "exposure":[{"program_id","origin_ids":[id]}],
                                           "escalations":[Escalation],          // open, and answered ones whose answer waits for the program
                                           "activity":{"runs_last_hour","runs_last_day","model_calls_last_day","reached":[name of a limit]},
                                           "limits":{name:{"value","default","min","max"}},
                                           "usage":{"units","max_units","max_levels","rules","max_rules"}}
                                        Side = {"kind":"program|unit","id":int}; kind = note | question | task | reply
                                        Waiting = {"type":"reach","program_ids":[low,high],"names","models":[str|null,..],
                                          "differs":[{"what","values":[of low, of high]}],
                                          "provider_changed":[{"program_id","from":{"protocol","address"}|null,"to":{..}}],
                                          "fingerprint":str,"lapsed":bool,"passes_needed":[Pass]}; what = internet | sudo (bool),
                                          local_network | mcp ([str]), approval ("auto|ask"), provider ({"protocol","address"}),
                                          tools ([{"resource_id","name"}]), credentials ([{"resource_id","name","variables":[str]}])
                                        Pass = {"type":"pass","program_ids":[low,high],"names","carrier_id","carrier_name",
                                          "reason":"denied|confirm","fingerprint":str,"lapsed"?:bool,"blocks"?:bool}
                                          blocks: a message that was sent already waits for this pass; only such a pass counts in needs_you
                                        exposure: whose text a program has ever read. origin_ids of a deleted program are gone.
                                        Escalation = {"id","program_id":int|null,"program_name","chain_id","subject","text",
                                          "state":"open|answered|delivered|closed","reason":str|null,"read_only":bool,"allow_work":bool,
                                          "answer":str|null,"origins":[{"id","name"}],"other_exposure":int,"waits_for":str|null,
                                          "created_at","answered_at","ended_at"}: an item that a program which oversees others has put
                                          on the user's list (team_escalate). subject and text are what the program wrote, never
                                          more. read_only: it was written in a run that a question started, or in the run for the
                                          answer to such an item, so the answer starts a run that can only look things up, unless the
                                          user allows work, each time anew. origins: whose messages
                                          that run and the program's earlier runs in the chain had opened; other_exposure: of how
                                          many more programs it has ever read something, also passed on by others. waits_for:
                                          why an answer has not reached the program yet. reason (closed only): closed (by the user) |
                                          expired | user | kill | stopped | reset | deleted | sender | chain |
                                          request (the request it was written for has expired).
                                        needs_you also counts the items in state open.
                                        unclear: a change of what the program can get at has failed, so nobody knows whether it was made.
                                          Nothing is delivered to it or from it until the change has been made again.
                                        problem: what cannot be read, or that messages could not be put in order after a start or when the
                                          kill switch was switched off. Nothing is sent or delivered until then; tried again every 30 s.
                                        enabled = messages are on; available = they can be switched on in this version. A rule with
                                        "readable":false shows what is stored, with "kinds":[].
GET  /api/teams/links                   → {"enabled","problem","links":[{"from":id,"to":id,"kinds":[kind],"from_model","to_model"}]}: every
                                          pair that may talk once messages are on
GET  /api/teams/links?from=<id>&to=<id> → {"from","to","from_model","to_model","enabled","answers":[{"kind","ok":bool,"reason","text","rule_id":int|null,
                                          "unit_id":int|null,"origin_id":int|null}]}: one answer per kind, for what a message could carry
                                          at this moment; 404 = no such program
                                        reason = allowed | denied | not_allowed | confirm | passed_on (text of origin_id) | same_program |
                                          unreadable
POST /api/teams/changes {"revision","changes":[Change],"dry_run"?:bool}   1-200 changes, all of them or none
                                        → {"revision","dry_run","changed":bool,"enabled","problem","created":{"unit_ids","rule_ids"},
                                           "links":{"gained":[Link],"lost":[Link]},"waiting":[Waiting],"requests_ending":[MessageHead],
                                           "messages_blocked":[MessageHead],"passes_needed":[Pass],"passes_left_out":bool,
                                           "pausing":[id],"resuming":[id]}
                                        pausing, resuming: programs that the change pauses or frees, because a paused unit covers them
                                          from now on, or no longer. One that the user has paused by itself is in neither.
                                        requests_ending, messages_blocked: also what ends because it was passed on for one of them.
                                        created is empty after a dry_run. MessageHead = {"id","chain_id","kind","from_name","to_name"}
                                        Change = {"op":"unit.add","name","purpose"?,"parent_id"?,"manager_id"?,"template"?,"member_ids"?}
                                          | {"op":"unit.update","id", any of name, purpose, parent_id, manager_id, template, position}
                                          | {"op":"unit.delete","id"} | {"op":"unit.starter"}
                                          | {"op":"member.add|member.remove","unit_id","program_id"}
                                          | {"op":"rule.add","effect","from":Side,"to":Side,"kinds"} | {"op":"rule.delete","id"}
                                          | {"op":"cut","from":Side,"to":Side} | {"op":"confirmation.revoke","program_ids":[id,id]}
                                          | {"op":"pass.give","program_ids":[id,id],"carrier_id","fingerprint"}
                                          | {"op":"pass.revoke","program_ids":[id,id],"carrier_id"}
                                        A cut is made whatever the revision. Passes that come with cuts only are given if the revision is the
                                        current one and the fingerprint is true, and are left out otherwise ("passes_left_out").
                                        name 1-60 and purpose up to 400 characters, one line each; characters nobody sees are removed. position
                                        0-10000; at most 64 member_ids; kinds may be left out of a deny rule (= everything).
                                        400 = a malformed change, 404 = an unknown program, unit or rule, or nothing to revoke.
PUT  /api/teams/settings {"revision"?,"enabled"?,"limits"?:{name:int|null},"dry_run"?,"accept_open_routes"?}
                                        → {"revision","dry_run","changed","enabled","available","limits"}; "enabled":true needs the revision and, while
                                        there are open routes, "accept_open_routes":true (else 409 open_routes). Its dry run has in addition "links"
                                        (as GET /api/teams/links) and "open_routes":[{"id","title","text"}], and needs no acceptance.
                                        limits: null = back to the default; they need the revision, "enabled":false alone does not.
POST /api/teams/reach {"pairs"?:[{"program_ids":[id,id],"fingerprint"}],"passes"?:[{"program_ids":[id,id],"carrier_id","fingerprint"}]}
                                        confirm up to 2016 pairs that wait, and give up to 2000 passes, all of it or nothing
                                        → {"revision","confirmed":[[low,high]],"links":{"gained":[Link]},"passes"?:[{"carrier","program_ids"}]};
                                          what is confirmed or given already is not an error and not in the answer
POST /api/teams/units/{id}/pause | /resume   the unit, its manager and everything below it → {"revision","changed","paused_program_ids"}
GET  /api/teams/messages?before=&limit=50&unit=&program=&kind=&state=&chain=   newest first → {"messages":[TeamMessage],"has_more":bool}
                                        TeamMessage = {"id","chain_id","hop","level":"read|full"|null,"kind":"note|question|task|reply|outcome",
                                          "from":{"id":int|null,"slug","name","model"}|null,"to":{..},"reply_to":int|null,"subject","text",
                                          "may_carry_text_of":[{"id","name"}],"state","reason":str|null,"attempts","created_at","opened_at","ended_at"}
                                        from is null for an outcome, which the server writes. Names and models are those of the moment it was
                                        sent; id is null once the program is deleted. program = its name then, or its slug. limit 1-200.
                                        An outcome with "reply_to":null tells a program that an item on the user's list expired or was
                                        closed by the user.
                                        level: of a request, the level of the run it starts; of a reply or an outcome, that of the run
                                        it goes back to; of a note, that of the run that wrote it (null = a version that did not record it).
                                        state = waiting | opened, or how it ended: a request answered | done | failed | declined | unanswered |
                                          undelivered | expired | cancelled | stopped; a note, reply or outcome undelivered | expired | blocked
GET  /api/teams/chains/{id}             → {"id","state":"open|done|closed","reason","started_by","program_id","program_name","created_at",
                                          "messages":[TeamMessage],"runs":[{"id","run_id","kind":"own|wake","started_by","program_id",
                                          "program_name","level","hop","model_calls","outcome","created_at","started_at","ended_at",
                                          "opened_message_ids":[id]}],"escalations":[Escalation]}   (all its items, also ended ones;
                                          a run with "started_by":"answer" brings the user's answer to one of them)
POST /api/teams/chains/{id}/stop        end everything in it → the chain as above
POST /api/teams/release {"program_id"?} deliver messages again to this program, or to all that are held → {"released":[id]}
POST /api/teams/escalations/{id}/answer {"text","allow_work"?:bool}   the user's answer to an open item → Escalation ("answered").
                                        text: 1-8000 characters after cleaning, like a message. allow_work: the run that gets the
                                        answer may use all tools of the program also where the item is read_only. The answer waits in
                                        the item until the program is free, and then starts a run of its own; it never answers a
                                        question that the program has asked in its chat. 400 = no text, or allow_work is not a
                                        bool; 404 = no such item; 409 escalation_closed = not open any more
POST /api/teams/escalations/{id}/close  close an item without an answer, or with one the program has not got yet → Escalation
                                        ("closed"); the program is told in its inbox. 409 escalation_closed = delivered or closed already

GET  /api/gpu …                         Use GPU, see 14
GET  /api/programs/{id}/code            → {"sessions":[CodeSession],"models":[CodeModel],"default":CodeModel|null,"min_context_tokens":64000,
                                          "default_folder":"code","rules":[CodeRule],"heavy_coding":bool,"coding_role":bool}     see Deviations "Code tab"
                                        coding_role = it has a role of a ready-made team that gets Heavy coding when the team is made
                                        CodeModel = {"provider_id","provider_name","protocol","model","context_tokens":int|null,"assumed":bool,
                                          "fits":true|false|null,"is_default"}; null = not known
                                        CodeRule = {"action":"read|edit|shell|*","pattern":str,"effect":"allow|ask|deny"}; the last that fits counts
PUT  /api/programs/{id}/code/rules {"rules":[CodeRule],"was"?:[CodeRule]}   409 changed when they are not "was" any more; at most 100 → {"rules"}
PUT  /api/programs/{id}/code/settings {"heavy_coding":bool}   the switch, off at first; off also stops a session at work → {"heavy_coding"}
GET  /api/programs/{id}/code/file?path= → {"path","text","size","binary","truncated","version":str|null}: at most 512 KiB of a file in the home
                                          folder; version null = cannot be edited (not UTF-8 text, or cut)
PUT  /api/programs/{id}/code/file {"path","text","version":str|null}   null = a new file; at most 1,000,000 characters → {"path","version","size"};
                                          409 changed = not the version that is there now
POST /api/programs/{id}/code/sessions {"folder"?,"mode"?:"build|plan","provider_id"?,"model"?,"accept_unknown_context"?}   → 201 {"session"}
                                        409 with a code: context_too_small, context_unknown (only without accept_unknown_context), no_model, heavy_off
GET  /api/programs/{id}/code/sessions/{sid}?before=   → {"session","messages":[CodeMessage],"more":bool,"changes":[{"path","status":"added|changed|deleted","updated_at"}]}
                                        the newest 300 messages, oldest first; before = older than this id
                                        CodeSession = {"id","program_id","title","folder","mode","provider_id","model",
                                          "status":"idle|working|waiting_approval|paused|error","status_detail","todos":[{"text","status":"open|doing|done"}],
                                          "prompt_tokens","completion_tokens","created_at","updated_at"}
                                        CodeMessage = {"id","session_id","role","kind":"text|tool|notice|error","content","reasoning","tool":{..}|null,
                                          "streaming","created_at"}
PUT  /api/programs/{id}/code/sessions/{sid} {"title"?,"mode"?,"provider_id"?,"model"?,"accept_unknown_context"?}   same codes → {"session"}
DELETE /api/programs/{id}/code/sessions/{sid}   stops it first; files stay → {"ok":true}
POST /api/programs/{id}/code/sessions/{sid}/messages {"text"}   → 202; while it works: read after the current step. 409 busy = another session of
                                          this program works; 409 heavy_off
POST /api/programs/{id}/code/sessions/{sid}/stop   → {"ok":true}
GET  /api/programs/{id}/code/sessions/{sid}/diff?path=   → {"path","status","known":bool,"hunks":[{"old","new","lines":[[" |-|+",text]]}],"added","removed","cut"}
GET  /api/templates                     the ready-made teams (server/cybertron/api_templates.py, Deviations "Team templates")
                                        → {"problem":str|null,"signature":{"state":"signed|unsigned|unverified|bad","text","fingerprint"},"version",
                                           "groups":[{"id","label"}],"teams":[{"id","name","short","icon","group","description","internet",
                                             "sample_request","roles":[{"id","title","summary","lead","checker","optional","vision",
                                             "checks_in_small","variants":["large","small"]}],"counts":{"large","small"},"edited":int,
                                             "fit":{"large":Level,"small":Level},"in_use":int}],"programs":{"free","max"},
                                           "hooks":{"code_tab":{"available":true,"teams":[id],"roles":{template id:[role id]}}}}
                                        problem = why no team is offered; teams is empty then. Level = good | warn | none (no provider)
POST /api/templates/{id}/fit            {"variant":"large|small","resources":Resources,"optional":[role id]}
                                        → {"level","summary","roles":[{"id","title","provider_id","provider_name","model","level","reasons":[text],
                                           "need_tokens","context_tokens"}],"programs":{"needed","free","ok"}}
                                        Resources = {"default":{"provider_id":int|null,"model":str|null},"roles":{role id:the same}}
GET  /api/templates/{id}/files?variant= → {"files":[{"path","kind":"role|team|common","role","title","size","edited","default_changed"}]}
GET  /api/templates/file?path=          → {"path","title","content","default","edited","default_changed","updated_at"}
PUT  /api/templates/file                {"path","content"} → the same; at most 40,000 characters. POST /api/templates/file/reset {"path"} → the same
POST /api/templates/{id}/teams          {"variant","name","resources","internet","optional","place":"group"|null|unit id} → 202 {"team":MadeTeam}
GET  /api/templates/teams               → {"teams":[MadeTeam]}   MadeTeam = {"id","template","variant","version","name","unit_id","program_ids",
                                           "state":"making|ready|failed","done","total","current","detail","created_at","ended_at",
                                           "coding":[{"program_id","on"}]}   the programs with a coding role, and whether Heavy coding is on now
POST /api/templates/{id}/trial          {"variant","resources","optional","request"} → 202 {"trial":Trial}   GET /api/templates/trial → {"trial":Trial|null}
POST /api/templates/trial/stop          → {"trial":Trial|null}   Trial = {"id","template","variant","state":"running|done|stopped|failed","detail",
                                           "steps":[{"role","title","label","state":"waiting|running|done|failed","text","provider_name","model"}]}
GET  /api/programs/{id}/instructions    → {"template":{"id","name","variant","role","title","team_id"}|null,"files":[{"name","title","source",
                                           "state":"default|edited|missing","default_changed","size"}]}
GET  /api/programs/{id}/instructions/{name}   → {"name","title","content","default":str|null,"state","default_changed"}
POST /api/programs/{id}/instructions/{name}/reset   → the same. Saving a file: PUT /api/programs/{id}/brain/{name}

GET  /api/audit?limit=200&before=&actor=&action=   → {"entries":[{"id","at","actor":"user|program:<slug>|system","action","detail"}]}
                                        newest first; before = older than this id, action=team also finds team.send
GET  /api/events                        SSE, see 4.4
```

### 4.4 SSE `/api/events`

`event: <type>` / `data: <json>`; heartbeat comment every 15 s. Types:

| type | data |
|---|---|
| `program.updated` | `{"program":Program}` |
| `program.deleted` | `{"id":int}` |
| `programs.reordered` | `{"order":[id,..]}` (the whole list, first to last; Program.position = index + 1) |
| `message.created` | `{"message":Message}` |
| `message.delta` | `{"program_id","message_id","field":"content|reasoning","text":"appended chunk"}` |
| `message.updated` | `{"message":Message}` (also sent when streaming ends, tool status changes) |
| `approval.created` / `approval.resolved` | `{"approval":Approval}` |
| `grid.updated` | `{"kill":bool}` |
| `providers.updated` | `{}` |
| `settings.updated` | `{"speech":Speech}` (after PUT /api/settings) |
| `secrets.updated` | `{"state"}`: GET /api/secrets has changed |
| `brain.updated` | `{"program_id":int|null}` |
| `resources.updated` | `{"program_id":int|null}` (null: the shared list; also sent when an MCP server's cached tool list or error changes) |
| `storage.updated` | `{"programs":[id,..]}`: a clean-up has removed pictures or details of these programs; their messages have to be loaded again |
| `gpu.updated` | `{}` (something that GET /api/gpu shows has changed; the page fetches it) |
| `code.session` / `code.session_deleted` | `{"program_id","session":CodeSession}` / `{"program_id","session_id"}` |
| `code.message` | `{"program_id","message":CodeMessage}` (new, or changed) |
| `code.delta` | `{"program_id","session_id","message_id","field":"content|reasoning","text","offset"}` |
| `code.changes` | `{"program_id","session_id"}` (the list of changed files is different) |
| `code.settings` | `{"program_id","heavy_coding":bool}` |
| `team.message` | `{"id","chain_id","from_id","to_id","kind","state"}`: a message is new or its state has changed. No text; the page fetches it |
| `team.chain` | `{"id","state":"open|done|closed"}` |
| `teams.updated` | `{"revision":int,"enabled":bool,"needs_you":int}` (something that GET /api/teams shows has changed, also through a program, provider or MCP server; not for a new name of a program, which `program.updated` tells, nor for `exposure`, which changes with `team.message`, nor for `activity`, which changes with every call of a model) |
| `template.team` | `{"team":MadeTeam}`: a team is being made, is ready, or could not be made |
| `template.trial` | `{"trial":Trial}`: the whole test drive, at most once a second while a text grows |

### 4.5 Database schema (owner: `server/cybertron/db.py`; everyone uses it as written)

`db.py` exposes `Database(path)` with `q(sql, params=()) -> list[dict]`, `one(sql, params=()) -> dict|None`,
`x(sql, params=()) -> int` (lastrowid/rowcount), `tx()` context manager, and creates this schema:

```sql
-- secrets (api_key, headers, env, and headers and env in mcp) are tokens of secretbox.py: §15
settings(key TEXT PRIMARY KEY, value TEXT);                 -- admin_pw, kill, schema_version, speech_* (api_speech.py),
                                                            -- secrets_* (vault.py, secret_guard.py),
                                                            -- team_enabled, team_revision, team_limits (teams.py),
                                                            -- team_counter (team_messages.py),
                                                            -- update_seen, update_wait_end, update_result (api_update.py),
                                                            -- storage_auto, storage_tool_limit, storage_tool_limit_mb (storage.py),
                                                            -- gpu_was_on, gpu_was_version, gpu_session, gpu_cancel_owed (gpu.py)
sessions(token_hash TEXT PRIMARY KEY, created_at TEXT, expires_at TEXT);
providers(id INTEGER PRIMARY KEY, name TEXT, base_url TEXT, api_key TEXT, model TEXT, headers TEXT,
          verify_tls INTEGER, vision INTEGER, context_tokens INTEGER, max_output_tokens INTEGER,
          temperature REAL, extra_body TEXT, is_default INTEGER, protocol TEXT DEFAULT 'openai');
programs(id INTEGER PRIMARY KEY, slug TEXT UNIQUE, name TEXT, role TEXT, color TEXT, provider_id INTEGER,
     model TEXT, approval_mode TEXT, allowed_tools TEXT, allow_sudo INTEGER, allow_internet INTEGER, local_network TEXT,
     max_steps INTEGER, display INTEGER UNIQUE, paused INTEGER, created_at TEXT, last_activity_at TEXT,
     host_gpu_tools INTEGER,                                -- may it ask for work on the computer's GPU (§14); NULL = no
     brain_review TEXT DEFAULT 'off',                       -- first-start brain review: off | pending | done
     position INTEGER,                                      -- place in the program list, ascending (ties: id)
     avatar_version TEXT,                                   -- = program_avatars.version of its picture; NULL = none
     outside_cards INTEGER);                                -- 1, always with approval_mode 'ask' = the choice "outside"
program_avatars(program_id INTEGER PRIMARY KEY, mime TEXT, data BLOB, version TEXT, updated_at TEXT);
                                                            -- the program's picture (one per program, deleted with it)
messages(id INTEGER PRIMARY KEY, program_id INTEGER, run_id INTEGER, role TEXT, kind TEXT, content TEXT,
         reasoning TEXT, tool TEXT, source TEXT, image BLOB, created_at TEXT);  -- image: the one picture of a tool call
message_images(id INTEGER PRIMARY KEY AUTOINCREMENT, message_id INTEGER, program_id INTEGER, position INTEGER, mime TEXT,
         name TEXT, path TEXT, size INTEGER, width INTEGER, height INTEGER, data BLOB, created_at TEXT);
                                                            -- pictures a user attached to a message; path = where in the inbox (NULL: not saved)
history(id INTEGER PRIMARY KEY, program_id INTEGER, run_id INTEGER, msg TEXT, created_at TEXT);  -- LLM-format message JSON, in order
runs(id INTEGER PRIMARY KEY, program_id INTEGER, source TEXT, status TEXT, steps INTEGER, started_at TEXT,
     ended_at TEXT, error TEXT, prompt_tokens INTEGER, completion_tokens INTEGER);
approvals(id INTEGER PRIMARY KEY, program_id INTEGER, message_id INTEGER, tool TEXT, args TEXT, status TEXT, created_at TEXT);
brain_meta(program_id INTEGER, name TEXT, mode TEXT, enabled INTEGER, PRIMARY KEY(program_id, name));  -- program_id 0 = shared
resources(id INTEGER PRIMARY KEY, program_id INTEGER, name TEXT, kind TEXT, location TEXT, notes TEXT, env TEXT,
          mcp TEXT, mcp_state TEXT,   -- program_id 0 = shared; mcp = McpConfig incl. secrets (JSON), mcp_state = tool cache (JSON)
          delivery TEXT);             -- NULL = program; server = the program never gets the values of env (§15)
routines(id INTEGER PRIMARY KEY, program_id INTEGER, name TEXT, schedule TEXT, prompt TEXT, enabled INTEGER,
         last_run_at TEXT, next_run_at TEXT, last_status TEXT);
audit(id INTEGER PRIMARY KEY, at TEXT, actor TEXT, action TEXT, detail TEXT);
shared_audience(kind TEXT, ref TEXT, program_ids TEXT, PRIMARY KEY(kind, ref));
          -- who a shared item is shared with: kind 'brain' (ref = file name) | 'resource' (ref = resource id);
          -- no row = every program; program_ids = JSON list of program ids ([] = none). See Deviations "Audience of shared items".
-- Program teams (teams.py; Deviations "Program teams"). No REFERENCES and no triggers: an older version, which does
-- not know these tables, must be able to delete a program. Columns are only ever added.
team_programs(program_id INTEGER PRIMARY KEY, slug TEXT, created_at TEXT, own_paused INTEGER, hold TEXT);
          -- which program an id means, because SQLite gives the highest id out again; own_paused = programs.paused from
          -- before a paused unit covered it (NULL: none does); hold = stopped | restart | failing: no deliveries
team_units(id INTEGER PRIMARY KEY AUTOINCREMENT, parent_id INTEGER, name TEXT, purpose TEXT, manager_id INTEGER,
          template TEXT, paused INTEGER DEFAULT 0, position INTEGER, created_at TEXT);
team_members(unit_id INTEGER, program_id INTEGER, PRIMARY KEY(unit_id, program_id));
team_rules(id INTEGER PRIMARY KEY AUTOINCREMENT, effect TEXT, from_kind TEXT, from_id INTEGER, to_kind TEXT, to_id INTEGER,
          kinds TEXT, created_at TEXT);   -- from_kind, to_kind: program | unit; kinds = JSON list, '*' = all (deny rules only)
team_reach(low_id INTEGER, high_id INTEGER, fingerprint TEXT, confirmed_at TEXT, PRIMARY KEY(low_id, high_id));
          -- a pair of programs that differ in reach, lower id first; confirmed_at NULL = asked for, not confirmed
-- Messages between programs (team_messages.py)
team_links(low_id INTEGER, high_id INTEGER, providers TEXT, noted_at TEXT, PRIMARY KEY(low_id, high_id));
          -- protocol and address of both providers when the user last allowed or confirmed this link (JSON)
team_chains(id INTEGER PRIMARY KEY AUTOINCREMENT, started_by TEXT, program_id INTEGER, program_name TEXT, state TEXT,
          reason TEXT, created_at TEXT);                                -- everything that one request sets off
team_runs(id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER, kind TEXT, started_by TEXT, chain_id INTEGER, program_id INTEGER,
          program_name TEXT, level TEXT, hop INTEGER, charged_to INTEGER, model_calls INTEGER DEFAULT 0, named TEXT,
          user_wrote INTEGER DEFAULT 0, outcome TEXT, created_at TEXT, started_at TEXT, ended_at TEXT);
          -- wake: started by a message. own: any other run, once it has read or sent one. outcome NULL = not ended
team_messages(id INTEGER PRIMARY KEY AUTOINCREMENT, chain_id INTEGER, hop INTEGER, level TEXT, reply_level TEXT, kind TEXT,
          from_id INTEGER, from_slug TEXT, from_name TEXT, from_model TEXT, from_run INTEGER, to_id INTEGER, to_slug TEXT,
          to_name TEXT, to_model TEXT, reply_to INTEGER, subject TEXT, body TEXT, via TEXT, state TEXT, reason TEXT,
          quiet INTEGER DEFAULT 0, attempts INTEGER DEFAULT 0, failures INTEGER DEFAULT 0, sent_no INTEGER, opened_no INTEGER,
          created_at TEXT, opened_at TEXT, ended_at TEXT);              -- via = ids of the programs whose text it may carry;
          -- level of a note = that of the run that wrote it (NULL from a version that did not record it: counts as read);
          -- reply_level = the level at which the answer to a request comes back. Both are the level of the item that was
          -- answered, where the user's answer to an item has started the run
team_opened(team_run_id INTEGER, message_id INTEGER, PRIMARY KEY(team_run_id, message_id));     -- what a run has read
team_exposure(program_id INTEGER, origin_id INTEGER, since TEXT, PRIMARY KEY(program_id, origin_id));
          -- whose text a program has ever read; ends only when one of the two is deleted
team_passes(low_id INTEGER, high_id INTEGER, carrier_id INTEGER, fingerprint TEXT, given_at TEXT,
          PRIMARY KEY(low_id, high_id, carrier_id));                    -- given_at NULL = asked for, not given
team_known(program_id INTEGER PRIMARY KEY, slug TEXT, created_at TEXT); -- like team_programs, for these tables
team_escalations(id INTEGER PRIMARY KEY AUTOINCREMENT, program_id INTEGER, program_name TEXT, program_created TEXT,
          team_run_id INTEGER, chain_id INTEGER, level TEXT, hop INTEGER, requests TEXT, subject TEXT, body TEXT, origins TEXT,
          state TEXT, reason TEXT, answer TEXT, allow_work INTEGER DEFAULT 0, answer_run INTEGER, told_by INTEGER,
          sent_no INTEGER, created_at TEXT, answered_at TEXT, ended_at TEXT);
          -- the user's list: what a program that oversees others has put on it. state open | answered | delivered | closed;
          -- level = that of the run that wrote it (of the item it answers, if an answer started that run); hop = one more
          -- than that run's (1 from a run of the program's own); requests = the requests of its chain and level that the
          -- program had opened and not finished (JSON list of ids);
          -- origins = [[program id, its created_at]] whose messages it had read; answer_run = the team_runs row that is to
          -- bring the answer; told_by = the outcome in team_messages that tells the program of an item without an answer
gpu_jobs(job TEXT PRIMARY KEY, program_slug TEXT, program_created TEXT, program_name TEXT, tool TEXT, name TEXT, model TEXT,
         state TEXT, approval TEXT, digest TEXT, detail TEXT, created_at TEXT, updated_at TEXT);    -- which job is whose (§14)
         -- state `sending`, with the approval's id in `job`: the service's answer is not known yet
gpu_unit_budgets(unit_id INTEGER PRIMARY KEY, hours_per_week REAL, updated_at TEXT);   -- GPU hours of a unit in 7 days; no row = none
gpu_unit_hours(approval TEXT PRIMARY KEY, unit_id INTEGER, tool TEXT, state TEXT, estimate REAL, used REAL, unsure REAL, looked_at TEXT,
         created_at TEXT, ended_at TEXT);
          -- one row per job that was approved for a unit, in seconds. ended_at NULL = it waits or runs, and the estimate counts;
          -- afterwards `used` counts, for 7 days. Rows go 30 days after the end
-- Code tab (code_store.py)
code_sessions(id INTEGER PRIMARY KEY AUTOINCREMENT, program_id INTEGER, slug TEXT, program_created TEXT, title TEXT, folder TEXT,
          mode TEXT, provider_id INTEGER, model TEXT, accepted TEXT, status TEXT, detail TEXT, todos TEXT,
          prompt_tokens INTEGER DEFAULT 0, completion_tokens INTEGER DEFAULT 0, created_at TEXT, updated_at TEXT);
          -- accepted = the model whose unknown context size the user has accepted
code_messages(id INTEGER PRIMARY KEY AUTOINCREMENT, session_id INTEGER, role TEXT, kind TEXT, content TEXT, reasoning TEXT, tool TEXT,
          created_at TEXT, unread INTEGER DEFAULT 0);                   -- what the user sees; unread = not given to the model yet
code_history(id INTEGER PRIMARY KEY AUTOINCREMENT, session_id INTEGER, msg TEXT);       -- what the model gets
code_changes(id INTEGER PRIMARY KEY AUTOINCREMENT, session_id INTEGER, path TEXT, existed INTEGER, is_there INTEGER, old_text TEXT,
          new_text TEXT, updated_at TEXT, UNIQUE(session_id, path));    -- before the session, and now
code_rules(program_id INTEGER PRIMARY KEY, slug TEXT, program_created TEXT, rules TEXT);
code_settings(program_id INTEGER PRIMARY KEY, slug TEXT, program_created TEXT, heavy INTEGER DEFAULT 0, later TEXT, watch TEXT);
          -- later = changed files that something runs later, until a card for the network has shown them
-- Team templates (team_templates.py). No REFERENCES, for the same reason as above
team_template_edits(path TEXT PRIMARY KEY, content TEXT, base_sha TEXT, updated_at TEXT);
          -- the user's version of a shipped file; base_sha = the default it started from
team_template_teams(id INTEGER PRIMARY KEY AUTOINCREMENT, template TEXT, variant TEXT, version INTEGER, name TEXT, unit_id INTEGER,
          state TEXT, detail TEXT, plan TEXT, created_at TEXT, ended_at TEXT);   -- state making | ready | failed; plan = JSON
team_template_programs(program_id INTEGER PRIMARY KEY, slug TEXT, created_at TEXT, team_id INTEGER, template TEXT, variant TEXT,
          role TEXT, lead INTEGER);                                     -- counts only while slug and created_at fit the program
team_template_files(program_id INTEGER, name TEXT, source TEXT, sha TEXT, PRIMARY KEY(program_id, name));
          -- the brain files a program got; sha = SHA-256 of the shipped text, source 'generated' = your-team.md
```

JSON columns: `headers`, `extra_body`, `allowed_tools`, `tool`, `msg`, `args`, `env`.

### 4.6 Internal split of the server (two builders work in parallel on these)

**Foundation** (`app.py`, `__main__.py`, `db.py`, `auth.py`, `events.py`, `api_*.py`, `programs.py`,
`brain.py`, `gridctl.py`, `programd_client.py`, `vnc.py`, `audit.py`, `serialize.py`):

```python
class Ctx:                      # app["ctx"]; built in app.py
    db: Database
    events: EventBus            # events.publish(type: str, data: dict)
    brain: BrainStore           # list(program_id) / read(program_id, name) / write(program_id, name, content, by_program=False) / shared variants
    programd: ProgramdClient    # await call_tool(slug, call_id, name, args, timeout) -> dict ; await cancel(slug, call_id) ; await health(slug) ; await screenshot(slug, max_width)
    gridctl: Gridctl            # await run("program-create", slug, str(display)) -> dict
    programs: ProgramService    # get(program_id) -> Program dict (serialized, incl. live status); publish(program_id) emits program.updated
    teams: TeamService          # units, rules and who may send what to whom (teams.py); refresh() after a change of reach
    team_messages: TeamMessages # storing, delivering and stopping messages between programs (team_messages.py)
    code: CodeService           # the coding agent of the Code tab (code_agent.py); busy(), halt(), stop_program(), owns()/resolve() for its cards,
                                # coding_roles()/coding_programs() for the ready-made teams
    runtime: "Runtime"          # set by app.py after constructing Runtime(ctx)
    audit: Audit                # audit.log(actor, action, detail)
    updates: Updates            # upgrades from the web (§12): hold() -> why no new work may start, "" = it may; frozen() -> bool
    data_dir: pathlib.Path
serialize.message(row) -> Message dict ; serialize.approval(row) ; serialize.provider(row)
```

**Storage** (`storage.py`, `storage_data.py`, `storage_limit.py`, `storage_shrink.py`, `api_storage.py`; `ctx.storage`). The
schema is the same as before, so an older version can use the database, and a rollback puts it back as always.
- *Cleaning up* touches three things only: the details of tool steps, pictures from tools, pictures the user attached. The
  row of a message is never deleted. A tool card keeps its name, its status and the first 200 characters of each long text,
  and gets the key `trimmed` (`{"why","at","args","result"}`, lengths before); a picture becomes NULL, and `Message.images`
  says `"removed":true` for it. `history`, which the model is sent, is not touched, and neither are the newest 3 pictures
  from tools, nor an attached picture that `history` still refers to. A program with a run, also a waiting or paused one, is
  skipped and named. What a preview has counted is the most that is removed: a row that has changed, or a conversation that
  was reset in between, ends it (`changed`). The values of stored secrets are taken out of a card before it is shortened: of one
  that is cut in two, nothing could find the rest later. So while the secrets are `locked` (§15) no card is shortened.
- *Giving space back*: `storage_shrink.py`, a child process, has three modes. `steps` is `incremental_vacuum` in small pieces.
  `full` is one `VACUUM`, which also converts a file from before this feature; only the user starts it, never an upgrade and never
  the server by itself. `finish` copies the write-ahead file back afterwards. New files are made with
  `auto_vacuum=INCREMENTAL`. Automatic `steps` (setting `storage_auto`, on by default) run while no program works: after a
  clean-up, at a look every minute, and before the backup of an upgrade.
- *During `full`* SQLite holds the write lock, so new work, and every route that changes something, answers 409 with the
  reason, as during an upgrade (`maintenance()`). What has to be written all the same (a login, the kill switch, an audit row
  that no longer fits in memory) ends the copying first: `Database.before_write` kills the child, and nothing is lost.
- *Free space*: `full` needs room for two copies of the data that stays, plus what has to stay free; if that is missing it does
  not start, and it ends when the space runs out.
- *`owed`*: after `full` the write-ahead file is as large as the database, and a rollback would read all of it. While it is
  larger than 64 MiB no upgrade starts, neither from the page nor through `gridctl`. If the server stops then, it does not copy the
  file back while closing (`SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE`); the next start goes on with it in the background.
- *Stored secrets*: `full` waits for an env file that is being written, and for what looks after the key (§15), because a write follows
  both and would end it.
- *Limit for tool details* (off by default): after a tool step that takes a program over its limit, the oldest cards are shortened
  until it is below 90 % of it, at most 20 cards after each step, never the newest 50.

`ProgramService` asks `ctx.runtime.status(program_id)` for the live part of a Program
(`status`, `status_detail`, `control`) and gridctl/programd health for `desktop`.

**Runtime** (`runtime.py`, `llm.py`, `prompt.py`, `tools_server.py`, `scheduler.py`, `compact.py`):

```python
class Runtime:
    def __init__(self, ctx): ...
    async def start(self): ...                 # resume scheduler; mark interrupted runs
    async def close(self): ...
    def status(self, program_id) -> dict       # {"status","status_detail","control"}
    async def submit(self, program_id, text, source="user") -> dict  # returns the created Message row (serialized)
    async def stop(self, program_id): ...
    async def set_paused(self, program_id, paused: bool): ...
    async def set_control(self, program_id, holder: str): ...  # "user"|"program"
    async def resolve_approval(self, approval_id, decision, always=False): ...
    async def reset(self, program_id): ...
    async def set_kill(self, on: bool): ...
    async def program_deleted(self, program_id): ...
    async def test_provider(self, provider_row) -> dict      # for POST /api/providers/{id}/test
    async def test_program_model(self, program_id) -> dict   # for POST /api/programs/{id}/model-test
    async def list_models(self, provider_row) -> list[str]
    async def run_routine(self, routine_id): ...
    def held(self) -> str                      # ctx.updates.hold(): new work is refused (HoldError → 409)
    def busy_programs(self) -> list[dict]      # those with a run, also a waiting or paused one: {"id","name","status","queued"}
    def start_queued(self): ...                # after a hold: start what was queued meanwhile
    # for team_messages.py and teams.py
    def is_free(self, program_id) -> bool      # no run and nothing queued
    def start_team_run(self, program_id, team_run, text, chat, answer=None) -> bool   # a run that begins with a notice of the
                                               # server, or (answer = id of the item) with the user's answer to an item
    def stop_team_run(self, program_id, team_run, why): ...
    def team_run_of(self, program_id) -> int | None
    def pauses_changed(self, flags): ...       # programs.paused was changed for a whole unit
```

Runtime writes `messages`, `history`, `runs`, `approvals` rows itself and publishes the SSE events
for them. Foundation routes only call the methods above for anything run-related.

### 4.7 Agent loop behaviour (Runtime)

- One run at a time per program; user messages while running are queued and injected before the next
  LLM call (steering). Different programs run concurrently.
- Request: OpenAI Chat Completions, `POST {base_url}/chat/completions`, `stream:true`,
  `stream_options:{"include_usage":true}`, `tools` = PROGRAM_TOOLS + server tools, merged with
  provider `extra_body`. `Authorization: Bearer <key>` only when a key is set. Honour `verify_tls`.
  Retries with backoff on 429/5xx/connection errors (3 tries). Tolerate providers that send
  tool-call arguments in one chunk or many, omit `usage`, or return non-streaming JSON.
  A provider with `protocol: "anthropic"` is reached through the native Messages API instead
  (`llm_anthropic.py`; Deviations "Provider protocols"); everything above the client is the same.
- **DeepSeek/“reasoning” models**: collect `delta.reasoning_content` (also `delta.reasoning`)
  into `Message.reasoning`. Within one run, send `reasoning_content` back on assistant messages
  that carry `tool_calls`; strip it from earlier runs. Strip `<think>…</think>` blocks from
  content into reasoning for models that inline them.
- Server tools: `brain_read{name}`, `brain_search{query}`, `memory_write{content, mode:"append|replace"}`
  (writes the program's `MEMORY.md`, cap 24 000 chars), `ask_user{question}` (status `waiting_user`,
  resumes when the user sends the next message — which becomes the tool result),
  `request_human{reason}` (asks the user to take control of the desktop, e.g. to sign in or solve
  a CAPTCHA; resumes when control returns to the program).
- System prompt (`prompt.py`): base operating rules; program name/role; environment facts (Ubuntu
  24.04, user, home, display size, browser, sudo yes/no, internet yes/no, date); how to use
  browser snapshot refs; brain files with mode `always` in full (shared first, then program,
  `IDENTITY.md` first, `MEMORY.md` last), then an index of `reference` files (name, size, first
  heading) to open with `brain_read`; resources (name, kind, location, notes, env var NAMES only).
  Shared files and resources count only when shared with the program (Deviations "Audience of shared items").
  Budget: `always` content beyond 48 000 chars is demoted to reference for that run.
- Screen control: while `control == "user"`, every tool in `SCREEN_TOOLS` is refused with
  "A human has control of the desktop…"; shell/file tools still work. When control returns the
  next screen tool result is prefixed with "Note: a human just used the desktop; re-inspect it".
- Approvals (`approval_mode == "ask"`): tools with `TOOL_CLASS` `write` or `screen` (except
  `browser_snapshot`, `browser_wait`, `desktop_screenshot`, `browser_scroll`, `desktop_windows` list)
  and the server tool `memory_write` (it changes what the program is told in every later run)
  need approval unless in `allowed_tools`; create Approval, status `waiting_approval`, wait (no
  timeout while the UI is the only client; expire after 24 h). `always:true` adds the tool to the
  program's `allowed_tools`. Deny → tool result "Denied by the user." and the run continues.
  `approval_mode == "outside"`: which calls get a card is in Deviations "Team templates".
- Vision: if provider `vision`, a tool result with images is followed by a `user` message holding
  the image (`image_url` data URI); keep only the 3 most recent images in the request. Otherwise
  images are dropped from the LLM request (still stored for the UI). Pictures the user attaches
  and the `image_view` tool follow the same rule; see Deviations "Pictures".
- Context: estimate tokens as chars/3.5. When history exceeds 75 % of `context_tokens`, replace
  the oldest turns with an LLM-written summary (`compact.py`); old tool results are clipped to
  2 000 chars first. Never split an assistant tool_calls message from its tool results.
- Limits: `max_steps` LLM calls per run → notice message and stop. Tool timeout default 180 s
  (shell uses its own `timeout_s` + 15). Unknown tool / bad JSON args → error tool result, continue.
- Stop: cancels the stream and the running tool (`programd.cancel`), closes dangling tool_calls in
  history with a "cancelled" tool result so the transcript stays valid.
- Crash safety: on server start, runs left `running` are marked `interrupted`, dangling tool
  calls closed, programs return to `idle`.
- Kill switch on: all runs stopped; `submit` raises (API returns 409); routines skipped.
- Routines (`scheduler.py`): 5-field cron (`*`, lists, ranges, steps) and `every <N>(m|h|d)`;
  fire `submit(program_id, prompt, source="routine")`; skipped while paused/kill.
- Every tool call, approval decision, control change and config change goes to `audit`.
- Secrets: what a program gets of them, `secret_http_request`, and how they are taken out of texts: §15.
- Messages between programs: a program with a link gets `team_directory`, `team_send`, `team_inbox` and `team_reply`, and the
  section "Your team" in its prompt. One that may give a task also gets `team_task`, `team_tasks` and `team_cancel`, and one
  that has direct reports `team_tasks` and `team_escalate`. Everything a run may do because of them: Deviations "Messages
  between programs" and "Managers: tasks and the user's list".
- MCP tools (`mcp.py`, `ctx.mcp`): each run adds the tools of the program's enabled MCP servers (own,
  then the shared ones shared with it) to `tools`, named `mcp__<server-slug>__<tool>`; details under Deviations
  "MCP servers and shared resources".

## 5. Web UI (`web/`)

Single page, Tron look (see `web/css/tron.css` seed tokens below). Layout:

```
┌ topbar: ◆ CYBERTRON · grid status · [TEAMS n] [GRID VIEW] [SETTINGS] ............. [KILL] ┐
│ sidebar (260px)      │ centre                               │ computer pane (resizable)   │
│  search              │  header: avatar name role status     │  "<NAME>'S COMPUTER" ● LIVE │
│  program list:       │  tabs: CHAT · BRAIN · RESOURCES ·    │  [TAKE CONTROL]/[HAND BACK] │
│   avatar name status │        ROUTINES·FILES·CODE·SETTINGS │  [fullscreen] [restart] [x] │
│   last message       │  chat timeline (markdown, thinking   │  live desktop (noVNC canvas,│
│  [+ NEW PROGRAM]     │   blocks, tool cards, approval cards)│   scaled to fit, view-only  │
│                      │  composer  [STOP] [PAUSE]            │   until Take control)       │
└──────────────────────┴──────────────────────────────────────┴─────────────────────────────┘
```

- **Desktop**: `import RFB from '/novnc/core/rfb.js'`; connect to
  `ws(s)://host/api/programs/{id}/vnc`; `scaleViewport=true`; `viewOnly=true` until the user presses
  TAKE CONTROL (calls `/control {"holder":"user"}`, orange frame + "YOU HAVE CONTROL" banner);
  HAND BACK calls `{"holder":"program"}`. Leaving the program/closing the pane hands back automatically.
  Reconnect with backoff when the socket drops; show state when the desktop is stopped with a
  START button. Fullscreen mode gives the desktop the whole window.
  Clipboard: while the user has control, the browser's paste shortcut (Ctrl+V, Cmd+V on a Mac) and the
  Paste button send the user's text or image to `POST /api/programs/{id}/clipboard`; after the shortcut the
  UI then presses Ctrl+V on the desktop. See Deviations "Desktop paste".
- **Grid view**: tiles of every program with a live thumbnail (`/screenshot`, refresh 3 s), status,
  current activity; click opens the program. Tiles follow the order of the sidebar list.
- **Teams** (`#/teams/<page>/<chain>`; `web/js/views/teams*.js`, sentences and logic without a DOM in `teams-model.js`,
  `web/css/teams.css`): the topbar button shows `needs_you` and opens *Needs you* when something waits, else
  *Organisation*. Four pages: *Organisation* (the switch for messages, the org chart as a nested list, pause and resume,
  starter units, limits and usage, and the entry "Add a team", the gallery of ready-made teams, `teams-gallery*.js`),
  *Who can talk* (what waits for a confirmation, open links, rules as sentences, what was confirmed, "Check a pair"),
  *Messages* (the log with filters, and one chain with its messages and runs and "Stop chain") and *Needs you* (items of
  managers with an answer box, held programs, links that closed, limits reached, what cannot be read). Whatever opens or
  closes a link goes through one dialog that shows the server's preview and saves exactly that revision. Rows are patched
  in place, so focus and half-written answers stay. Texts of programs are always set as plain text, never as Markdown.
  Every switch and tick box has an info icon that says in plain words what it does. Kill keeps its place and its word at
  every width; at 1100px and less the other topbar buttons show only their icons.
- **Program order**: in the sidebar list the user drags a program to another place (the dragged
  row fades, a line marks the drop place) or moves the focused one with Alt+ArrowUp/ArrowDown
  (announced in a polite live region). Off while the search filter is active (rows say why in
  their title). Saved with `PUT /api/programs/order`, shown at once and rolled back with an error
  toast when the save fails.
- **Chat**: streaming assistant text; collapsible "thinking"; tool cards (icon, name, one-line
  arg summary, status glow, expandable args/result, screenshot image); approval cards with
  APPROVE / DENY / ALWAYS ALLOW; question cards; notices. A call of an MCP tool
  (`mcp__<slug>__<tool>`) is titled `MCP <SERVER> · <tool>` with a plug icon and its arguments
  as `key=value`. Enter sends, Shift+Enter newline. Pictures: an attach button, pasting from the
  clipboard and dropping files on the chat add thumbnails (each with a remove button) above the
  text box; sending posts text + pictures; a message shows its pictures, click enlarges. While
  pictures are attached and the program's provider has Vision off, a warning line says so before
  sending (it never blocks).
  Sending while the program works steers it. STOP, PAUSE/RESUME, RESET CONVERSATION.
- **Talk to text** (`web/js/speech.js`, `speech-model.js`): hold Ctrl+Space (keydown of Space with
  Ctrl and no other modifier, anywhere in the program view, the prompt included; default
  prevented, auto-repeat ignored, not while a dialog is open) or hold the microphone button left
  of SEND (pointerdown starts, pointerup/leave/cancel stops; Space/Enter held on the focused
  button; `aria-pressed` while listening; tooltip "Hold to talk (Ctrl+Space)"). Keyup of Space or
  Control stops. The text is inserted into the prompt at the cursor (appended when the prompt
  did not have the focus), with a space on a side that touches a word; the prompt gets the focus
  with the cursor after the text. It is never sent. A hold under 250 ms is cancelled silently;
  window blur, a hidden tab or leaving the view while listening stops and keeps what was heard
  (into the draft if the view is gone); 2 minutes per hold at most (then a notice). While
  listening an indicator above the box shows a pulsing microphone, "Listening…" and, for the
  browser engine, the live interim text ("Transcribing…" while the provider works).
  Engines (`state.speech`): **browser** = `SpeechRecognition || webkitSpeechRecognition`,
  continuous, interim results, `lang` = setting or `navigator.language`; where it is missing
  (Firefox) the button looks disabled (`aria-disabled`, tooltip says why and suggests the
  provider engine) and Ctrl+Space shows one toast per page load. **provider** = MediaRecorder on
  `getUserMedia({audio:true})` with the first supported of audio/webm;codecs=opus, audio/webm,
  audio/mp4, audio/ogg, posted to `POST /api/transcribe` on release. Both need a secure context:
  otherwise "The microphone only works when Cybertron is opened at 127.0.0.1 or over HTTPS".
- **Brain**: list of markdown files (program + shared, badge for each), drag-and-drop / file-picker
  upload of multiple `.md` files, in-app editor (textarea + rendered preview), mode toggle
  ALWAYS / REFERENCE, enable toggle, delete, budget meter (`always_chars / budget_chars`).
  `IDENTITY.md` is pinned first; `MEMORY.md` shows "written by the program".
- **Resources**: editable list (name, kind, location, notes, secret env vars), toggles for
  internet access and sudo. Kind *MCP server* swaps the location for the connection: transport
  HTTP (URL, secret header rows, verify TLS) or Command (command, arguments one per line, working
  folder, env rows; the hint says the values are readable by the program and that npx/uvx need
  Node/uv on the VM), enabled, timeout, and TEST CONNECTION (saves the list when it has unsaved
  changes, then calls the test route) with the result, the server name/version/protocol, the last
  error and the tool list with one switch per tool (`disabled_tools`, stored with SAVE). An MCP
  card is headed by badge `MCP`, transport, tool count and a status light (connected / error /
  not tested / switched off). Below the program's own list a read-only group **Shared** lists the
  shared resources shared with this program (with TEST for MCP servers, run as this program) and links to the settings. The
  editor reloads on `resources.updated`; with unsaved edits only the connection state is updated.
  "Keep the secrets from the program" (`delivery`) is a switch with a question before it changes and an ⓘ button that
  explains it.
- **Routines**: list + editor (name, schedule with examples, prompt, enabled, RUN NOW).
- **Files**: browse the program's home, download, upload (drag-and-drop → `~/.cybertron/inbox`).
- **Program settings**: name, role, colour, picture, provider, Model override (a list) with
  TEST THIS PROGRAM'S MODEL, approval mode, max steps, delete.
  Picture (Identity section): UPLOAD PICTURE / CHANGE PICTURE takes any picture the browser can
  open, crops the centred square and uploads it as a 128×128 PNG at once (not with SAVE);
  REMOVE brings the initials back. The picture replaces the initials in every program badge
  (sidebar, header, chat messages, grid tiles, approvals) inside the same coloured frame.
- **Global settings** (modal/page): LLM providers (add/edit/test/list models; presets as two
  groups of chips: Cloud = DeepSeek `https://api.deepseek.com/v1`, Claude
  `https://api.anthropic.com` (protocol `anthropic`), OpenAI `https://api.openai.com/v1`; Your
  own = Corporate (OpenAI-compatible server or gateway), Local (Ollama, LM Studio, vLLM; fills in
  no address and no model, and shows the guided setup command on Mac and WSL grids); a Protocol control "OpenAI-compatible" / "Claude (Anthropic)"; LIST MODELS
  saves the form first, like TEST; for a provider that is not added yet it stores the model `choose-a-model` when none is set, for a saved provider an empty model field is left out of the PUT so the stored model stays; `choose-a-model` is a placeholder everywhere: the UI shows "no model", the welcome screen does not count such a provider as connected, and `ProviderConfig` reads it as no model, so a request fails with "No model is chosen for this provider yet" instead of sending the name), shared brain, shared resources (the Resources editor against
  `/api/resources/shared`; a shared Command server is tested as a program chosen there), stored secrets (§15: how they are kept, what has to be entered again), speech to
  text (Engine Browser | Model provider; for the provider engine an OpenAI-compatible provider —
  Claude-protocol ones are not offered — and a model, default `whisper-1`; Language, empty =
  automatic; one privacy line per engine: "Chrome sends audio to Google, Edge to Microsoft, Safari to
  Apple, for transcription" / "audio goes from the grid to that provider; the API key never reaches the
  browser"; saved with `PUT /api/settings`, the same for every browser of the grid), storage (what each program takes up;
  GIVE BACK EMPTY SPACE NOW; CLEAN UP… with a preview and a question; two switches, each with an ⓘ button next to its label that opens an
  explanation with "What it does", "What it changes" and "How to undo it", see `web/js/info.js`), audit log, updates (§12: what is
  installed, CHECK FOR UPDATES, release notes as plain text, the upgrade with its question, steps and result), change password, logout (the last two only
  with `CYBERTRON_AUTH=password`; without a login the last tab shows one read-only line instead:
  "Access: no login — reachable from <bind / allow-from summary>").
- **New program wizard**: name, role, colour, provider, optional starting IDENTITY (templates),
  optional brain uploads → creates the program and opens it while the desktop boots.
- First-run setup screen (token + new password) and login screen in `login.html` — password mode
  only. Without a login the UI never shows or redirects to it, stores no session key, and treats
  a 401 as an ordinary error.
- Markdown renderer is local (small safe subset: headings, lists, code, inline code, links,
  bold/italic, tables) and escapes HTML. No `innerHTML` with untrusted text.
- Keyboard accessible, visible focus, `prefers-reduced-motion` respected, works at 1280×720+.

Tron tokens: `--bg:#05070a; --cyan:#00e5ff; --orange:#ff8a00; --red:#ff2a4d; --ok:#7be36a;
--text:#cfefff; --muted:#7896a8; --line:rgba(0,229,255,.35); --panel:rgba(3,14,21,.86);
--grid:rgba(0,229,255,.08)`; mono body font, uppercase letter-spaced labels, glow on focus/hover,
perspective grid floor, subtle scanlines, animated tracer border on the active/working program.
Terminology in the UI: programs are "PROGRAMS", the user is "USER", the VM is "THE GRID".

## 6. Windows host (`windows/`)

- `Install-Cybertron.ps1 [-Mode wsl|ssh] [-SshHost user@ip] [-Distro Cybertron] [-KeepWindowsDrives] [-Uninstall [-RemoveDistro]]`
  - `wsl` (default): ensure WSL2 + a dedicated `Cybertron` distro (Ubuntu 24.04; an existing distribution is never taken over without `-Force`), enable systemd in `/etc/wsl.conf`, copy
    the repo to `/opt/cybertron`, run `vm/provision.sh`, keep the distro alive, create Start Menu +
    Desktop shortcuts.
  - `ssh`: for any Ubuntu 24.04 VM (Hyper-V/VMware/VirtualBox): `scp` the repo, run
    `sudo vm/provision.sh` over ssh, save the VM address.
- `Start-Cybertron.ps1`: start the VM/distro if needed, wait for `http://<addr>:7717/api/auth`,
  open the UI as a desktop app window (`msedge --app=URL`, fallback Chrome, fallback default
  browser). No login by default: nothing is shown or fetched. Only when `/api/auth` says
  `"auth":"password"` does it show the setup token on first run (`-ShowToken` again).
- ssh mode passes `--allow-from-default=${SSH_CLIENT%% *}` (expanded by the VM's shell before
  `sudo`) so a first installation lets exactly this PC reach the UI; `-AllowFrom auto|<list>`
  passes `--allow-from` and replaces the stored list.
- Both modes pass the version options of §9. `-AllowDowngrade` passes `--allow-downgrade`; it is not
  saved in `config.json`. What they copy: §10.
- PowerShell 5.1 compatible, no admin needed except for the WSL feature install.

## 6a. macOS host (`mac/`)

- `mac/cybertron` (bash 3.2, BSD tools, no Python on the Mac): `install`, `start`, `stop`,
  `restart`, `status [--json]`, `open`, `upgrade`, `resources`, `local-llm`, `autostart`, `logs`,
  `shell`, `uninstall`; see `mac/README.md`. One Lima VM `cybertron` (vz) in a private
  `LIMA_HOME=$CYBERTRON_HOME/lima` (default `~/.cybertron`), defined by `mac/lima.yaml.in`: no
  mounts, `hostLoopback: false`, one port forward (guest port = host port = the UI port, host IP
  `127.0.0.1`), everything else ignored.
- The code (§10) is tar-copied (root-owned, no macOS metadata) to `/opt/cybertron-src` and provisioned
  with `vm/provision.sh --bind 127.0.0.1 --port <P>`, so the access model is the WSL one. `install`
  and `upgrade` also pass the version options of §9, and `--allow-downgrade` when it was given to them.
  `install` on an existing VM first compares with `VERSION` in its own config, the last installation it
  ran (exit 5), because `provision.sh` can only refuse after `--port` has restarted the VM. `VERSION` and
  `REPO` are saved as soon as `provision.sh` has succeeded. An upgrade from the web (§12) changes the grid and not the
  Mac, so `status` shows both versions: the grid's from `VERSION.json` in the VM while the UI answers, and the
  launcher's from the config (`status --json`: `grid_version`, null when it is not known, and `version`).
- `local-llm`: Ollama stays on the Mac's `127.0.0.1:11434`; the guest gets
  `127.0.0.1:11434` through `ssh -O forward -R 127.0.0.1:11434:127.0.0.1:11434` on Lima's control
  master, re-applied by `start` before (and regardless of) the Mac-side Ollama check, so sshd
  holds the guest port whenever a local model is configured, and checked by `status` (the guest
  listener must be `sshd`; `status --json` has `local_llm_link` = sshd holds it and
  `local_llm_ollama` = Ollama answers through it). The provider (`base_url
  http://127.0.0.1:11434/v1`, model `cybertron-<tag>` = an Ollama alias with `num_ctx`) is created
  or updated by `mac/register-provider.py` run with the guest's `python3`: register updates the
  remembered id while its URL matches, else a provider with that URL and the launcher's name, else
  creates one; delete removes only the remembered id, and only while its URL matches. Id and real
  name are kept in `$CYBERTRON_HOME/local-llm`. After a passed test the guide checks the default
  provider and the programs (Deviations "Model choice and local setup"). `install` ends by
  offering the guide (`--local-llm` starts it, `--no-local-llm` skips it). Programs cannot connect to the port (nft rule
  `meta skuid <program> tcp dport 11434 reject`). That rule does not stop a program from binding the port
  while the link is down; the server's `portguard` then refuses to send model requests to it.
  `CYBERTRON_OLLAMA_URL` is a test hook for the Mac-side checks only (it never starts the Ollama
  app and never changes the forward's target).
- `install --browser-profile own|shared` (config `BROWSER_PROFILE`, default shared): with `own`,
  `open` adds `--user-data-dir=$CYBERTRON_HOME/browser-profile --no-first-run
  --no-default-browser-check` for Chrome/Edge/Brave/Chromium; the folder is removed by
  `uninstall` (with or without `--keep-vm`) and by switching back to `shared`.
- `install.log` gets provision.sh's output with the value on its `Setup token:` line replaced.
  `uninstall --keep-vm` refuses (exit 3, nothing removed) when no usable Lima is found while the
  instance's host agent (`ha.pid`, a live process named `hostagent`) still runs.
- `make test-mac-live` (`tests/test_mac_live.py`, skipped unless `CYBERTRON_LIVE_MAC=1` on
  Apple silicon with `limactl`): install in a throw-away `CYBERTRON_HOME`, status, UI, guest
  isolation (no mounts, no route to the Mac's loopback via `192.168.5.2`, only the UI forwarded),
  stop, start, uninstall in the cleanup.
- Settings > About shows `GET /api/host` as "Grid resources" meters (`web/js/host-usage.js`),
  polled every 10 s while the tab is open, with a hint per `platform` under pressure.

## 7. Dev/test helpers

- `scripts/mock_llm.py [--port 8099]`: OpenAI-compatible fake (`/v1/models`,
  `/v1/chat/completions`, streaming + tool calls) that follows scripted directives embedded in
  the last user message, e.g. `!tool shell_exec {"command":"echo hi"}` then answers with the tool
  result; plain text otherwise is echoed. A run that another program's message starts takes its script
  from a ```` ```mock-team ```` block in the program's IDENTITY.md. Used by tests and the e2e smoke. The same server and
  script language also speak the Anthropic Messages API (`POST /v1/messages`, streaming or not,
  `GET /v1/models` when the request has `anthropic-version`; needs `x-api-key` and
  `anthropic-version`, and answers 400 to what the real API refuses: missing `max_tokens`, roles
  that do not alternate, empty text blocks, a `tool_use` without `tool_result` blocks at the start
  of the next message, a trailing assistant turn, sampling parameters from version 2026-10-21 on).
  `POST /v1/audio/transcriptions` (multipart `file` + `model`) answers
  `{"text":"mock transcription of <n> bytes"}`, so the provider speech engine works on the fake grid.
  `--reject-max-tokens` / `--reject-temperature` make the chat-completions endpoint refuse
  `max_tokens` / a non-default `temperature` the way newer OpenAI models do.
- `scripts/mock_mcp.py --stdio | --http [--port 8765]`: dependency-free MCP server for tests and
  for trying the feature (tools `echo`, `add`, `fail`, `slow`, `big`). Flags: `--sse` (answer on
  an SSE stream), `--require-header NAME=VALUE` (401 without it), `--page-size N`,
  `--extra-tools N`, `--crash-tool`, `--probe` (server pings the client and asks for roots during
  a call), `--list-changed`, `--expire-after N` (session 404 after N requests),
  `--sse-disconnect` (close the stream before the answer; resumed with `Last-Event-ID`),
  `--protocol REV`. `make run-fake` sets `CYBERTRON_FAKE_MCP=1`, which lets the simulated program daemon run
  stdio MCP servers as the current user (without it they answer "not in simulation mode").
- `scripts/dev-parallels.sh`: sync the repo (§10) to a VM over ssh and re-provision/restart.
- `tests/`: unit tests that run on macOS/Linux without a VM (server with fake gridctl/programd via
  env `CYBERTRON_FAKE=1`, runtime against `mock_llm`, programd shell/file tools, cron parser, markdown
  brain budget). `CYBERTRON_FAKE=1` makes `Gridctl` and `ProgramdClient` use in-process fakes so the
  whole server runs on a dev machine. `CYBERTRON_FAKE_GPU=1 make run-fake` adds a simulated computer with a GPU (§14).
- `tests/play_upgrade.py`: not a test but a grid to click through Settings > Updates with: the real server, updater and
  update commands of `gridctl` in a temporary folder, and a release signed with a key made on the spot. It never contacts
  GitHub. What a check finds and how the upgrade ends is chosen while it runs; the top of the file says how.
- `tests/play_storage.py`: a grid to click through Settings > Storage with: the real server with simulated programs, old messages,
  pictures and empty space in a temporary folder.

## 8. Layout record (`vm/provision.sh`, block `layout_guard`)

The names of the programs' accounts, units, group, paths and database tables (§1, §4.5) form the
installation's layout, version `2` in this build. `provision.sh` records it in
`/etc/cybertron/layout` (one line, `2`): `layout_guard` runs right after the root check (after the
`--uninstall` branch, before anything is written, `/etc/wsl.conf` included), then `layout_mark`
writes the record as the first thing on the machine, on every run.

- Record present and `2`: provisioning goes on (an ordinary in-place update).
- Record present with another value: exit 1, nothing changed.
- No record, but `/etc/cybertron` exists or `/var/lib/cybertron/grid.db` exists: an installation
  this build does not recognise. Exit 1 before anything is changed, with the message "This machine has a Cybertron installation this build does not recognise; remove it (uninstall) and install fresh. Nothing was changed." The Mac
  launcher and the Windows installer show it as they show any provisioning error.
- `--uninstall` does not consult the record.

**Accounts of an older installation** (block `old_programs`). Before the first published version the programs' accounts
were named `bot-<name>`, in the group `ngbots`, with homes `/home/bot-<name>`. `--uninstall` stops their units
(`cybertron-botd@`), lets the accounts expire, so that they can neither log in nor use cron, ends their processes while the
firewall is still there, and removes what Cybertron had given them (the unit file, `/etc/sudoers.d/cybertron-bot-*`). The
accounts and their homes stay, and are listed as the last thing. With `--uninstall --remove-old-programs` they are deleted.
An account counts only when its name, its group and its home all fit. The message names `userdel` and not this option: by
the time somebody reads it there can be a new grid, and `--uninstall` would delete that. The `provision.sh` that such an
installation has in `/opt/cybertron` is its own, older one, and deletes the accounts with their homes: README and
`windows/README.md` warn of it.

## 9. Version record and downgrades (`vm/provision.sh`, block `version_record`)

`provision.sh` writes `/opt/cybertron/VERSION.json` into the staged code before it replaces
`/opt/cybertron`, so code and record always change together. Path constant: `paths.VERSION_FILE`.

```json
{"schema": 1, "edition": "mac", "version": "0.1.0", "commit": "<40 hex>",
 "source": "source", "installed_at": "2027-01-01T00:00:00Z", "released_at": null,
 "launcher": {"kind": "mac", "version": "0.1.0"}}
```

- `edition`: the repository the code came from, `mac` when the folder's `vm/release.json` (§11) says so, else
  `windows`.
- `version`: `__version__` of `server/cybertron`. The three packages (common, server, programd) always
  have the same one (`tests/test_version_record.py`).
- `commit`: `--source-commit <sha>[-dirty]`; else `HEAD` of the folder's own `.git`; else `vm/COMMIT`,
  which git fills in when it makes an archive (`export-subst`, also GitHub's ZIP). `-dirty`: files were
  changed or added since; only a git checkout shows that, an unpacked archive with changed files keeps the
  plain commit. `"unknown"` when it cannot be told, also when git refuses the folder or cannot say whether it
  was changed.
- `source`: `release` with `--release-date <UTC time>`, which also fills `released_at`; else `source` and
  `null`. The updater (§12) passes it, and no launcher.
- `launcher`: `--launcher mac|windows:<version>`, the kind of launcher that ran this installation and the
  version of the one in the installed folder; without the option the recorded value is kept; `null` when there
  is none. The launcher puts that version on the host at the end of its run, so after a run that failed there
  the host can still have the older one.
- A run of the installed copy (`/opt/cybertron/vm/provision.sh`) changes no code and keeps the record.

**Downgrades.** `downgrade_guard` runs right after `layout_guard`, before anything is written. It compares the
folder's version with the installed one (`VERSION.json`, or the installed `server/cybertron/__init__.py` when
there is no usable record). Older: exit 1, nothing changed, unless `--allow-downgrade` is given. Same or newer:
provisioning goes on. Only the numbers count (`0.2.0-rc1` = `0.2.0`). A folder without a readable version is
refused; an installed version that cannot be read (also when the code is gone but `grid.db` is there) gives a
warning, so that a damaged grid can be repaired. Just before the swap the copied code must still have the
version that was checked; otherwise the run stops and the installed code stays. `--uninstall` does not use the
guard. Limit: the check is in the `provision.sh` being run, so a folder from before it existed (without
`vm/COMMIT`) still downgrades without a question.

**Launchers** pass `--source-commit` (they copy the folder without `.git`), `--launcher` and, only when the user
asked for it, `--allow-downgrade`; each one only when the folder's `vm/provision.sh` has the option.

**During an upgrade** the grid must not be changed by hand (README, "Updating"). There is no lock: a second
`provision.sh`, an edit of `cybertron.env`, `gridctl` commands and processes that write below
`/var/lib/cybertron` are neither prevented nor noticed. Only an upgrade from the web (§12) makes `provision.sh`
and the `gridctl` commands that change programs refuse.

## 10. What is copied from the source folder (`vm/source-files.sh`)

Programs can read `/opt/cybertron`, so private files in the source folder must not get there.

- A git checkout (the folder has `.git`): the files git does not ignore, tracked ones and new ones
  (`git ls-files --cached --others --exclude-standard`: `.gitignore`, `.git/info/exclude` and the personal
  excludes file of the account that runs git, which under `sudo` is root and not the user). Deleted files and
  checkouts inside the folder are skipped, on Windows also symbolic links.
- Any other folder, such as an unpacked ZIP: everything.
- A checkout whose files git cannot list (git is missing, refuses the folder, or answers for a checkout around
  it because `.git` is damaged, which shows because the list, `--full-name`, has no `vm/provision.sh`):
  everything, with a warning. The Mac launcher also warns when an older checkout has no `vm/source-files.sh`.
- In every case the callers' fixed exclude lists apply too (`.git`, `.venv`, caches, and in the installers
  `.env`, `.env.*`, `*.db`, `*.db-wal`, `*.db-shm`, `*.log`), also to tracked files.

`vm/source-files.sh DIR` prints the names, each ended by a zero byte, for `tar --null -T -`. Used by
`vm/provision.sh` (copy to `/opt/cybertron`), `mac/cybertron` (copy into the VM) and
`scripts/dev-parallels.sh` (which uses tar for a checkout, so that nothing an earlier sync copied stays in the
VM's `~/cybertron-src`, and rsync for other folders). `Get-PackFolder` in `windows/Install-Cybertron.ps1` does
the same in PowerShell: it copies these files to a temporary folder and packs that.

## 11. Signed releases (`common/cybertron_common/release.py`)

How a release on GitHub looks, and what has to be true before its code may be installed from the web. The updater
and the server (§12) use it. The module uses the standard library only
and imports nothing else of Cybertron, because the updater keeps a copy of this one file. It never runs
anything from a download. How a release is made: `docs/RELEASING.md`.

**Files of a release** `vX.Y.Z` (three numbers without leading zeros, at most four digits each; nothing after them, so
`v0.2.0-test` and `v0.2.0-rc1` are not tags of a release: `make_release.py` and every installation refuse them):

| File | Content |
|---|---|
| `cybertron-<edition>-vX.Y.Z.tar.gz` | `git archive` of the tag, everything in one folder with that name |
| `manifest.json` | the description below, at most 256 KB |
| `manifest.json.sig` | its signature: `ssh-keygen -Y sign -n cybertron-release`, at most 4 KB |
| `manifest.json.sig2` | optional, by a second key, to change keys. One valid signature is enough |

**The files for the computer.** What runs outside the VM (the launcher, `hostgpu/`, the two lists of Use GPU) is in the tarball twice:
as source, and as `hostgpu/host-bundle.tar` with `hostgpu/host-bundle.tar.sig`, which an upgrade puts into `/opt/cybertron/hostgpu/`.
To the updater they are ordinary files, covered by the signed manifest like all others. The computer does not trust the VM, so
it checks the bundle's own signature: the same key and identity, but the namespace `cybertron-host-bundle`, so that neither
signature can stand in for the other. The `.sig` holds one signature, or two, one after the other, during a change of keys. One valid one is enough.

`make_release.py` makes the bundle from the tagged commit. The same release gives the same bytes: USTAR, sorted names, no times, no owners,
ordinary files only. `VERSION` in it is the version of the release. Which files go in is a closed list for each edition
(`host_name`); a file in `hostgpu/` or in the folder of the edition that no rule knows stops the release until somebody has
decided about it. A release without a `hostgpu/` folder has no bundle and is made in one round as before.

```json
{"schema": 1, "repo": "MrLazerus/Cybertron-Mac", "edition": "mac", "tag": "v0.2.0", "version": "0.2.0",
 "commit": "<40 hex>", "released_at": "2027-01-10T12:00:00Z", "expires_at": "2027-07-09T12:00:00Z",
 "tarball": {"name": "cybertron-mac-v0.2.0.tar.gz", "size": 1234567, "sha256": "<64 hex>",
             "unpacked_size": 4567890, "entries": 321},
 "layout": 2, "manual": false, "manual_reason": "", "min_from": "0.2.0", "min_updater": "0.2.0",
 "launcher_min": {"mac": "0.2.0", "windows": "0.2.0"}, "notes": "plain text"}
```

Strict JSON: every field is required and checked for type, size and form; a name that occurs twice, a number that is
not whole and control characters are refused. Unknown fields are ignored: a release that needs an updater that knows
them raises `min_updater`, and another format has another `schema`, which is refused. `layout` is that of §8.
`unpacked_size` and `entries` count the bytes in all files, and the files and folders.

**Files in the source folder**
- `vm/release.json`: `{"schema": 1, "edition": "mac", "repo": "MrLazerus/Cybertron-Mac"}` here, `windows` and
  `MrLazerus/Cybertron` in the other repository. The only repository this code is updated from. §9 takes `edition`
  from it.
- `vm/release-signers`: the release keys, one line `release@cybertron ssh-ed25519 <key>` each, and `#` comments.
  Wildcards, certificate authorities, options and other key types are refused. The same file in both repositories;
  `README.md` and `tests/test_release_signers.py` name the fingerprints. Without a key no release is accepted.
- `docs/releases/vX.Y.Z.md` (the notes) and `docs/releases/limits.json` (`min_from`, `min_updater`, `launcher_min`).

**Order of the checks.** Each step raises `ReleaseError(code, message, detail)`; the first one ends it. The message is
for everybody, the detail (an exception, an HTTP status) for a log, a terminal or the `details` of section 12.
1. `fetch_latest`: `https://github.com/<repo>/releases/latest/download/manifest.json` and its signatures, `<repo>`
   from `vm/release.json`. The signature is checked over the bytes as received, by `/usr/bin/ssh-keygen -Y verify`
   with the one key that the signature names and that is in the signers file; only then is the manifest parsed.
   `repo`, `edition` and, when the caller asked for one, the tag must match.
2. `check_fresh`: refused when `expires_at` is not later than the latest known time (the clock, the installed
   release's `released_at`, that of the highest release seen), when the version is lower than the highest one seen, or
   when `released_at` is more than 48 hours ahead of the clock.
3. `check_upgrade`: newer than what is installed, not `manual`, the same `layout`, installed version at least
   `min_from`, updater at least `min_updater`.
4. `download_tarball`: from the address made of the verified `repo`, `tag` and name; exactly the signed size and
   SHA-256.
5. `extract`, into a new folder: checks the size and SHA-256 of the open file itself, then accepts only regular
   files and folders, all in the one folder `cybertron-<edition>-vX.Y.Z`, each after the folder it is in, no path
   twice, exactly `entries` and `unpacked_size`, Python's `data` filter. After an error nothing stays.
6. `check_tree`: version (of all three packages), repository, edition, layout and `vm/COMMIT` in the code are those
   of the manifest.

A process that installs as root and lets another one download (`download_manifest`, `download_tarball`) does steps 1
(`open_release`), 2, 3, 5 and 6 itself, on data and files that nobody else can write.

**Downloads.** HTTPS on port 443 with the system's certificates, TLS 1.2 or newer, to `github.com` and
`*.githubusercontent.com` only, also after a redirect (at most 5). Proxy settings are ignored. A connection may take
10 s, a small file 30 s and the tarball 15 min in total, and the tarball is given up when it stays below 10 KB/s for
60 s. Sizes are counted, not taken from a header. The request names no version and nothing about the grid.

**Limits.** The signature says who made a release, not that it is good. Somebody who controls the GitHub account but
not the key cannot make a release that is accepted, only hold releases back, and after `expires_at` that shows. But
they can add commits and tags, so the owner tags the commit that was reviewed, not whatever is on `main`
(`docs/RELEASING.md`). Somebody with a listed key can make releases that are accepted. The fingerprint in an
"unknown key" message comes from the unchecked signature and must never be offered as the key to trust.

**Tools** (Python 3.12; neither signs, tags, uploads or uses the network):
- `scripts/make_release.py vX.Y.Z` makes the files in `dist/` from an annotated tag, `--verify dist/` checks them
  with the steps above, `--refresh vX.Y.Z` gives a published manifest a new expiry date. Making and refreshing stop
  when there is a tag of a later version. Making also stops when a release from `min_from` on is not in the history
  of the new one, because it could not be compared, unless the new one is `manual`.
- `scripts/check_compat.py`: a failed upgrade puts the old code and the old data back, and a successful one may be
  undone by hand, so an older version must work with data the new one has used. Every release from `min_from` on, as
  far as it is in the history of the new one and has its layout, makes the data of a simulated grid, the new version
  changes and adds to it, and the old one is started on it again and must show all of it and run programs; then once
  more with the database as it was before, and on a grid that the new version made from nothing. `make_release.py`
  runs it and stops when it fails, unless the release is `manual`.

**Team templates** have a signature of their own (`server/cybertron/team_library_files/index.json.sig`, made with the same
keys in the namespace `cybertron-templates`), so neither signature can stand for the other. `make_release.py` stops when it is
missing or wrong. See Deviations "Team templates".

**Tests** make throw-away keys in a temporary folder. No private key is ever in the repository, and
`tests/test_release_signers.py` looks for one in every tracked file.

## 12. Upgrades from the web (`vm/cybertron-update`)

A root process installs a signed release (§11) with that release's own `provision.sh`, checks that the grid works,
and otherwise puts the old version back, **together with the database from before the upgrade** (the one exception, a
copy that cannot be used, is below). It is started in Settings > Updates, where the server only passes on a tag, or by root
with `gridctl update-apply`.

**Off by default.** `gridctl update-policy` decides, in this order: a lock means no; then the switch, which is the file
`/etc/cybertron/web-updates`; then the line `CYBERTRON_WEB_UPDATES=on` in `cybertron.env`. The switch is in Settings >
Updates, "Upgrades from this page". Switching it on is confirmed once, without a password; switching it off is one click
and works at any time, also while an upgrade runs (it then holds from the next one on). At the command line the same is
`gridctl update-web on|off`. `provision.sh --web-updates on|off` writes the line and removes the file, so its word stands.
The updater asks again before it starts.
- **The lock**, `/etc/cybertron/lock-web-updates`, is what only root can set: `gridctl feature-lock web-updates on`. Then
  the page has no switch. `provision.sh` never writes or removes a lock, and a rollback leaves locks and the switch alone.
  It holds against the page and against a faulty server. It does not hold against root, and somebody who can use the page
  can give a program sudo; `gridctl feature-lock sudo on` closes that way.
- **Who can use the switch:** whoever can use the page. A credential that is not the browser session (a ticket, a later API
  token) may not call the switch routes. Under Lima and WSL the route also wants an address as Host: an IP address,
  `localhost` or a configured name, and not the machine's own name, for which somebody on the same network could answer.
- After a rollback to a version from before the switch, the line in `cybertron.env` alone decides, as it did there.

**Empty space first.** An upgrade that is started on the page gives empty space in the database back before the updater
starts, so that the backup is smaller: only in small steps (never the one-time `VACUUM`), only when the automatic switch is on
and it is worth it, once for each upgrade, for at most 3 minutes, and not in the last 10 minutes of a wait. This is part of
the wait of §4.3. However it ends, the upgrade goes on. The updater knows nothing of it.

**Trust root**, `/usr/local/lib/cybertron-update/`: folders `<version>/` with `cybertron-update`, `release.py`,
`release-signers` and `units/`, and the links `current` and `previous`. The code and the keys that decide about a release
are those in `current`, never those of the download or of `/opt/cybertron`. From `/opt/cybertron`, which only root can
change too, the updater reads what is installed (repository, edition, version and its date), and asks its `gridctl` for
the policy.
- `provision.sh` run by hand installs it when there is none and the folder has a release key. An existing one stays as it
  is, also when the folder has a newer one; other keys in the folder give a warning with both fingerprints. Only a damaged
  one (`--self-check` fails) is replaced, when the folder has the same keys.
  `--replace-release-key SHA256:...[,SHA256:...]` replaces it, and only when these are exactly the keys of the folder
  (compared before anything is changed, and again when they are installed). An installed list without a key counts as none.
- An upgrade replaces it in `committing`, after the health check: the new one is written next to the old, must accept
  the release just installed with its own keys (`--self-check`), and is put in force by renaming one link. If that fails
  the old one stays, with a warning that has the reason in the new one's own words (for example: the new version does not
  know the key that this release is signed with). A rollback never touches it.
- The updater has the version of its folder, which is what `min_updater` is compared with.

**Units.** They belong to the trust root. `cybertron-update.service` (`upgrade`) is started by `gridctl` only and has
its own control group. `cybertron-update-boot.service` (`recover-boot`) and `cybertron-update-recover.service` (`recover`)
run at boot when there is a marker, the first before the firewall, the server and the desktops, the second after the
firewall and the server; the second also after a crash (`OnFailure=`). Two, because the old `provision.sh` restarts the
server, and a unit that the server waits for could not wait for that.

**Files** in `/var/lib/cybertron-update/`: `in-progress.json` (the marker), `status.json` (0644, for the UI),
`request.json`, `seen.json` (the highest release accepted so far; also kept after a rollback), `update.log` (all output
of `provision.sh`), `staging/`, `backup/`. The marker is there from the first moment to a final state. Each step is
written to it and synced before it is taken. A final state is in `status.json` before the marker goes. Only the marker
says that an upgrade is going on: an active state in `status.json` without one is a leftover. `status.json` takes only the
lines of `provision.sh` that start with `[cybertron]`, without colours and without the setup token. `.lock` here (one
updater at a time) and the lock of `gridctl`, `/etc/cybertron/.lock`, are 0600: whoever can read a file can lock it, and
keep everybody else waiting. (`.gridctl.lock`, from before v0.2.0, could be read by every program, and one that has it
open keeps it open.)

| State | What happens | If it fails |
|---|---|---|
| `preflight` | owner of the trust root, policy, Ubuntu 24.04, nobody runs `provision.sh`, options | `failed`, nothing changed |
| `downloading`, `verifying` | §11, steps 1 to 6. The downloads run as `nobody`. Disk space for everything to come, on each filesystem | `failed`, nothing changed |
| `backing_up` | copy of `/opt/cybertron` as `/opt/cybertron.prev`, the system files below, a checked copy of the database; 32 MB set aside on each filesystem | `failed`, nothing changed; what an earlier upgrade kept (`/opt/cybertron.prev`, `update/replaced/`) can be gone |
| `installing` | the new `provision.sh`, at most 60 minutes | rollback |
| `checking` | the server was restarted, answers within 90 s, is still the same process 15 s later; the firewall is loaded; the version is right. Tool daemons that stay off are a warning | rollback |
| `committing` | before it, everything is synced to the disk. Trust root, cleanup; the database copy stays as `update/previous.db` until the next success, or an installation by hand that ends an upgrade | `done`, with a warning |

Final states: `done`, `failed` (the old version was never replaced, or an installation by hand took the place of an
interrupted upgrade or a failed rollback; the message says which), `rolled_back`, `rollback_failed`. In between there is
`rolling_back`, or `recovering` for a rollback after an interruption (`rolling_back` in the marker). Before the updater
starts, `status.json` can also say `waiting` or `cancelled`.

`message` and `warnings` are for everybody who can open the page. They say in plain words what happened; what the system
reported (the name of an exception, the output of a command) and where the newer database is kept are in `details` and
`update.log`. A helper process writes both to stderr: the detail, and then the message as its last line. When no database
could be put in place, or putting back the code stopped halfway, no server runs, and the message is read on the machine.
That one says everything.

**Options of `provision.sh`.** What is in `cybertron.env` stays: port, address, login, allow-list. The upgrade is refused
when `CYBERTRON_PORT`, `CYBERTRON_BIND` or `CYBERTRON_AUTH` is missing there, or `CYBERTRON_ALLOW_FROM` on a grid without
a login that others can reach: `provision.sh` would fill in a default. `--browser` names the recorded browser, or `none` where
any other value would install or record a different one. The upgrade is also refused when the browser would change all the
same, when `CYBERTRON_AUTH` is neither `none` nor `password`, and with data outside `/var/lib/cybertron`.
`PROVISION_OPTIONS` in the updater has a decision for every option, and a test compares it with the script.

**Rollback**, each step repeatable:
1. Free the space set aside, stop the server and the firewall timer.
2. `/opt/cybertron.prev` becomes `/opt/cybertron` again. The inodes in the marker tell what is what. If the code was
   never replaced, the stopping in step 1, step 2 and step 3 are skipped, and while the old server works the old
   `provision.sh` in step 6 as well; the result is then `failed`.
3. The database, see below.
4. The system files, the layout record first: `SYSTEM_FILES` in the updater, and everything with `cybertron` in its name in
   `/etc/systemd/system` (also links and drop-ins), `sudoers.d`, `tmpfiles.d`, `apparmor.d`, `polkit-1/rules.d` and
   `sshd_config.d`. Files that only the new version has are removed, but not the two rules in `RESTRICTIONS` (programs may
   not log in over ssh, nor use polkit): one that was missing before the upgrade is better than none. Not touched: what
   belongs to single programs, apt packages and sources, the units of the updater. A release that writes a file anywhere
   else needs an updater that knows it first, and then `min_updater`; `tests/test_vm_update.py` fails on a path that is not
   decided.
5. `dpkg --configure -a`.
6. The old `provision.sh --skip-packages`, if its layout matches. Otherwise, or when it fails, the services are started
   directly, with a warning. Desktops that ran before the upgrade and are off now are started. Before it, `/run/sshd` is
   made when it is missing, and after it each of these two rules that is missing or empty is put back, with a warning: the
   `provision.sh` of an older version could delete its ssh rule (see Deviations, "Ssh logins of programs"). There are
   warnings as well when one of them could not be put back, when there is no ssh rule, and when `sshd -t` fails; the rule
   stays then.
7. Firewall tables only the new version has are deleted (never `inet cybertron`), and the health check runs for the old
   version.

**The database.** Copied with SQLite's backup function and checked with `quick_check` at the end of `backing_up`. All work on
it is done as the user `cybertron` in `/var/lib/cybertron/update/` (0700); root opens no file there. Every rollback after the
code was replaced restores this copy, also when the old version could use the newer database. What was written after it is
lost, and the message says so, with the time. The newer database stays in `update/replaced/` until the next upgrade has a
new copy. Two things are carried over from it: the kill switch is on when it is on in either database, and a session counts
only when it is in both. If the newer one cannot be read, the kill switch is on and all sessions are ended. If the copy is
missing, damaged or not the one of this upgrade, the newer database stays, with a warning; an older copy is never used.
From before step 2 until the database is back, `status.json` has `"database": "restoring"`, and `create_app` refuses to
start: it would run the old code on the newer database, or make an empty one. If there is no database at all in the end,
that and the marker stay, and the next start tries again. While that entry is there, also without a marker, no new upgrade
starts: it would overwrite it.

**Older versions and newer data.** A release must work with what the next one writes, down to `min_from` (§11,
`check_compat.py`): brain files and uploads are not restored, and a copy of the database can turn out to be unusable.

**After an interruption** (crash, power loss, a stopped WSL distribution):

| State in the marker | Boot unit | Recovery unit |
|---|---|---|
| `preflight` to `backing_up` | clean up, `failed` | nothing left |
| `installing`, `checking`, `rolling_back` | steps 1 to 4, starts nothing | the rest |
| `committing` | nothing | finishes the upgrade |

After a crash without a restart the recovery unit does both. The old server does not start before the database step is
decided, so it only ever runs on the newer database when the copy cannot be used, or when the newer version had to be
started again because the old code seemed to be lost. No later start restores the copy again.

**By hand.** `provision.sh` refuses to run while one of the three units is at work or, with a marker, waits for its turn
at the start of the machine, and the updater while somebody runs `provision.sh`. After an interrupted upgrade,
`provision.sh` first finishes the database step of a rollback that had begun (`manual-begin`), and removes the marker when
everything is in place, before it restarts the server (`manual-end`), so that the next start of the machine does not undo
the installation. In between no server starts (`"database": "restoring"`) if the code was replaced and the rollback is not
complete: should this installation fail too, the next start puts the copy of the database back, and what a server wrote
until then would be lost. Otherwise the old server goes on, and the database is left alone, then and later. If the marker
cannot be removed, the installation fails and the server is stopped. `provision.sh` uses the installed updater for all
this, or a copy of the one in its own folder when the installed one is damaged. From `backing_up` on, `gridctl` refuses
`program-create`, `-delete`, `-env`, `-sudo`, `-internet` and `-localnet`. `--uninstall` removes all of this.

**The server's part** (`server/cybertron/api_update.py`, routes in §4.3). It asks GitHub only when somebody presses the
button, and only for the manifest and its signatures, never for the tarball. What it found decides what is shown and which
tag may be asked for; root checks all of it again. The newest version seen, its date and its `launcher_min` are kept in the
setting `update_seen`, so that an older release shown later is noticed. Everything about a running upgrade is read from
`status.json` and the marker for each request, so a restarted server, and the new one during `checking`, do the same.

*Hold*: from the moment an upgrade is asked for until a final state, or Cancel, no new work starts. Apart from the kill
switch, and in five places:

| Place | Effect |
|---|---|
| `Runtime.submit` | 409. An answer to a program that waits for one still goes through, so that its run can finish (`message_held`). Pictures are refused before they are read, and again before they are put into the inbox |
| `Runtime._worker` | no next run from the queue, also when a program is un-paused |
| `Runtime.routine_blocked` | routines are skipped, with the reason |
| `BrainReviewer._first_start` | the review stays `pending`, and the next probe of the desktop tries again |
| `Gridctl.run`, from `backing_up` on | the changes of programs that `gridctl` refuses too get a clearer 409; the retry of env files after a start waits |

When a hold ends without a restart, queued messages start. After a restart they are in the conversation and do not start by
themselves, as after every restart.

*Freeze*: from `backing_up` to a final state every request that is not `GET`, `HEAD` or `OPTIONS` gets 409, because a
rollback would lose what it saves. `auth_middleware` asks when the request arrives, and `api_util.body_is_read` once more
when its body is there (an upload to a program is then ended in the middle, and the program keeps no file of it). Allowed
are login, logout, `POST /api/ticket` and switching the kill switch **on**;
`post_kill` refuses "off" and `post_setup` the first setup. Neither hold nor freeze ends after some time. When the last
heartbeat is 10 minutes old and none of the three units is at work, the upgrade counts as interrupted: both stay, and the
page shows the command that starts the recovery.

*Wait* (`"running":"wait"`, or `"stop"` while a run is still ending): `gridctl update-wait` records it. The server starts
the upgrade when no program has a run. A program that waits for an answer or an approval, or is paused in the middle of a
run, has one; the page names it. After a restart of the server the wait goes on with the same deadline, when it is the same
boot and the same installed version, but starts nothing for 60 seconds, because a restart ends all runs and the grid is
idle at once. Otherwise it is cancelled, and the page says why. The kill switch ends all runs, so a waiting upgrade starts
then; the page says that while it waits. `gridctl update-wait` on the command line does the same as the page: the server
takes that wait over within 10 seconds, and it can be cancelled on the page.

*Audit*: `update.check`, `update.apply`, `update.cancel`, `update.wait_resumed`, `update.wait_cancelled`, and once for
each upgrade `update.result`, also when it ended while the server was off. The switch: `update.web_on` and `update.web_off`
by `user`; `update.web_seen` and `update.lock_seen` by `system` when it was changed at the command line. `update.apply` by `system` is a wait that was
asked for on the command line; an upgrade that was started there has only its result.

**The page** (`web/js/views/updates.js`, its texts in `web/js/update-texts.js`). Before an upgrade starts it asks once more,
with the running programs and the choice to wait for them or to stop them, and says that nothing can be changed meanwhile
and that a failed upgrade goes back by itself, with the data from just before. There is no button to go back: after a failed
upgrade that is automatic, and after a good one nothing goes back from the web. While the server restarts the page says so,
and goes on by itself. Afterwards it offers to reload itself, because its own files are still the old ones. When upgrades
are switched off it shows the switch and no button, and when they are locked it says so. Commands are shown as they are typed on the computer
that hosts the grid (Terminal on the Mac, PowerShell, or the grid machine itself). Each of its requests has a time limit,
because a port forward can take a connection although no server is there. When the start of an upgrade gets no answer, the
page looks whether it has begun. An upgrade that could not be started, or whose updater gives no sign of life for a minute,
is shown with the reason, until the next one or a restart of the server.

**Tests** run the real updater on a grid in a temporary folder (`CYBERTRON_UPDATE_ROOT`, only together with `DRY_RUN=1`) and
play systemd, `provision.sh`, GitHub and the clock. `tests/test_update_recovery.py` ends it before each kind of change it
makes (of a row of equal ones, like the files of one copy, before some) and lets it recover.

**Limits.** A rollback loses what was written to the database after the copy was taken. The UI refuses changes from then on,
so that is the rest of a request that was being worked on at that moment, new logins, access of a program that the server
has corrected meanwhile (the next look at the program finds it again), and what programs still do when the
upgrade was started on the command line, which does not wait for them. A program with sudo is root and can do anything,
here too. Once upgrades are switched on, whoever can use the UI can
start one, but only to the newest signed release; a server that was taken over can do that without the page. A program that
takes the server's port while the server restarts makes the health check fail. The env file of a program that `gridctl`
refuses to write during an upgrade is written with the next change of resources or the next start of the server. A program
whose creation fails in the moment in which the copy begins keeps its Linux user and its display, because `gridctl` refuses
to remove it then. The next creation fails and names it ("display 12 is already used by program 'scout'"), until
`sudo /opt/cybertron/vm/gridctl program-delete scout` removes it. Networks that need a proxy are not supported.
`gridctl update-cancel` on the command line in the same moment in which the last program finishes can come too late without
saying so: the upgrade then starts. Cancel on the page does not have this gap.

## 13. Admin power features (`server/cybertron/admin/`)

One object, `ctx.admin`, holds a `Feature` for each part. The runtime calls it at fixed places: `note` (something happened; never raises),
`before_model`, `before_tool`, `before_execute` and `run_ended`. The questions fail closed: when a check breaks, the call is refused. All
routes are below `/api/admin/` and get every check of `/api/` from `auth_middleware` (section 4): Origin, `Sec-Fetch-Site`, `X-Cybertron`,
the session in password mode, and the freeze during an upgrade. Programs cannot reach them (firewall, section 2). Every change is written to
the audit log and to the flight recorder. New data is only in tables and settings that begin with `admin_`, which an older version ignores.

**Together with Storage (section 4.6).** While `storage.py` copies the database in one go, every write would end that. So `may_start` and
`may_write` say no then, as during an upgrade; work that is under way and has a result to store waits (`after_maintenance`); what the flight
recorder is told is kept in memory and written afterwards with its own time (`maintenance_over`); and other devices get 503, except for the
kill switch, which ends the copying as it does in the browser, and the files of a job, which are not in the database. The copying does not start while files are put back to a snapshot (`Admin.busy`).

**Together with Use GPU (section 14).** A rule, or the limits of a trigger, can ask about any `gpu_*` tool, also about one that otherwise
only looks; that card has no `gpu` part. Where both want a question there is one card, and "always" is refused either way. Rules about files
cover `gpu_dataset_upload` (reads) and `gpu_artifact_fetch` (changes), whose paths count from the home folder. A phone can deny a GPU job but
not approve it, because it does not get the whole card. Work that a trigger or another machine has started cannot ask for a job at all. A
desktop that a restore starts again gets a fresh private `/dev`, as with `desktop-restart`. If Use GPU was
turned on while the files were put back, the desktop of a program with sudo stays off; the restore counts as finished and says so
(`"desktop": "off_beside_gpu"`).

### 13.1 Flight recorder

`admin/recorder.py`, page `web/js/admin/recorder.js`. The runtime tells it about every step (`Admin.note`), the audit log about every entry (`audit.listener`). It writes one row per event and never starts, repeats or changes anything: a replay is a walk over stored rows in the page.

Table `admin_events`: at, run_id, program_id, kind, category (`runs`, `security`, `admin`), actor, title, status, ms, tokens_in, tokens_out, cost, detail (JSON, at most 6,000 characters), size. Kinds: run_started, model_call, tool, file, approval, question, answer, rule, snapshot, trigger, machine, phone, suggestion, scorecard, run_ended, and change for an audit entry.

Secrets are hidden before a text is cut and before it is stored (`admin/redact.py`): every value Cybertron keeps itself (keys of providers, secrets of resources and MCP servers, keys of the admin features; also base64 and URL encoded), text in the form of well-known keys, what stands behind names such as password or token, and the signature in a signed address; and everything that the redactor of the stored secrets knows (section 15, "In texts"). An ordinary word that is a password and was typed into a chat cannot be recognized. Only the first 200,000 characters of a text are looked at; what follows is never kept.

Limits: 30 days (1 to 365), 200 MB (10 to 2,000) and 500,000 events; the oldest go first, checked every 200 events and every hour. SQLite reuses the freed space; the database file does not shrink by itself. While an upgrade runs nothing is written.

Cost: `admin_prices` holds dollars per million tokens per provider and model. Without a price the cost is "not known" and never counted as zero. When a server does not report tokens, they are estimated and marked.

A changed file is listed when a program used the file tools. What a shell command changed cannot be told from the command; the event says so.

| Route | |
|---|---|
| GET `/api/admin/recorder/runs` | `program`, `outcome` (`problems` or a run status), `text`, `before`, `limit` (1 to 200) |
| GET `/api/admin/recorder/runs/{id}` | the run and up to 500 events after `after` |
| GET `/api/admin/recorder/chains/{id}` | all runs of one chain between programs, up to 100 runs and 3,000 events |
| GET `/api/admin/recorder/changes` | events outside runs, `before` |
| GET, PUT `/api/admin/recorder/settings` | `on`, `days`, `max_mb` |
| GET, PUT `/api/admin/recorder/prices` | `prices: [{provider_id, model, price: {in, out} or null}]` |
| POST `/api/admin/recorder/clear` | deletes all events |

SSE `admin.recorder` `{run_id, program_id}`, at most about once a second per run.

### 13.2 Forwarding to a log collector

`admin/syslog.py`. Off by default. What the recorder notes is also sent to a collector as RFC 5424 messages over TLS with octet counting (RFC 5425), port 6514 unless changed. TLS 1.3 when the collector can, 1.2 otherwise, nothing older. There is no unencrypted way, neither UDP nor TCP. Forwarding works while recording is off.

The collector's certificate and name are checked against the authorities of the system, or against one that the user pastes. With a client certificate and key the collector can check the sender too (mutual TLS). The key is never sent to the page again. Sending without checking the certificate is a switch of its own, off by default, with a warning.

Message: facility 10 (security), 13 (changes) or 16 (runs); severity 3 error, 4 denied or stopped, 5 security, 6 other; APP-NAME `cybertron`, MSGID the kind; structured data `cybertron@32473` (the number RFC 5612 reserves for examples) with uid, category, program, program_id, run_id, actor, status, ms, tokens_in, tokens_out, cost, tool, action, what. Control characters are written as `\u001b`, so no text can pass for another message. At most 8,192 bytes; a value is cut at 256 bytes, and otherwise only the text at the end is cut. Contents (commands, paths, questions, what was written) are left out unless switched on. So are names that others choose: a tool of an MCP server is `mcp`, an unknown one `other`. The names of programs are sent. Secrets are hidden either way.

Queue: table `admin_syslog_queue`, 50 MB (1 to 1,000). When it is full the oldest lines are dropped, this is noted in the audit log, and the collector gets one message with their number. Syslog has no receipt: a line leaves the queue when the system of the collector has confirmed its bytes and the connection has lived for 5 more seconds, and is sent again after a break, so lines can arrive twice (same uid). What a collector has taken in and lost by itself is gone. A line waits with and without its contents; when contents are switched off, or the collector changes, the contents are deleted from what still waits. Retry after 2 seconds, doubling to 5 minutes.

Routes: GET and PUT `/api/admin/syslog` (`on, host, port, verify, contents, categories, max_mb, ca, cert, key`), POST `/api/admin/syslog/test` (sends one event with the given values over its own connection), POST `/api/admin/syslog/clear`. SSE `admin.syslog`.

### 13.3 Snapshots

A snapshot is a copy of the home folder of a program. It is taken by itself before something risky, or by the user, and
the files can go back to it.

**When.** `before_execute` is the last moment before a tool call runs. `risk()` sorts calls with the shell judge of 13.4:
harmless, *changes* files (writing, `mkdir`, the mouse and keyboard of the desktop), or *destroys* (deleting, every MCP
tool, and every command whose effect cannot be told). A run gets one before its first step that changes or destroys, and
another before a step that destroys when the last one is older than five minutes. When nothing has changed since the
newest snapshot, none is added. When none can be made, the work goes on, the chat says so once, and the recorder notes it.

**Who does the work.** The files belong to the program and the store belongs to root, so `vm/cybertron-snapshot` does it,
loaded by gridctl. Root never opens a file in the home: a child process becomes the program's user for good
(`setgroups`, `setgid`, `setuid`) and sends the contents through a pipe. It opens files with `O_NOFOLLOW`, so a link leads
nowhere, and the parent checks every path that arrives.

| Command | |
|---|---|
| `snapshot-create <slug> auto\|manual <max_mb>` | `{"why", "run_id"}` on stdin; answers `{id, files, size, added, left_out, removed}` or `{id, unchanged}` |
| `snapshot-list <slug>` | `{snapshots, bytes, unfinished}`, newest first |
| `snapshot-compare <slug> <id>` | what going back would do; the first 100 names of each kind |
| `snapshot-restore <slug> <id> <max_mb> [without]` | `{safety, written, deleted, failed, aside}`; `without`: the present files are not kept |
| `snapshot-delete <slug> <id>` | |

**The store** is `/var/lib/cybertron-snapshots/<slug>` (0700, root). Contents are kept once, compressed, under their
SHA-256; a snapshot is a list of entries. A file is read again only when its size, mtime, ctime or inode has changed; a
program cannot set its ctime. Files that changed in the last two minutes, and all files when going back, are always read. `gridctl program-delete` and uninstalling remove the store, and so
does `program-create` for a new account, because an older version of Cybertron does not know the store.

**Left out**, and left alone by a restore: `.cache`, the trash, the browser profile and `terminal.log`; pipes, sockets and
devices; files over 1 GB or that the program cannot read; other file systems. They stay where they are. Only when the
snapshot has something else in their place are they moved aside (`<name>.before-going-back`). Extended attributes are not kept, and hard
links come back as separate files. What a program with sudo changes outside its home is not covered.

**Limits.** 100,000 entries in one snapshot, also counting what is left out; 24 MB for all names; 9 minutes of reading; `max_mb` for the store of one program (100 to 100,000, default 2048); 30
automatic, 5 safety and 50 manual snapshots; none is made with less than 2 GB free. The oldest automatic ones make room.
Manual ones, the newest safety one and the one being gone back to are never removed by themselves. When those fill the
space, the new one is refused and everything else stays. Only a safety snapshot may go over the limit.

**Going back.**
1. Refused (409, `code: "working"`) while the program has a run, unless the request says `stop`. Runs that start from now on wait before their first step.
2. The journal `restore.json` notes that it begins and whether the desktop ran. gridctl stops the desktop and ends every process of the program. It cannot be started again until this is over.
3. A safety snapshot is taken, so that going back can be undone. Files and folders that the program has locked (`chmod 000`) are opened for it, so nothing can withdraw from this.
4. Everything new is written to `~/.cybertron-restore`. Until all of it is there and its SHA-256 is right, nothing has changed.
5. The journal notes that changes begin. Then files are deleted and moved into place, one rename each.
6. The journal notes that the files are done. The desktop starts when it ran before, and the journal goes. The chat and the history of the program say what happened.

Cut off in step 5, the files are a mixture. The journal then blocks new snapshots, the desktop and every
run of the program, and the restore is run again when the server starts, after a while, before the next run, or with "Finish it" on
the page. Going back to another snapshot also ends it. That is safe: what is right already is not touched. The journal and the
"everything is ready before anything changes" order are taken from the upgrade (section 12); its code works on the
installation and the database as a whole, so it is not shared. Both commands are refused while an upgrade copies.
The lock of gridctl is held only while units stop and start and while files change, not while they are copied.

**Without keeping the present.** A program can fill its home until no snapshot of it is possible. The page then offers to go
back without one, in a dialog of its own. Everything the snapshot does not have is then deleted first, without being listed
before, also files over 1 GB; what the snapshot had left out stays, with everything in it. All of the snapshot is read and checked before. This cannot be undone.

**Settings**: `admin_snapshots` = `{"auto": true, "max_mb": 2048}`. Nothing else is in the database.

| Route | |
|---|---|
| `GET /api/admin/snapshots` | settings, limits, and the number and size for each program |
| `PUT /api/admin/snapshots/settings` | `{auto?, max_mb?}` |
| `GET /api/admin/snapshots/{program}` | `{snapshots, bytes, unfinished, restoring, result, working, settings}` |
| `POST /api/admin/snapshots/{program}` | `{name?}`: make one |
| `GET …/{program}/{id}/changes` | what going back would do |
| `POST …/{program}/{id}/restore` | `{stop?, keep?}`: 202; `keep: false` is the way without a safety snapshot; the event `admin.snapshots` and the `GET` tell when it is done |
| `DELETE …/{program}/{id}` | |

### 13.4 Rules in plain language

`admin/rule_text.py` (sentence to check, check to words), `admin/shell_judge.py` (what a command does), `admin/rules.py` (enforcement, routes), page `web/js/admin/rules.js`.

**Sentences.** A sentence becomes a check only when every word of it is accounted for. Otherwise it is "guidance only": programs are told about it in their prompt, nothing enforces it, and the page says so. No model takes part. Kinds of checks: files (read, change, delete; inside or outside a folder, or anywhere), commands, groups of tools, websites, cost and tokens (per run or per day), hours and weekdays, everything. The actions are block ("never", "only") and ask ("ask me before", "without asking me"). The preview is written from the stored check, never from the sentence. A name of several words (a folder, a program to run) has to stand in quotation marks, so that no word is taken for part of a name by mistake.

**Enforcement.** `Admin.before_tool` runs before every tool call, and again after an approval, in the server, outside of the reach of the program and its model. The coding agent of the Code tab is checked in the same way, see Deviations "Code tab" (12). The outcome is nothing, an approval card (whatever the approval mode of the program, without "always allow"), or a refusal. A block beats a question. When a check breaks, or a stored check cannot be read, the call is refused.

*Commands.* The judge knows simple commands, quoting, `;`, `&&`, `||`, pipes, redirections, `cd`, and about 50 well-known commands with their options. Options count too: one that is not on the list for its command makes the command unknown. Everything else (variables, substitutions, functions, scripts, interpreters, unknown programs or options) is "unknown", and then the user is asked. Per rule the user can let unknown commands through; the rule is then marked "Enforced, with gaps". What is plain in a command is still judged when another part is not.

*Files.* Paths are resolved by the program's tool daemon (`POST /v1/paths`: the entry itself, and where it leads to when links are followed), so links and the working directory count. A delete rule also asks before a file that exists is overwritten. Changing hidden files at the top of the home folder, or anything in `~/bin`, asks, because they can change what commands do; that also holds for rules about commands, websites and the shell. Connected tools (MCP) and the mouse and keyboard ask, because their effect cannot be read off the call.

*Websites.* The addresses of `browser_navigate`, `browser_tabs` and `secret_http_request`, and of `curl` and `wget`. Links that are clicked and pages that forward are not covered.

*Cost.* Before every model call: what was used so far, plus the size of the next request. A model without a price asks once per run. An approval allows the same amount again. `admin_spend` holds the sums per day and program, also while the recorder is off. Calls that are on their way are counted with their estimate, so several programs together cannot pass the limit at once, and so is a call that was called off. The answer to the last call can go over the limit.

**Limits of the files check.** Time passes between the check and the action, so a process that a program started earlier could exchange a link in between. The tool daemon runs as the program's user. A program that changed its own shell settings before the rule existed is not noticed. Whoever needs a wall against a hostile program must not give it the shell at all ("never use the shell").

**Built in**, shown and not editable: the kill switch; a tool call that contains a key of a provider or of an admin feature is refused; approvals and rules cannot be reached by programs; a check that fails refuses.

**Extra AI check**, off by default: after the fixed rules let a risky call pass, the program's model is asked whether the user wanted it. It can only add a question. When it fails, the fixed rules stand alone.

Tables: `admin_rules(text, kind, compiled, enabled, program_ids, unsure)`, `admin_spend(day, program_id, cost, tokens)`. At most 100 rules of 300 characters.

Routes: GET, POST `/api/admin/rules`; PUT, DELETE `/api/admin/rules/{id}`; POST `/api/admin/rules/preview`; POST `/api/admin/rules/test` (`program_id, tool, args`, and `rule` for one that is not saved; nothing is run); PUT `/api/admin/rules/settings` (`ai`). Every change is logged with category security. SSE `admin.rules`.

### 13.5 Model scorecards

`admin/scorecards.py` (queue, numbers, routes), `admin/score_tasks.py` (questions and checks), `admin/score_code.py` (judges code without running it), page `web/js/admin/scorecards.js`.

**A test** asks a model 33 questions in a round (1, 2 or 4 rounds): 9 coding, 8 writing to an exact order, 8 following instructions, 8 using tools, and the tasks of the user. The rounds ask different questions; the same round asks every model the same ones. Every answer is judged by a fixed check, never by a model. So "writing" means that a text keeps to its length, form and facts, not that it is beautiful.

**Code is never executed.** The server holds all keys, so a function that a model wrote is read as a syntax tree and worked through by a small interpreter of its own: numbers, texts, lists, loops, functions. It has no imports, no attributes besides a list of methods, and limits for steps, memory, number size and depth. Because one single operation can also take for ever, all of this happens in a process of its own, without environment, with 5 seconds of processor time and 512 MB. Code that uses an unknown part of Python counts as "not judged", neither right nor wrong. So does an answer that was cut off at the longest length (4,000 tokens, or the limit of the provider).

**Numbers.** Each share comes with its 95 % range (Wilson). Two models are called different only when the range of their difference (Newcombe) does not hold zero; otherwise the page says "Too close to call". A role is a weighted mix of the four kinds:

| Role | Coding | Writing | Instructions | Tools |
|---|---|---|---|---|
| Manager | | 20 % | 45 % | 35 % |
| Developer | 50 % | | 25 % | 25 % |
| Reviewer | 25 % | 25 % | 50 % | |
| Researcher | | 25 % | 35 % | 40 % |
| Writer | | 60 % | 40 % | |
| Assistant | 25 % | 25 % | 25 % | 25 % |

The kind of role of a program is found by words in its role text. `scorecards.fit(provider_id, model, role)` answers `good`, `ok`, `poor` or `unknown` with a sentence; the page shows it for every program ("Your programs"), and a later team check can call it. Tasks of the user count in a comparison only when both models got the same ones.

**Warnings.** When a program gets another model that did clearly worse for its role than the one before, and when a model did clearly worse than in its own test before (here each of the four kinds needs 98.8 %, because four are compared at once). Also in the recorder.

**When it runs.** One test at a time, only while no program has a run, the kill switch is off and no upgrade runs. When a program begins to work, the question that is open is given up and asked again later. A test can be stopped, and goes on after a restart. Three failures in a row end it. Testing new models by themselves is a switch, off by default. Before a test the page says how many questions and tokens it takes, and the cost when a price is known. The cost of tests does not count towards cost rules (13.4).

**Memory and context length** come from Ollama (`/api/show`, `/api/ps`), and only when the server is on this machine or in this network. Other servers do not tell them; then the page says "Not known". The speed is the median of the answers with at least 50 tokens, with the time for reading the question in it.

Tables: `admin_scores` (30 tests kept for each model, answers cut at 600 characters), `admin_score_tasks` (at most 50). Settings: `admin_scorecards_auto`, `admin_scorecards_seen` (the model a program had before).

Routes: GET `/api/admin/scorecards`; GET `/api/admin/scorecards/model?provider_id=&model=`; POST `/api/admin/scorecards/run` (`provider_id, model, rounds`), `/stop` (`id`, or all), `/seen` (`program_id` or `test`: hides its warning), `/tasks` (`name, kind, task, how: exact | contains | without, answer`); DELETE `/api/admin/scorecards/tasks/{id}`; PUT `/api/admin/scorecards/settings` (`auto`). SSE `admin.scorecards`.

### 13.6 Triggers

`admin/triggers.py` (queue, limits, routes), `admin/trigger_sources.py` (looking at the sources), page `web/js/admin/triggers.js`.

A trigger has a source, a task in the user's words, and a program or a team that does it (for a team: its manager at that moment). It is made switched off. Switching it on shows what starts it, who starts, the task and the limits. What was there before does not count as new.

| Source | How it is looked at |
|---|---|
| time | the schedules of routines: every N minutes, hours or days, or five cron fields |
| folder of the program | every 20 s through the tool daemon; a new name counts once its size is the same in two looks; at most 5000 files, hidden files are left out |
| email | every 2 min, IMAP over TLS with a checked certificate, read-only, nothing is marked as read; at most 5 messages in one look, and never more than the queue has room for and 256 KB of each; attachments are only named |
| code push | every 3 min, the branches of a git server over https, as `git ls-remote` does; no redirects are followed |
| web form | `POST /hook/<secret>` on the encrypted listener (13.7), form or JSON up to 64 KB; only the hash of the secret is kept |

**From an event to a run.** An event becomes a row in a queue: at most 20 waiting for each trigger, what comes on top is dropped and listed, and what has waited for 24 hours is dropped. A trigger has one run at a time, and limits per hour (6, at most 60) and per day (24, at most 500). All triggers together start at most 60 runs an hour. Nothing starts while the kill switch is on, the key of the program's AI provider is locked (section 15), an upgrade runs, the program is paused, or the program is busy. A time that comes while the last run is not finished is skipped. A failing source is asked less and less often, up to every 4 hours, and its trigger is switched off after 10 failures in a row; also after 5 failed runs in a row.

**What such a run may do.** What arrived was not written by the user. It reaches the model between two lines with a random mark, as information. That alone is no protection, so the server decides: in a run that a trigger started, only a fixed list of tools works without a question (reading, writing files that are not hidden and not in a `bin` folder, looking at the screen or the page, commands whose whole effect is known and that contact nobody). Everything else waits for an approval card, also in a program whose approvals are switched off, and the card says that a trigger started the work. A tool that is added to Cybertron later asks by default. Rules (13.4) apply on top.

What arrived stays in the conversation of the program after such a run. A later run that the user or a routine starts has the normal rights of the program again, and the model can still read the text then. Whoever lets a program without approvals be started by strangers (mail, web form) should give that work to a program of its own.

**Limits.** A program can put files into the folder that it watches and so start itself again; only the limits stop that. The sender of an email can be faked. Who knows the address of a form can use it. Signatures of web hooks are not checked.

Tables: `admin_triggers`, `admin_trigger_runs` (the contents of an event are deleted when its run starts or it is dropped; rows go after 30 days). Mail passwords and repository keys are never returned, and hidden in the recorder. They are not encrypted yet (section 15). Changing the mail server or the account needs the password again.

Routes: GET, POST `/api/admin/triggers` (`name, kind, program_id | unit_id, task, config, secret, per_hour, per_day`); PUT, DELETE `/api/admin/triggers/{id}` (`enabled` too); POST `/api/admin/triggers/{id}/test` (looks at the source, starts nothing); POST `/api/admin/triggers/{id}/address` (form: a new address, shown once); GET `/api/admin/triggers/{id}/runs`. At most 50 triggers. SSE `admin.triggers`.

### 13.7 The connection for other devices

`admin/devices.py`, page part `web/js/admin/devices.js` (shown under Machines, Phones and Triggers).

The pages and the API have no login by default because nobody else reaches them. So another device never gets there. It talks to a second listener on port 7718 (7719 when the pages use 7718), which is off until the user switches it on, speaks TLS 1.2 or newer only, and knows only the routes below and those of 13.6, 13.8 and 13.9. None of the pages and none of `/api/` exist there. Programs cannot reach it: `gridctl` adds a firewall rule for the port next to the one for the pages (`link-port any`).

**Certificate.** It makes its own (P-256, in `link/` of the data folder, readable by the server only). There is no authority for a computer at home, so the pairing link carries the SHA-256 fingerprint, and a device must compare it before it sends anything.

**Pairing.** The user makes a link `cybertron://pair?address=&port=&kind=phone|machine&code=&certificate=`. The code works once and for 10 minutes. `POST /v1/pair {kind, code, name}` answers with a token and a six-digit number. The device can do nothing until the user has confirmed it on the page, where the same number must be shown. A device that is not confirmed within 10 minutes is forgotten. The token (256 bit) is sent as `Authorization: Bearer <id>.<secret>`; only its SHA-256 is kept. Removing a device cuts it off at once, also an open stream. Switching the connection off cuts off all.

Limits: 50 devices, 20 wrong codes or form addresses a minute from one address, 300 connections, of which 40 without a token, and 200 requests at the same time; 10 seconds for the TLS handshake and 20 for a first request; 64 KB for a body except job files and reports (512 KB). Every pairing, confirmation and removal is logged with category security.

**Where it cannot be reached.** The launcher for the Mac passes only the port of the pages on, and only to the Mac itself, so there other devices cannot connect. Under WSL it needs a forwarded port. On such a computer Cybertron can work for another one (13.8), but cannot be the main one for phones, machines or web forms. The Machines page says so.

Table `admin_devices`; setting `admin_devices` (`on`, `address`). Routes of the page: GET `/api/admin/devices`; PUT `/api/admin/devices/settings`; POST `/api/admin/devices/code` (`kind`); POST `/api/admin/devices/{id}/confirm`; DELETE `/api/admin/devices/{id}`. Routes of a device: POST `/v1/pair`, GET `/v1/me`, POST `/v1/unpair`.

### 13.8 Extra machines

`admin/machines.py` (hands out jobs), `admin/worker.py` (does them), page `web/js/admin/machines.js`.

A worker is another Cybertron, on a Mac, a PC or a Linux server. It connects to the main one and never the other way round, so it works behind a router and in a virtual machine. On the worker the user pastes the pairing link and chooses the program that does the jobs.

**A job** is a text of up to 20,000 characters, up to 20 files of up to 200 MB from the home of a program, and the wish for a certain machine or for a graphics card. It leaves this computer only after a yes to exactly this job: in the dialog of the page, or on the approval card when a program uses the tool `machine_job`. That tool always asks, also in a program whose approvals are switched off. `machine_job_result` reads the state and the result. Both tools exist only while a machine is paired.

**On the worker** the job is a message to the chosen program. It runs in that program's sandbox, with its model, its approval mode and the rules of the worker. The main computer decides what is asked, never how much is allowed. Files go to `~/work/<number>`; what the program puts into `results` there is sent back, to `~/jobs/<number>/results` of the program that asked. The SHA-256 of each file is noted when the user says yes, and only a file that is still the same is sent. The result is marked as written by a program.

**Order and failures.** A worker does one job at a time and waits for the next one with a request that stays open for 25 seconds. At most 30 jobs are open, and the last 200 are kept. A job that did not arrive is sent again, at most three times. A job whose worker was restarted fails and is not started twice. Cancel, and the kill switch on either side, stop it, also in the middle of a file.

**Not covered.** A program is not moved as a whole: its desktop, its brain and its conversation stay where they are, and jobs are what is spread. A job is not divided over several machines. The worker reports processors, memory and NVIDIA graphics cards (`nvidia-smi`); other cards are not noticed.

Tables `admin_jobs`, `admin_work`; setting `admin_worker`. Routes of the page: GET `/api/admin/machines`; POST `/api/admin/machines/jobs`; GET `/api/admin/machines/jobs/{id}`; POST `/api/admin/machines/jobs/{id}/cancel`; POST `/api/admin/machines/worker/pair`; PUT, DELETE `/api/admin/machines/worker`. Routes of a worker: POST `/v1/work/next`, `/v1/work/{id}/report`, `/v1/work/leave`; GET `/v1/work/{id}/files/{n}`; PUT `/v1/work/{id}/results/{name}`. SSE `admin.machines`.

### 13.9 Phones

`admin/phones.py`, page `web/js/admin/phones.js`. This is the part that a later app for iOS or Android talks to. No hosted service takes part: the app holds a stream open or asks from time to time. A push that wakes a sleeping phone needs the services of Apple or Google and is not part of this.

| Route | |
|---|---|
| GET `/v1/alerts?after=<cursor>` | new alerts, everything that waits for an answer, the programs and whether they work, the kill switch |
| GET `/v1/stream` | server-sent events `alert`, a sign of life every 25 seconds |
| POST `/v1/approvals/{id}` | `decision` approve or deny, and the `nonce` of the alert |
| POST `/v1/programs/{id}/stop` | stops the run of a program |
| POST `/v1/kill` | the kill switch, on only |

Alerts are: an approval is needed, it was answered, a run has finished, failed or reached its step limit. The last 200 are kept in memory. The cursor changes with every start of the server; an old one gives everything.

An answer goes through `Runtime.resolve_approval`, as a click in the browser does, with the same checks. The nonce ties it to exactly what was shown, so an answer that was recorded or comes late does nothing. A phone can do less than the browser: it cannot allow a tool for good, change a setting, give work, or switch the kill switch off, and what is too long to show (3,000 characters), or has something hidden in it, it can only deny. Every action is logged with the name of the phone. Secrets are hidden in what it gets.

POST `/api/admin/phones/{id}/test` sends a test alert.

### 13.10 Role suggestions

`admin/suggestions.py`, page `web/js/admin/suggestions.js`.

**A review** looks at the runs of a program since its last review in which something failed, was denied or ran out of steps (at most the last 10, 24,000 characters, secrets hidden), and asks the program's own model for at most five small changes to its instructions, the brain file `IDENTITY.md`. When nothing went wrong, no model is asked. The user starts a review, or switches on that they start by themselves: after runs with problems, when the program is free, at most every 6 hours, also when the last one failed. That switch is off by default.

**A suggestion** is an exact text that occurs once in the instructions, what stands there afterwards (at most 2,000 characters), and a reason. One that does not fit, was decided before, or has characters in it that cannot be seen is dropped. The page shows the difference line by line.

**Nothing changes without a click.** What the model read can come from a web page or a mail, and can try to get itself into the instructions. So a suggestion is only stored. Accepting it sends the hash of the instructions the user has seen; the server writes only when they are still the same. Fixed checks mark suggestions that speak of approvals, passwords, addresses, commands, hiding something or ignoring something, and those that take a word such as "ask", "only" or "never" away. A program has no tool and no route for any of this.

**Undo.** An accepted change can be taken back. When the instructions were changed elsewhere since, only this part is taken back; when its place was changed too, the page says so.

Tables `admin_reviews` (20 for each program), `admin_suggestions` (200); setting `admin_suggestions_auto`. Routes: GET `/api/admin/suggestions`; PUT `/api/admin/suggestions/settings` (`auto`); POST `/api/admin/suggestions/review` (`program_id`), `/{id}/accept` (`hash`), `/{id}/reject`, `/{id}/undo`. SSE `admin.suggestions`.

## 14. Use GPU

Programs can have models trained on the GPU of the computer that Cybertron runs on. The VM has no access to the GPU. A service on
the computer (`hostgpu/`, started by the launcher) does the work, and the control server asks it. What both sides have to agree
on (tools, arguments, limits, digests, the signed messages) is in `common/cybertron_common/hostgpu.py` and nowhere else.
Here: the server's half (`gpu.py`, `gpu_tools.py`, `gpu_units.py`, `api_gpu.py`) and `gridctl`.

**Who decides.** Installing, turning on, and allowing it again after a halt are decided on the computer. The server can only leave
one line of a closed list (`gridctl gpu-request put`), which names no path, address, package or command and carries the nonce
that the computer published last, and for `on` the SHA-256 of the list of what would be installed that the owner was shown.
Turning off works from both sides.

**The folder** `/run/cybertron-hostgpu` (root:cybertron 0750, in memory):

| file | written by | content |
|---|---|---|
| `offer.json`, `beside.json`, `progress.json` | `gpu-host-state` | what the computer can do and would install; nonce and sign of life; how far a request is |
| `request` | `gpu-request put` | the one line that waits. `off` replaces any other; another one is refused while one waits, and is dropped after two minutes |
| `link/link.sock` | the ssh server, as the login user | the other end of the service's socket. No TCP port at either end |
| `linked`, `key` | `gpu-link on` | the marker that it is on; the key of this session |
| `sudo-<slug>` | `program-sudo … on` | this program had sudo since it was last stopped |

`gpu-link prepare` makes `link/` for the login user, who gets through the folder above it with an ACL entry. `gpu-link on` gives the
socket to `cybertron` and leaves its mode 0600. Before it connects, the server checks that the folder is root's, that nobody
else can write to it or enter it, and that the socket is its own. Both sides prove that they have the key, and every message is
signed and numbered.

**Sudo.** A program with sudo is root where the connection ends, so the two never run at the same time. `gpu-link on` sets the marker
first and then looks for programs that run and have sudo, had it since their last stop, or have a process of root. A `sudo` that
only asks for a password is not counted: everybody can start one, and what it runs after a yes is a process of its own.
`program-sudo … on` and every start of a desktop of a program with sudo look for the marker and are refused. The server ends the
connection before it asks for either, and when it finds sudo that it did not know of.

**Tools.** They are offered only to programs with `host_gpu_tools`, which is off by default. `gpu_capabilities`,
`gpu_workspace_list`, `gpu_job_status` and `gpu_job_cancel` do not ask, and the last two work only for the program's own jobs.
All others ask the owner **every time**, in every approval mode; they cannot be in `allowed_tools` and there is no "always
allow".

Only a run that the user started in the chat can ask: not a routine, and not a run that has to do with a message from another
program. One exception: the manager of a unit can ask for a job **for that unit** (argument `unit`) in such a run too, when the
user is at the beginning of the chain, the run is not read-only and no routine has a part in it. Uploads and copies of results
take no `unit` and have no exception.


- The approval has a card (`Approval.gpu`): `{"title","facts":[[label,value]],"warnings":[str],"minutes","memory_gb","details"}`.
- After the yes everything is checked again, and the digest is computed again from what is about to be sent. The service computes
  it a third time from what has arrived, and takes each approval once. Its id is `a<number>-<random>`, because approval numbers
  can come again after a chat was reset.
- Open approvals expire when Use GPU is turned off or halted, with the kill switch, when a program gets sudo, when the program's
  switch goes off, and when the service was started anew.
- What the service would refuse is refused before the owner is asked: no room or time left today, a name that is taken, a model that
  the tool cannot work with, fewer examples than `batch_size`.
- A dataset is copied first (`<data dir>/gpu-spool`), then checked: form and size (`hostgpu.check_dataset`, the same check that the
  service makes), and whether it contains a secret that the program can use. While one of those is locked (section 15), nothing can
  be said about that, and the copy is refused. The owner approves the copy. Its content is never in arguments, messages or the audit log.

- Datasets and results belong to a program by its slug and its time of creation (`created` in `workspace`), as its jobs do. A new
  program with the name of a deleted one sees nothing of the old one.
- A job is written down before it is sent. When the answer gets lost, the job is found at the next contact by its approval and
  belongs to the program that asked; when the service does not have it after two minutes, it is forgotten and costs nothing. What
  still waits to be sent when Use GPU, Stop all or the kill switch ends everything is not sent.

**GPU hours of a unit.** The owner sets how many hours a unit has in 7 days (0 to 168, none by default) in the unit's settings under Teams
or under Settings > Use GPU. They
limit what is asked and permit nothing: the owner still approves every job. A job with `unit` is refused, without a question to the
owner, when the program is not the unit's manager at that moment, when the unit or one above it is paused, when the unit has no
hours, or when what was used in the last 7 days, plus what is planned for jobs that wait or run, plus the estimate of this job is
more than the hours. All of it is checked again after the yes, in the same step that takes the hours. A job that waits or runs counts
with its estimate, or with its time so far when that is longer; once it has ended, the time it really ran counts, without pauses.
A job that never began costs nothing. Hours belong to the unit's id: a new name or another manager changes nothing, and a deleted
unit's hours go with it. A clock that is set back gives no new hours. Pausing a unit stops new jobs, not those already accepted.
The result belongs to the program that asked.

**Routes.** Every POST answers what `GET /api/gpu` answers. Those marked * need `{"confirm":true}`, and together with `test` they work
only from the addresses from which upgrades can be switched on (§12).

```
GET  /api/gpu             → {"state":"unavailable|off|setting_up|on|running|paused|halted","reason","help","platform":"mac|windows|linux",
                             "locked","can_switch","preview","device","largest_billions","offer","offer_digest","free_gb","memory_in_use_gb",
                             "progress":{"phase","done","total","failure","message","detail","request"}|null,"checked","jobs":[Job],"usage","limits",
                             "guide","sudo_programs":[name],"was_on","comes_back","last_test":{"ok","at","message"}|null,"tools":[name],
                             "connected","host_update"}
POST /api/gpu/on *        {"offer_digest"}: 409 gpu_offer_changed when the list is another one now
POST /api/gpu/off         ends the jobs too; what they saved last is kept
POST /api/gpu/stop        the same, and tells the service again later when it has not heard it
POST /api/gpu/pause | /resume                                     POST /api/gpu/test
POST /api/gpu/clear-halt *                                        POST /api/gpu/remove-install *
POST /api/gpu/converter * {"offer_digest"}                        POST /api/gpu/models * {"name","add":bool}
POST /api/gpu/ollama *    {"program","model","name"}: a finished model; this click is the approval
POST /api/gpu/jobs/{program}/{job}/cancel
GET  /api/gpu/workspace   models, and datasets and results of every program
GET  /api/gpu/log         → {"entries":[{"at","text","who"}]}, newest first, from both sides
GET  /api/gpu/units       → {"units":[{"id","name","hours":number|null,"used_hours","queued_hours"}]}, ids as text
PUT  /api/gpu/units/{id}  {"hours":0..168|null}: 0 and null = none. Giving hours works only from the addresses from which upgrades
                          can be switched on; taking them away works from everywhere. Answers as GET; 404 for an unknown unit
```

`connected`: there is a key, whatever `state` says. The page then always offers Turn off. `request` in `progress`: the verb it belongs to,
`""` when it is not known (asked for at the computer itself, or before this start of the server). `tools`: those that can be used
now. `comes_back`: the server will turn it on again by itself. Unfinished progress of a helper that is silent is left out.

Each nonce works once, also after an `off`. After a request the server waits up to ten seconds for the next one. The log has an entry
when something was asked for and another when it is done or did not work.

While the data file is copied (`maintenance()`), the background loop goes on asking the service, which is its sign of life, and writes
nothing. What has changed is taken over when the copy is done. Off and Stop work then, and end the copy when they have to write.

`/api/state` has `"gpu":{"available","state"}`. `off`, `stop` and `pause` read no body and work during an upgrade too. Error codes:
`gpu_unavailable`, `gpu_off`, `gpu_not_linked`, `gpu_halted`, `gpu_busy`, `gpu_sudo_block`, `gpu_bridge_on`, `gpu_offer_changed`, `gpu_limit`, `gpu_budget`,
`gpu_job_unknown`, `not_available`, `locked`, `confirm`, `invalid`, and those of the service.

**Ending things.** The kill switch ends all GPU jobs. So does deleting a program, or starting its chat over (reset), for its own. What has to be ended is written down
before it is said (`gpu_cancel_owed`), is said again at the next contact, also after a restart of the server, and until then no
job can start. Without an answer for some time the server ends the connection. `feature-lock gpu on` ends it too, and then only
`off`, `model-remove`, `remove-install` and `host-update` can be left as a request (a Mac that is locked and off fetches none).
An Off that comes while Use GPU is being turned on, by the owner or by itself after a restart, wins.

**After a restart or an upgrade.** `gpu_was_on` is the owner's wish. It is written down when Use GPU is really
on, not when it was asked for, and ends with their own Off or Stop, here or at the computer itself. `beside.json` says why it is off:
`ended` is `owner` (turned off, halted or stopped at the computer), `failed` (the service went away by itself) or empty. After `failed`
the server leaves `on` again, at most three times an hour; then it stays off, and the page says so. Once per start of the
server, after the computer was heard, it leaves `on` by itself when nothing is in the way and all that the list names is installed
already; something new to install is a new question. The audit log says so. If the installed version brought newer files for the
computer (`/opt/cybertron/hostgpu/host-bundle.tar` and `.sig`), it asks with `host-update` first. That also happens when Use GPU stayed on,
but not while a job runs or waits, and never with older files than the computer has.
The computer fetches them with `gpu-host-bundle`: a tar of exactly two files. The Mac uses them only when the signature is by a
key it has, the SHA-256 is the one in the request, every name is on its own list, nothing is missing, no entry is a link or a
folder, and the version is not older than its own. Everything is unpacked and checked in a folder beside the installed files first.
An interruption before that folder is complete changes nothing; after it, the next start of the helper finishes the upgrade.

- **Turning on again.** The launcher keeps the wish itself as well, so this also works after `cybertron upgrade` in the terminal. It
  turns Use GPU on only when its own test passes, and tries at most three times, again only when the connection was the
  problem. Jobs that were approved go on; no other job starts. If the list of what is installed changed, it installs nothing and
  stays off with the reason `changed`, and the page asks.
- **Keys on the computer** follow the rule of the updater (§12). A signed bundle may bring a new `release-signers`, but that list must
  accept this very bundle. An upgrade by hand keeps the installed keys unless `--replace-release-key SHA256:...` names exactly
  those in the folder.
- **Locked and off:** no request reaches the computer, `host-update` included. The files then come with the installer or `cybertron
  upgrade`, or with the next start of Cybertron after `gpu unlock`.
- **What a job had saved** stays for 7 days after it failed or was cancelled, counts towards the limit of the workspace, and is then
  removed, with an entry in the log (`job.saves_removed`). This happens while the service runs. Processes that a crash of the service
  left behind are ended when it starts.
- **Windows:** the release has a signed bundle too, but the Windows helper does not offer `host-update` yet. There the files come with
  `Install-Cybertron.ps1`.

### Use GPU on Windows (Preview)

**Parts.** `windows/Cybertron-Gpu.ps1` is the helper (one per account, a named mutex), started by
`Start-Cybertron.ps1` once the grid answers, also at sign-in. It is the Windows counterpart of the
Mac's helper: the same words of `gridctl`, the same forms, nonce, offer digest, lock, halt and rule
about sudo. `windows/gpu-distro.sh` is the inside of the distribution. The service is the same Python
service with the backend `windows-cuda-wsl`.

**Distribution.** `Cybertron-GPU`, imported from a listed root file system into
`%LOCALAPPDATA%\Cybertron\gpu\distro`. Automount, interop and systemd are off in its `wsl.conf`. Code
and packages belong to root; the service runs as `cybertron-gpu` and owns its data only. The helper
touches a distribution only when both its name and its folder in the registry are these.

**Link.** Both distributions share one kernel and one network, so a TCP port or an abstract socket
would be open to every account in either of them, and `/mnt/wsl` is a folder both can write to. So
there is none of these: a relay in each distribution (`cybertron_hostgpu/relay.py`) speaks frames over
its standard input and output, and the helper joins the two `wsl.exe` processes. In the programs'
distribution the relay listens in the folder `gpu-link prepare root` makes, and `gpu-link on` gives the
socket to the server. The relay does not know the key. The key passes through the helper's memory and
standard input; it is on no command line and in no file.

**Sandbox.** bubblewrap with new user, mount, pid, network, ipc and uts namespaces, an empty file view
with single read-only mounts, and no capabilities, plus a seccomp filter of our own that the job sets
before it loads any package. The filter also closes vsock, and new programs. bubblewrap was chosen over
`unshare` because it needs no root and builds the file view before the job starts. The self-test runs
before every job, and every forbidden thing in it has to fail. The card's device (`/dev/dxg`) has to
stay open to the job: a flaw in that driver is outside what the sandbox can stop.

**Runner.** LoRA on stored full-precision models, QLoRA on 4- and 8-bit ones; evaluate, fuse, quantize
and GGUF take the same closed job description as on the Mac. Saves hold weights and the position in the
data. The optimizer starts anew after a pause, as on the Mac. A guard watches the card's memory and ends
a job it can no longer watch.

**Lock.** `LockGpu` = 1 (DWORD) in `HKLM\SOFTWARE\Policies\Cybertron`; for one account the file
`gpu\LOCK` (`-Mode lock`).

**Upgrade and removal.** The installer ends Use GPU first and leaves a mark; the next helper turns it on
again after the test. The Windows files come with the installer, so the offer never has `host-update`.
"Remove" in Settings takes the tools; models, results and the record stay. `-Uninstall -RemoveDistro`
removes the distribution.

**Lists.** `windows/gpu-install.json` and `windows/gpu-models.json` are empty with `released: false`. A
released list without `min_driver` and `min_wsl` still counts as "not yet".

**Not proven.** Nothing of this was run on Windows, in WSL, or on a GPU. The Python and shell parts have
tests with stand-ins; the PowerShell has `windows/tests/Test-CybertronGpu.ps1`, not yet run.

### Devices and older versions

**Programs never get a GPU device.** Jobs run outside the programs' machine; no GPU is ever passed into the grid, on any platform. This
holds for a container too, should there be one, and a later Windows or Linux backend has to run its jobs in an environment of its own.
Both program units have two layers:

1. `DevicePolicy=closed` with `DeviceAllow=` for `null`, `zero`, `full`, `random`, `urandom`, `tty`, `ptmx` and `char-pts`. No FUSE, loop, tunnel or
   KVM device. Not `PrivateDevices=`, which implies `NoNewPrivileges=` in a unit with `User=` and would break sudo.
2. A small `/dev` with only those, `pts`, `shm` and the usual links: `/var/lib/cybertron-dev/<slug>`, made by `gridctl`, bound with
   `BindPaths=-…:/dev`. Without the folder the unit starts with the ordinary `/dev`, and layer 1 stands alone.

`gridctl devices-check` starts a unit with the same settings (`systemd-run`, read from the installed unit file) as user `cybertron`, opens each
device, a terminal and shared memory, and tries a harmless device that is not on the list and that root could open outside. Only
`EPERM` counts as the device rule at work. If the private `/dev` does not work there, it is not used, and the trial is repeated
without it. A folder that a running desktop may use is renamed, never emptied; the next start of the machine deletes it.
`device-gate.sh` runs first in both units and ends them with 77 when a GPU can be opened from inside. A missing layer alone does
not stop a desktop.

Under WSL `provision.sh` writes `[automount] ldconfig=false` and `[gpu] enabled=false`. `--wsl-keep-gpu` writes `true` instead and is remembered in
`/etc/cybertron/allow-wsl-gpu`; programs get no GPU either way. Model calls are made by the control server, so none of this touches them.

**Older versions** ignore the column `host_gpu_tools` and the tables `gpu_jobs`, `gpu_unit_budgets` and `gpu_unit_hours`, and keep them
(`tests/test_gpu_compat.py`). Hours of units that an older version deleted are removed at the next start.

**Limits.** On Linux without such a computer
around it, and wherever no launcher has been heard, the state is `unavailable` with a reason.

## 15. Stored secrets

**What is a secret.** `providers.api_key`, the values of `providers.headers`, the values of `resources.env`, and the values of
`headers` and `env` in `resources.mcp`. Names are not secret. Something typed into a URL, a location, notes, `mcp.args` or
`extra_body` is not treated as a secret.

**At rest** (`secretbox.py`, `vault.py`). Each value is a token `cybsec1:<key id>:<base64url(nonce + ciphertext + tag)>` in the
column it always had: ChaCha20-Poly1305 (RFC 8439), with its purpose (`provider.api_key`, `resource.env:NAS_PASSWORD`, ...) as
associated data, so that a token cannot be moved to another field. The cipher is written in Python, because nothing may be installed
with pip and the standard library has none. It is checked against the vectors of the RFC; it does not run in constant time.

- The *data key* encrypts the values. It is in `settings.secrets_keyring`, encrypted with the *store key*.
- The *store key* is never in the database, on a command line, in a log or in an answer.

| Where Cybertron runs | Store key |
|---|---|
| started by the Mac launcher | an item of the login keychain, service `io.github.mrlazerus.cybertron.secrets` |
| started by `Start-Cybertron.ps1` in WSL mode | a file below `%LOCALAPPDATA%\Cybertron`, encrypted with DPAPI for the Windows user |
| anywhere else (Linux without a launcher, a VM in ssh mode) | `systemd-creds` with the host key of systemd, which only root can read and which is on the same disk. A TPM is not used |

The server is the user `cybertron` in the VM and reaches no keystore of the host. The launcher hands the key over through stdin
after each start (`gridctl secrets-key`), root puts it into `/run/cybertron-secrets`, which is memory, and the server reads it there.
A new grid begins with a key of `systemd-creds`; when the launcher's has come, the data key is encrypted with that one, and root's
is deleted (`secrets-adopt`), after the change has reached the disk. Until then the data key is encrypted with both, so a restart in between,
or a launcher that then brings another key, locks nothing. While the machine runs, the first key that arrives counts and another one is refused.

Where `systemd-creds` does not work, there is no key of this machine and the first one is the launcher's. So root writes down the id of a key
before it puts it into `/run` (`/etc/cybertron/secrets/pending.json`), and the server has every key of a keystore that the database depends on
recorded (`secrets-adopt`, `store.json`), also when there is no other one to delete. As long as an id is written down, the launchers make no other key,
root takes none and makes none of its own. The exception (`replaceable`): this machine had its own key when that one came, and has it now, so that it
opens everything. When nothing is encrypted with a key of a keystore, the server has the note removed (`secrets-settle`). Starting over (`POST /api/secrets/reset`) always leads to a state
in which a new key can come.

| State (`GET /api/secrets`) | |
|---|---|
| `ready` | encrypts and decrypts |
| `plain` | nothing is encrypted and there is no key: old values work, new secrets are refused (503, code `secrets_locked`) |
| `locked` | there are encrypted values and not their key: they stay as they are, what needs them says so, new secrets are refused |

Nothing makes a new key while encrypted values exist. Only `POST /api/secrets/reset`, after the user has confirmed it, gives up
what cannot be read. Names of what has to be entered again are then in `lost`.

**Migration.** At the start and whenever a key arrives; in one transaction, so an interruption leaves all or nothing; again and
again without an effect. Afterwards the database is compacted and its WAL emptied (`secure_delete` is on), when no program is working or after an
hour. When the disk is too full for that or the file is larger than 1 GiB, it is tried again every hour, and `compacted` in `GET /api/secrets` stays
false: unused parts of the file can then still hold older values. The same goes for a copy. All of this also waits while an upgrade waits, and while the storage
management (§4.6) works on the database or has a large write-ahead file left to copy back; its `full` counts as compacting too; while it copies the whole database, nothing is encrypted either. `min_from` stays: an older version reads the tokens as if they were keys, so it starts and works, but
API keys have to be entered again. The rollback of an upgrade does not need that, because it restores the database of that version.

**Copies.** A database that is copied has tokens in it. The copy that the updater makes before an upgrade (§12) is never changed while the
upgrade can still need it. In the first upgrade from a version without encryption it therefore holds the secrets as they were until the
upgrade has ended; then the server encrypts them in it. There is no export of users, programs or diagnostics in this version. On another
computer, a restored database is `locked`, and the secrets have to be entered again.

**What a program gets.** The env file of a program is in `/run/cybertron-env/<slug>.env` (memory). `resources.delivery` decides for each resource:

- NULL or `program`: its variables are in that file, and the program can read them. This is the default, and it is the only
  way for command line tools, ssh, databases, file shares, signatures and secrets in a request body.
- `server`: they are never in the file. Possible for a resource of any kind but `mcp` whose location is an http(s) address. Handing them over, or
  another scheme, host or port in the location, needs the values again.

With both, the tool `secret_http_request` (`secret_requests.py`) uses them without showing them. It is offered when the program has a resource with an
http(s) location and variables, but not in a run that another program may only ask questions in. The model names the resource, a variable and how it is sent
(bearer, basic, header, query); the server puts the value in.

- Only to the scheme, host and port of the location. Redirects are reported, not followed. No cookies, no proxy, certificates are always checked.
- Never a piece from the middle: `Range` and `If-Range` are refused, and the body of an answer 206 or with `Content-Range` is not shown, because
  a secret that begins or ends outside of the piece could not be recognised.
- The firewall of the program does not see this request, so the server checks the same: no public address with internet access off, a local
  address only when `local_network` has it, never this machine. Each address of the name is checked, and the checked ones are used.
- Access is looked up for every call, and again after an approval.
- In "ask" mode every call is asked about. ALWAYS ALLOW is stored as `secret_http_request@<resource id>-<mark>`; the mark covers the name, owner
  and address of the resource. It goes when one of them changes.
- The answer comes back without the value, also when that is short (from 3 characters). A variable that is sent as the user name is taken out too,
  unless it is called like one (`*_USER`, `*_LOGIN`). `Set-Cookie` is left out. A service that repeats what it was sent
  can therefore be used to test guesses for a short secret, so these secrets should be long and random. Only UTF-8, Latin-1 and Windows-1252 are decoded as declared.

MCP servers over HTTP and model providers are contacted by the server as before. A command MCP server gets its `env` and can read it.

**In texts** (`common/cybertron_common/redact.py`, `secret_guard.py`). The values of stored secrets are replaced by `[secret NAME hidden]` in the chat, the Code tab, the
history, events, approvals, the audit log, the log of the server, answers with errors, results of tools and `terminal.log`. Also found: base64 at any offset, hex,
URL, JSON and HTML escapes, a token behind `Bearer`, lines of a PEM key, and in a URL the password, a user name that looks like a token (long and mixed,
not words and numbers) and the values of parameters that are called like a secret (`api_key`, `token`, `sig`; for weaker names such as `key` only what looks like a
token). Such parts are called after what they are: `NAME_password`, `NAME_user`, `NAME_parameter_api_key`. The log and the audit log do not say the name:
`[secret hidden]`. Left alone, because replacing them would damage other text: values of fewer than 8 characters; everyday words such as `production`;
paths; addresses, except for the secrets in them or when the name of the variable says that it is a secret; variables that are called like a user, host,
region or id (`*_USER`, `*_HOST`, `*_ID`); and a single word under a name that does not sound like a secret (`NAS=correcthorse` is not replaced,
`NAS_PASSWORD=correcthorse` is). Secrets that the program does not have, or may use but not see, are replaced in its texts from 16 characters on, those of others
without the name: otherwise it could print a list of guesses and see which one disappears. What was stored earlier is gone through once,
and again after a new secret. When the model writes the marker in `file_write`, `file_edit`, `browser_type` or `desktop_type`, the program's own value, or that part of it, is put
in. What cannot be put back is refused, before anybody is asked: `[secret NAME hidden, encoded]`, `[secret hidden]`, a name that stands for more than one value,
and a secret that the server keeps from the program. Writing it would destroy what stands there. In a shell command every marker is refused, because there the variable does it,
and in `secret_http_request`, `browser_eval`, `machine_job` and the tools of MCP servers, because those would pass it on. In a path it is refused
too: the rules (13.4) and the user would have judged another path.

A message to another program and a dataset for the GPU (section 14) are refused when they contain a secret that the program can use.
Values that only the server uses for it count from 16 characters on, because a refusal would confirm a guess. While such a secret is
locked, both are refused, because nobody could tell.

**Together with the admin features (section 13).** Rules about web addresses are held against the address of the resource when a program uses
`secret_http_request`. The background check also goes over the flight recorder, jobs, trigger runs, reviews and scores. A phone cannot approve a
call in which a value was taken out. A program's job for another computer is refused when its text contains a secret that the program can use, or
while one of those is locked; files that go along are not looked at. What a job says stays as it is until
the job ends, and is cleaned then. What was stored while secrets were locked is gone through once they can be read. While the key of a provider is locked, triggers, jobs for this computer, reviews and tests that need it wait.
**Not encrypted** are the secrets that the admin features keep themselves: the password or key of a trigger, the private key for the log
collector, the token of this computer as a worker (all in the database), and the key of the encrypted listener (a file with mode 0600).

This is a net, not a wall: a program that has a value can change it into something that is not recognised. Not covered are files that the program writes,
brain files, pictures, and values that were replaced or removed before the text was written.

**What still exposes a value:** a variable with delivery `program`; the `env` of a command MCP server; a program with sudo, which is root and can read the memory of the
server; whoever is root in the VM; any process of the user on the Mac or PC, which can ask the keystore as the launcher does.

## Deviations

(add notes here)
- **No login by default (owner decision; rewrites §4.1, supersedes "Session key is the default" below for the default mode).** `CYBERTRON_AUTH=none` is the default: no password, no setup token, no login screen, no cookie, no session key. The former behaviour is `CYBERTRON_AUTH=password`, unchanged and opt-in; everything the notes below say about sessions, session keys, tickets, rate limits and the setup token applies to that mode only. `provision.sh` no longer writes `CYBERTRON_SESSION_KEY=required` unless the mode is `password`, and removes the line from an existing env file when the mode is `none`. Access is restricted by network instead (bind address + `CYBERTRON_ALLOW_FROM`, nft chain `input` + the server's own peer check, new module `server/cybertron/access.py`, new `gridctl access` / `allow-from-check`). New in both modes: the Origin check covers every `/api` request (not just mutating ones) and `Sec-Fetch-Site: cross-site|same-site` is refused on `/api`. `create_app()` gained `auth_mode=`, `bind=`, `allow_from=`; `Ctx.access` is the `AccessPolicy`. `/api/auth` gained `"auth"`, `/api/state` gained `"auth"`, `"bind"`, `"allow_from"`. `scripts/e2e_smoke.py`: `--password` is optional (mode detected from `/api/auth`); `make run-fake|smoke-fake` take `AUTH=password`. Windows: `-ShowToken` is a no-op that explains this unless the server is in password mode; the installer never reads the setup token; new `-AllowFrom`. Security review additions: programs are also rejected from the server port number on non-local addresses (nft rule `comment "ui-port any"`, required by `firewall-check`; closes the way back in through a host-side port forward on the same port); a `127.0.0.1` bind also holds `[::1]` (`__main__.listen_hosts`); more than one `Origin` header is refused.
- Foundation (server): additions, nothing removed. `POST /api/password {"current","password"}` changes the admin password (for the "change password" setting in §5). `/api/login` and `/api/setup` do not require the `X-Cybertron` header (Origin check still applies); every other mutating route does. `BrainStore.list(program_id)` returns only the program's own files (`list_shared()` for shared, `list_all(program_id)` = shared then program); `program_id` 0/None means shared everywhere. Default brain mode: `IDENTITY.md`/`MEMORY.md` = always, other files = reference. `ctx.programs.get()`/`publish()` are synchronous (their results may also be awaited). In `CYBERTRON_FAKE=1` the screenshot endpoint returns a PNG (Content-Type says so).
- Foundation (server) response envelopes where §4.3 is silent: lists are `{"programs":[..]}`, `{"providers":[..]}`, `{"routines":[..]}`, `{"resources":[..]}`; single objects from GET/POST/PUT are returned both wrapped and flat (`{"program":Program, ...Program fields}`, same for `provider`, `routine`); brain PUT returns the same shape as brain GET (plus BrainFile fields); program actions (desktop/control/stop/pause/resume/reset) return `{"ok":true,"program":Program}`; deletes and other actions return `{"ok":true}`. Provider `api_key`: omitted or "" keeps the stored key, `null` clears it. Deleting a provider that programs use resets those programs to the default provider (`provider_id: null`).
- VM/gridctl: additions, nothing removed. `gridctl` is Python; extra internal command `session-prep <slug>` (ExecStartPre=+ of the desktop unit: creates `/run/cybertron/<slug>`, fixes WSLg's read-only `/tmp/.X11-unix`, clears stale X locks). `program-status` also returns `"internet"` and `"sudo"`; `program-create` returns `{"ok","slug","user","uid","display","cdp_port","created","firewall"[,"warning"]}`. `display_num` must be 10-255. `program-env` additionally rejects reserved names (same list as the server plus `CYBERTRON_*`) and duplicates. The desktop session also writes `/run/cybertron/<slug>/session.env` (DISPLAY, XAUTHORITY, DBUS_SESSION_BUS_ADDRESS, XDG_RUNTIME_DIR) which `programd-run.sh` loads, uses an X authority cookie (`~/.Xauthority`), and exports `CYBERTRON_SLUG` to programd. programd unit uses `KillMode=process` (browser survives a programd restart); the desktop unit `Wants=` the programd unit. Firewall: cross-program loopback is blocked for CDP ports, the server port and the VNC/X11 TCP range only (nft cannot match the owner of a destination socket). `vm/session/browser.sh [url]` opens the program's browser with the §3 flags (used by the desktop launcher). Optional `/etc/cybertron/xvnc-tcp-flags` overrides the Xtigervnc TCP-disabling flags.

- **Runtime / reasoning_content (4.7)** — DeepSeek's current thinking-mode docs require *all* earlier
  `reasoning_content` to be sent back once tools are in play (omitting it is a 400), including
  turns from earlier runs. The runtime therefore starts in mode "all" (echo every stored
  `reasoning_content`); if a provider answers HTTP 400/422 mentioning "reasoning" it falls back to
  the rule written in 4.7 ("run": only this run's assistant messages that carry `tool_calls`),
  then to "none". The choice sticks per provider for the life of the process. Reasoning that came
  from inline `<think>` tags is shown in the UI but never echoed.
- **Runtime extras (4.6)** — `submit` raises `runtime.KillSwitchError` (a `RuntimeError` → 409).
  `Runtime.scheduler` is the `Scheduler`; `scheduler.validate_schedule(text)`,
  `scheduler.next_run_iso(text)` and `Scheduler.poke()` are available to API code. User actions
  (stop/pause/control/reset/kill) are audited by the API layer; the runtime audits tool calls
  (`tool.<name>`, actor `program:<slug>`), approval decisions and scheduler-fired routines.
  `request_human` can also be answered with a chat message (the program is told the user declined).
- **Web UI (§5, §4.4)** — the client understands two optional additions and works without them: `message.delta` may carry `"offset"` (length of that field on the server *before* this chunk; Python `len()` code points or UTF-16 units are both accepted), which lets the UI detect a gap, refetch and join the text instead of appending past a hole; and `GET /api/programs/{id}/messages` may return the live text with `"streaming": true` for a message that is still streaming. Deltas without `offset` are appended blindly as before. "Send clipboard text" requires TAKE CONTROL first (noVNC drops clipboard text while view-only). The pane's minimum width is 380 px. The UI hands control back on pane close, program switch, the 1100 px auto-close, logout and page unload; nothing in the browser can cover a crash or an expired session, so a server-side release is still needed for those.
- **Runtime review fixes (4.6/4.7)** — behaviour others must know. (1) New SSE event `message.deleted {program_id, message_id}`: a streamed assistant message that ended with no content and no reasoning is removed (row deleted); whitespace-only output before tool calls no longer creates a message at all. (2) New table `pending_inputs(message_id PK, program_id, source, routine_id, text, llm_text)`, created by the runtime itself (`CREATE TABLE IF NOT EXISTS`): messages accepted by `submit` but not yet given to the model. On start they go back into a paused program's queue, otherwise into `history` (no run is started at boot; routine firings are dropped). (3) `ask_user` always waits for a user message sent *after* the question; queued messages are never used as the answer. (4) Routines: a routine prompt is never injected into a run in progress — it starts its own run (source `routine`) afterwards, and its message row has `run_id` null until then; a routine that is still queued/running is not fired again (`Runtime.routine_busy(program_id, routine_id)`; scheduler writes `last_status = "skipped: busy"`, RUN NOW → 409). `last_status` may also be `"skipped: stopped"` / `"skipped: server restarted"`. (5) Context: the compaction budget is `min(75 % of context_tokens, context_tokens − max_output_tokens − 2 %)`, scaled by a per-model ratio learnt from `usage.prompt_tokens`; a provider error saying the prompt exceeds the context triggers one forced compaction (summary, then cutting oversized message bodies in `history` only — the UI timeline keeps the original, unless the user has removed old tool details or switched their limit on, §4.6 Storage) and one retry. (6) A tool call cut off by the output limit (`finish_reason` `length`) gets a specific tool result; three such steps in a row end the run with an error. (7) Reasoning-echo mode (supersedes the note above): keyed per provider row + base URL + model + extra_body, changed only by a 400/422 that names `reasoning_content` (moves toward "all" when the provider says it is missing), remembered only after a request succeeded; `Runtime.forget_provider(provider_id)` clears it. (8) Cron on the night clocks go back: the repeated hour counts twice (a fixed time inside it fires in both passes); `next_run()` is always strictly after `after`.
- **Windows host (§6)** — WSL mode installs into a DEDICATED distribution: `-Distro` now defaults to `Cybertron` (created with `wsl --install -d Ubuntu-24.04 --name Cybertron`, or export/import on WSL < 2.4.4; a pre-existing distribution is never touched and is only provisioned with `-Distro <name> -Force`). The repository is streamed into the distribution over stdin (tar via `cmd.exe` redirection, unpacked in root-only `/opt/cybertron-src`); nothing depends on `/mnt/c`, `wslpath` or Windows interop, which `provision.sh` switches off unless `-KeepWindowsDrives` (→ `--wsl-keep-windows-drives`) is given; the installer verifies the lock-down and restarts the distribution to apply it. All options are persisted in `%LOCALAPPDATA%\Cybertron\config.json` (extra keys `sshPort`, `withNode`, `keepWindowsDrives`, `createdDistro`) and reused by a plain re-run; `--port` is only passed to `provision.sh` when `-Port` is typed. New switches: `-Force`, `-KeepWindowsDrives`, `-NoAutostart`, `-Uninstall [-RemoveDistro]` (runs `provision.sh --uninstall`). A distribution created by the installer carries the marker file `/etc/.cybertron-dedicated`. `keepalive.pid` has the distribution name on a second line.
- **programd (review fixes)** — additions and behaviour changes other components rely on:
  `GET /v1/health` also returns `"browser_sandbox": "on"|"off"|"unknown"` and, only when something is wrong, `"browser_error": str` (sandbox cannot start / CDP port held by another account). Browser tool results carry `meta.browser_sandbox`. programd never falls back to `--no-sandbox` by itself: it launches sandboxed, and only if that fails AND the root-owned opt-in file `/etc/cybertron/allow-no-sandbox` exists does it retry without (reported in health, the journal and the next browser tool result); otherwise the browser tool fails with an operator-facing message. Sandbox-disabling flags in `CYBERTRON_BROWSER_ARGS` are dropped without the opt-in file.
  programd attaches to the CDP port only when the listening socket is owned by its own uid (`/proc/net/tcp{,6}`) and connects to `ws://127.0.0.1:<CDP_PORT>/devtools/browser/<id>` rebuilt from the path alone; a foreign listener is a clear tool error (`browser` = `down`, `browser_error` set), never an attach or a launch.
  `POST /v1/cancel` also stops a running `browser_*`/`desktop_*` call (`cancelled:true`; the tool call answers `ok:false`, `meta.cancelled:true`); file tools and `shell_background`/`shell_job` are not cancellable (`cancelled:false`).
  Background jobs survive a programd restart (matching `KillMode=process`): each has `~/.cybertron/jobs/<id>.json` (pid/pgid/start time) next to `<id>.log`, and `shell_job read|kill` works on jobs started by an earlier programd. On shutdown programd kills only foreground `shell_exec` calls (TERM, then KILL) and in-flight screen tools.
  `shell_exec`: when processes it started in the background still hold its output, the result says so (`meta.background_output:true`) and their later output goes to `terminal.log` only.
  `<slug>.env` values are taken verbatim after the first `=` (no trimming, unquoting or comment handling; `cybertron_common.paths.parse_env_file_raw`); programd reads the file itself for every child process and never passes on copies inherited from its own environment, so the unit does not need (and should not have) `EnvironmentFile=<slug>.env`. Browser and xdotool/wmctrl helpers get no resource variables.
  `browser_click`/`browser_press` intercept file choosers (no native dialog): the snapshot notes it and `browser_type` on the clicked element with a file path answers it. `file_read`/`file_edit` refuse non-regular files (FIFOs, devices); `file_edit` refuses files over 20 MB; `file_write`/`file_edit` never fall back to an in-place rewrite on ENOSPC/EIO (only when the directory is not writable).
- **Foundation security fixes (§3 client, §4.1–4.3)** — behaviour others must know. (1) **Host allow-list**: every request (pages, static, `/api`, VNC WebSocket) whose `Host` is not an IP literal, `localhost`/`*.localhost`, the machine's own host name (`gethostname()`, also `<name>.local`) or a name in env `CYBERTRON_ALLOWED_HOSTS` (comma separated in `/etc/cybertron/cybertron.env`; `.example.com` = any sub-domain) gets `421` plain text. Health checks/launchers must use an IP or `localhost`. (2) **Session key** (cookie alone is sent to every port of the host): `POST /api/login|setup|password` accept `"session_key": true` and then return `{"ok":true,"session_key":"…"}`; such a session only authenticates with cookie **and** header `X-Cybertron-Key: <key>` on every `/api` request (GETs too). Header-less GETs (VNC WebSocket, `<img>`, downloads) use a one-time ticket: `POST /api/ticket {"path":"/api/programs/3/vnc"}` → `{"ticket","expires_in":30,"param":"ticket"}`, appended as `?ticket=…` to exactly that path (single use, GET only, same session). `GET /api/auth` reports `authenticated:false` for a bound session without its key; `/` still serves `index.html` on the cookie alone. Clients that do not ask keep cookie-only sessions unless env `CYBERTRON_SESSION_KEY=required` (then every session is bound and old ones need a new login). (3) **Rate limits** reserve their slot before reading the body: login 5 attempts/min/IP, then one attempt per 5 s (429 + `Retry-After` otherwise; success clears); setup 5/min/IP; password change 5/min per session (own bucket). Password hashing runs on one dedicated worker; a full queue answers 503 + `Retry-After`. (4) **Provider `headers` values are write-only** like `api_key`: returned as `{"name": ""}` plus `header_keys`; on PUT `""` keeps the stored value (names case-insensitive), an omitted name is removed, `""` for a new name is a 400. (5) **VNC WebSocket requires an `Origin` header** (browsers always send it). (6) **programd/VNC sockets are authenticated by peer uid** (`SO_PEERCRED` must equal the uid of `program-<slug>`; mismatch → 503 and audit `security.socket_peer_mismatch`), `/v1/health` must report the program's own slug, and the server sends `X-Cybertron-Slug: <slug>` on every programd request. Everything read from programd is size-capped (health/cancel/errors 64 KiB, listing 8 MiB and 5000 entries (`"truncated":true` beyond), screenshot 8 MiB, tool result 16 MiB) and re-validated: tool `text` is clipped to 20 000 chars, `images` to ≤ 2 real PNG/JPEG/WebP/GIF (mime taken from the bytes), `meta` dropped above 16 KiB, listings/health rebuilt from the documented fields only. (7) CSP is `connect-src 'self'` (no `ws:`/`wss:` scheme sources).
- **VM/gridctl hardening (review fixes)** — behaviour others must know. (1) **Fail closed**: `gridctl program-create` now fails (exit 1, `{"error"}`) when the isolation rules cannot be loaded and does not start the units (callers roll back with `program-delete`, which still succeeds while nft is broken); `desktop-start|desktop-restart` and every unit start (`session-prep`) refuse to start a desktop whose rules are not in the live nft table. `program-create` no longer reports `"firewall":"error…"`/a firewall `warning` (only `warning` = "desktop defaults not applied" remains). `program-status` additionally returns `"firewall":"ok"|"missing"`. New commands: `firewall-check` (timer `cybertron-firewall-check.timer`, repairs a flushed table) and internal `resolver-sync`. `firewall-sync` now applies *all* per-program isolation: nft table, D-Bus policy `/etc/dbus-1/system.d/cybertron-offline.conf` + deny ACL on the systemd-resolved/snapd sockets for `INTERNET=off` programs, `/etc/cron.deny`, masks of `user@<uid>.service`, the per-program `/tmp` directories. (2) **Program units**: no `PAMName=` (no logind session, no `systemd --user`); `XDG_RUNTIME_DIR=/run/cybertron/<slug>/xdg` (0700 program); both units have `BindPaths=/var/lib/cybertron-tmp/<slug>:/tmp` (**each program has a private `/tmp`**; the X socket is `/tmp/.X11-unix/X<N>` only *inside* the units, nothing outside them can rely on it) and hide `/mnt/wslg` and `/run/WSL`. `programd-run.sh` waits for `/run/cybertron/<slug>/session.env` only. `desktop-stop`/`desktop-restart`/`program-delete` kill **every** process of the program's uid, not just the units' cgroups. `session-prep` no longer touches the shared `/tmp/.X11-unix` (no WSLg umount, no `X0` symlink) and kills all processes of a *program* account that holds another program's abstract X socket name. (3) **provision.sh**: restarts running `cybertron-programd@*` on every run (before the server; desktops only with `--restart-programs`); new options `--allow-no-sandbox` (creates `/etc/cybertron/allow-no-sandbox`, sticky), `--wsl-keep-windows-drives`, `--uninstall`; under WSL writes `[interop] enabled=false`, `appendWindowsPath=false`, `[automount] enabled=false` to `/etc/wsl.conf` and still exits 0 — the lock-down needs a distribution restart, and until then desktops refuse to start (override marker `/etc/cybertron/allow-wsl-host-access`, written by `--wsl-keep-windows-drives`). Exit code 3 keeps its meaning (systemd not running). Installs `/etc/apparmor.d/cybertron-chromium` (userns for `/usr/lib/chromium/chromium`), `/etc/polkit-1/rules.d/49-cybertron.rules` (polkit denies everything to group `cybertron-programs`), a `systemd-resolved` drop-in, and a commented `#CYBERTRON_ALLOWED_HOSTS=` line in `cybertron.env`.
- **Closing integration (cross-component contracts after the review fixes)** — what each side may rely on now.
  (1) **Session key is the default in password mode** (see "No login by default" above). The web UI always sends `"session_key": true` on `/api/login`, `/api/setup` and `/api/password`, keeps the returned key in origin-scoped storage (`localStorage` key `cybertron.session-key`) and sends `X-Cybertron-Key` on every request (fetch wrapper, upload XHR, SSE). The VNC WebSocket and file downloads use `POST /api/ticket`; screenshots and chat images are fetched with the header and shown as `blob:` URLs. `provision.sh` writes `CYBERTRON_SESSION_KEY=required` to `cybertron.env` (new installs and upgrades without that line), so cookie-only sessions are refused on a provisioned machine; `make run-fake` leaves it unset. `scripts/e2e_smoke.py` uses the key as well.
  (2) **`message.delta` carries `"offset"`** (code points of that field before the chunk), and `GET /api/programs/{id}/messages` returns, for a message that is streaming right now, the text published as deltas so far with `"streaming": true` (`Runtime.live_messages(program_id)`). The web client handles `message.deleted`.
  (3) **Program gains `"alerts": [str]`** (operator warnings, empty when all is well): the browser runs without its sandbox (`browser_sandbox == "off"` in programd health), programd reports a `browser_error`, or `gridctl program-status` says `"firewall": "missing"` (checked whenever the desktop is down and at most once a minute while it is up). A new alert is audited once as `security.program_alert`; the UI shows a warning badge in the program header. The reply to `POST /api/programs` may carry `"warning"` (gridctl's non-fatal program-create warning; also audited as `program.create_warning`).
  (4) **Taking control cancels the program's hands.** `Runtime.set_control(program, "user")` sends `/v1/cancel` for a `browser_*`/`desktop_*` call in flight; the model is told the call was interrupted because a human has control. `ProgramdClient.cancel_detail()` returns `{"told","cancelled"}`; a timed-out tool is only described as "cancelled" when programd confirmed it stopped something.
  (5) **Control comes back by itself.** When the last VNC viewer of a desktop is gone and none returns within 45 s (`vnc.CONTROL_GRACE`) while control is `user`, the server sets control to `program`, audits `desktop.control_released` and publishes the program. Same countdown when control is taken with no viewer connected. Not in fake mode (no live view there).
  (6) **programd refuses requests for another program**: a request whose `X-Cybertron-Slug` header (sent by the control server on every request) differs from its own slug gets `421 {"error"}` before any handler runs.
  (7) **`cybertron-programd@.service` no longer loads `<slug>.env`** (programd reads it itself, verbatim, per shell command), and `gridctl program-env` no longer restarts programd. `cybertron.service` has `MemoryHigh=1536M` / `MemoryMax=2G`.
  (8) Provider update/delete call `Runtime.forget_provider(id)`; `POST /api/kill` is audited before the runtime is awaited; `pending_inputs` is part of the schema in `db.py`. §6 above describes the installer before the dedicated distribution: the default `-Distro` is `Cybertron` (see the Windows host note).
- **Zip brain import and first-start review** — additions, nothing removed.
  (1) **Import** (`brain_import.py`, routes in `api_brain.py`): `POST /api/programs/{id}/brain/import` and `POST /api/brain/shared/import` take the raw archive as the body (streamed like the Files upload, so the 4 MB JSON limit does not apply; Host/Origin/`X-Cybertron`/session checks as for every mutating route) and the original name in `?filename=`. Hard limits, enforced while reading and never from the zip headers alone: archive ≤ 50 MB (413), ≤ 2000 entries, any entry ≤ 20 MB, ≤ 200 MB unpacked, no encryption, no zip64/multi-part; breaking one is a 400 and whatever that request had imported is removed again. Every entry is streamed through a byte counter in an executor thread. Nothing is written under a path from the archive: `.md/.markdown/.mdown/.txt` entries that are UTF-8 (BOM allowed), non-empty and ≤ `MAX_FILE_CHARS` become brain files via `BrainStore.write` (mode `reference`, enabled) named from their path — one common top-level folder dropped, folders and stem joined with `" - "`, sanitised to `NAME_RE`, 80 characters including `.md`. Existing files are never overwritten: a clash gets `" 2"`, `" 3"`, … before `.md` (not `" (2)"`: parentheses are not in `NAME_RE`); `IDENTITY.md`/`MEMORY.md` arrive as `Imported IDENTITY.md`/`Imported MEMORY.md`. A backslash in an entry name is read as a folder separator (Windows tools such as PowerShell's `Compress-Archive` write it), and all checks run on the result. Directories and macOS/Windows clutter (`__MACOSX/`, `.DS_Store`, `._*`, `Thumbs.db`) are dropped silently; symlinks, absolute paths, `..`, hidden files, other file types, non-text and whatever no longer fits (`MAX_FILES`) are listed in `skipped` with a reason. A Zip64 locator in front of the end record is refused before the zip parser runs (the parser would take the entry count from the Zip64 record), and the central directory must lie before the end record. Imports into one scope run one at a time (`ctx.review.import_lock`), and files are created with `BrainStore.write(..., create_only=True)` (hard link, never a replace; `BrainExists` when the name appeared meanwhile, then the next free name is used), so a roll-back only removes files that request created. Audit `brain.import` carries counts only. `BrainStore.touch(program_id)` publishes `brain.updated` without a write; `BrainStore.changed_at` holds the time of the last change per scope.
  (2) **Archive for the program**: a program-scoped import keeps the original under `<data>/programs/<slug>/imports/<sanitised>.zip` (never overwritten: `-2`, `-3`; newest 10 kept) and copies it to `~/brain-import/<name>.zip` through `ProgramdClient.write_file`, so it is owned by the program. A `<name>.zip.delivered` marker records success; `"delivered": false` when the desktop is not up yet, and delivery is retried right before every review run. The program unpacks it itself (`unzip`, already in `provision.sh`; `python3 -m zipfile -e` as fallback).
  (3) **Review** (`brain_review.py`, `ctx.review`): `programs.brain_review` is `off` (default, also for programs that existed before), `pending` (set by `POST /api/programs {"brain_review": true}`; the wizard's checkbox) or `done`. It is not part of the Program object. When `ProgramService` sees the desktop of a `pending` program answer (also after a server restart: such programs are watched from start-up), the server waits until the program's brain has been quiet for 5 s and no import is in flight (the wizard creates the program first and uploads afterwards) and the program is not busy, flips the state to `done` and enqueues ONE run via `Runtime.submit(program_id, text, source="system", llm_text=...)`: a visible message "Brain structure review" whose model-facing text is `brain_review.REVIEW_PROMPT` plus a table of the program's and the shared brain files (mode, characters) and the delivered archives. No own file besides `IDENTITY.md`/`MEMORY.md` and no archive → `done` without a run (audit `brain.review_skipped`). Kill switch on → stays `pending` and is tried again at the next desktop probe. The run only reads the brain and writes `~/brain-review/REPORT.md` and `~/brain-review/proposed/`. `POST /api/programs/{id}/brain/review` starts the same run on demand (409 while working, waiting or holding queued input) and also settles a `pending` state. `Runtime.submit` accepts the keyword `llm_text` (already used by routines).
  (4) **Web UI**: the wizard's brain step and the Brain tab accept `.zip` in pickers and drops (≤ 50 MB, checked client-side), upload it with `api.js upload(path, blob, {method: 'POST', contentType: 'application/zip'})` and toast "Imported N files from X.zip, skipped M" with the skipped list one click away; the Brain tab of a program has **Review structure**.
- **MCP servers and shared resources** — additions; existing resource kinds and routes behave as before (the program GET/PUT reply gained `"shared"`, every Resource gained `"scope"`).
  (1) **Protocol**: a hand-written client in `server/cybertron/mcp.py` (stdlib + aiohttp, no SDK) for Model Context Protocol revision **2025-11-25**; servers answering `initialize` with 2025-06-18, 2025-03-26 or 2024-11-05 are accepted, anything else is an error. Transports: **Streamable HTTP** (POST with `Accept: application/json, text/event-stream`; JSON or SSE replies; `Mcp-Session-Id` and `MCP-Protocol-Version` headers; 404 on a stale session ⇒ one re-initialise and repeat; SSE streams that close before the answer are resumed with GET + `Last-Event-ID`, honouring `retry`; DELETE on close) and **stdio** (through programd, §3). The legacy HTTP+SSE transport of 2024-11-05 (separate `/sse` endpoint) is **not** implemented. Client capabilities are empty: server→client `ping` is answered, every other server request (sampling, roots, elicitation) gets `-32601`; `notifications/tools/list_changed` marks the cached tool list stale; a timeout or cancellation sends `notifications/cancelled`. Only tools are used (no MCP resources/prompts). No OAuth: authentication is by configured headers.
  (2) **Where it runs**: HTTP servers are contacted by the control server, so secret headers never reach a program; one session per (program, resource), opened lazily, re-initialised after a failure. Redirects: only same-origin 307/308 are followed (a redirect to another origin or one that changes the method is an error, so headers never travel). Caps: 8 MiB per message, 32 MiB per SSE stream, per-request timeout `timeout_seconds` (default 60, 5..600), `verify_tls` default true. The URL is not restricted to public addresses (local MCP servers are a main use; the server is single-user and the URL is entered by its owner). stdio servers run as the program's Linux user under programd: at most 8 per program (own + shared enabled ones; enforced with a 400 at PUT and a 409 in programd), restarted on next use when dead, stopped on stop/pause/reset/delete/kill switch/desktop stop and with programd. A stdio server's `env` is given to that process only (it is not written to the program's env file); the program's resource secrets are not passed to MCP servers.
  (3) **Tools**: function name `mcp__<slug>__<tool>` (`^[a-zA-Z0-9_-]{1,64}$`): slug = resource name lower-cased, non-alphanumerics → `_`, ≤ 24 chars; two servers with the same slug: shared ones keep it, the other gets a 4-hex suffix derived from the resource id. Tool names are sanitised the same way; on overflow or collision the name ends in an 8-hex hash of the real name; the reverse map is kept per run. Description = `[MCP: <resource name>] ` + description, ≤ 1024 chars. `inputSchema` must be an object schema ≤ 16 KiB, otherwise `{"type":"object","additionalProperties":true}` is offered and the tool carries a `note`. Caps: 64 tools per server (`dropped_tools`), 128 MCP tools per program (own servers first; logged and reported in a notice). Discovery: at run start for enabled servers without a cache, with an error, marked stale, or with a cache older than 10 min, waiting at most 10 s per server (in parallel); a server that fails or is slow is left out of that run, its `last_error` stored, and the run gets **one** system notice naming all such servers (a slow connection attempt continues in the background). The tool list is fixed for the run. Results: text blocks joined with newlines; `structuredContent` as compact JSON when there is no text; `[image omitted]`, `[audio omitted]`, `[resource: <uri>]` (+ embedded text); `isError` ⇒ failed tool result; truncated like every tool result (20 000 chars); configured header values that appear in a result or error are replaced by `***`.
  (4) **Rules**: the system prompt lists each enabled MCP server under Resources (name, "MCP server", "shared with every program", notes, function-name prefix; never URL, command or headers) and its untrusted-content rule names MCP descriptions and results. `approval_mode == "ask"`: **every** `mcp__` call needs approval unless that exact function name is in `allowed_tools` (note: `allowed_tools` is this codebase's "always allow" list, not a filter — hiding a tool is `disabled_tools`). Audit: `tool.mcp` `{"server","tool","name","arg_keys","run_id"}` (argument values are not logged); `resources.update` / `resources.shared_update` log header and env names, the URL origin and the command (not args); `mcp.test`. **Pause also cancels an in-flight MCP call** (the tool result says so); other tools keep their existing pause behaviour.
  (5) **Secrets**: header and env values are write-only (`""` keeps the stored value, matched case-insensitively for headers; `""` for a new header is a 400). Stored header values are only reused while the URL keeps its origin (scheme, host, port): after a change to another origin each header value must be entered again (400 otherwise). The cached tool list is kept across edits that do not change how the server is reached (name, notes, `enabled`, `disabled_tools`, `timeout_seconds`) and cleared otherwise.
  (6) **Shared resources**: `program_id = 0`. All kinds apply to every program of the resource's audience (every program unless restricted; see "Audience of shared items"): listed in each program's prompt (after its own, marked shared), env variables written to every program's env file (shared first, then the program's own, so the program's value wins on a name clash) — on every shared PUT, on a program's own PUT and when a program is created. The shared PUT saves first and then writes the env files; a program whose file could not be written is reported in `warnings` (and audit `resources.env_failed`) and retried with the next resource change. Test routes: 200 with `ok:false` + `error` when the server cannot be reached; 400 not an MCP resource / stdio without `?program`; 404 unknown resource or program; 409 while the kill switch is on. The UI flow is save, then test.
  (8) **Per-program state of command servers**: a stdio server runs one instance per program as that program's user, so its connection state (tools, server, last_error, fetched_at, stale) is stored per program: `mcp_state = {"programs": {"<program id>": state}}`; HTTP resources keep one flat state. A program's toolset, prompt and `GET /api/programs/{id}/resources` (own and `shared`) use that program's instance only; `GET /api/resources/shared` shows the most recently updated instance and names it in `state_program_id`; the shared test route with `?program=` returns that program's. Deleting a program drops its entries.
  (9) **Hardening after review**: (a) `call()` masks header **and** stdio env values in results and stored errors. (b) Kill switch: `stop_all()` takes the programs from the database (every program with a stdio resource, own or shared), so servers left under programd by an unclean control-server exit are stopped too; `Runtime.stop()` stops a program's servers even when it has had no run in this process. (c) Schemas: besides the size and root-type checks, a root-level `anyOf/oneOf/allOf/not/enum/$ref` or a `properties` that is not an object of objects gives the permissive schema plus `note`; `required` is kept only as a list of names present in `properties`; root `$schema`/`$id` are dropped. (d) Discovery back-off: a failed discovery stores `retry_ts` (60 s, doubling to 300 s) and is not repeated before then (the run gets the stored error as notice, without waiting); a run does not wait a second time for a discovery an earlier run already timed out on; the test routes and a connection change always try at once. Errors from a call do not start a pause. (e) A stdio server that is initialised and then times out is stopped and replaced at the next use; the test route always starts a fresh process. (f) A JSON reply cut off mid-body is a transport error ("closed the connection before the reply was complete") and the connection is dropped. (g) **Grants**: after every resource save (program or shared) each affected program's `allowed_tools` loses every `mcp__<slug>__…` entry whose slug no longer stands for the same resource id as before the save (rename, delete, another server taking the name); audit `approval.grants_removed`, `program.updated` is published. (h) `_store` re-reads `mcp_state` inside the transaction, so state written while the env file was being updated is kept. (i) **Not restricted, by design, and documented in README**: HTTP MCP servers are contacted by the control server, so they are available to programs with Internet off; and a loopback URL with a port ≥ 1024 can be taken over by a program while the real server is down (it would receive the headers) — the editor warns, the owner must keep such a server running or use a port below 1024. (j) UI: in Settings > Shared resources the "Test as program" choice belongs to each card (default: the program in `state_program_id`, else the first); it is never sent in the PUT body.
  (7) **Simulation**: with `CYBERTRON_FAKE=1` stdio servers are refused unless `CYBERTRON_FAKE_MCP=1` (then they run as the current user in a temporary home).
- **Provider protocols (`protocol`; native Anthropic Messages API; newer OpenAI models)** — additions to §4.2/§4.3/§4.5/§4.7, nothing removed.
  (1) **Field**: Provider gains `"protocol": "openai" | "anthropic"` (column `providers.protocol TEXT DEFAULT 'openai'`; `db.py` adds it to an existing database and sets empty values to `openai` on every start). Returned by every provider read (`GET /api/providers`, `/api/state`, POST/PUT replies); accepted on POST (default `openai`) and PUT (left alone when absent); any other value, including `null`, is a 400. With `protocol: "anthropic"` on POST, `base_url` may be omitted or `""` and becomes `https://api.anthropic.com`. No other response field is new. `ProviderConfig.protocol` carries it inside the server.
  (2) **Anthropic protocol** (`server/cybertron/llm_anthropic.py`, raw HTTP through aiohttp, no SDK): `POST {root}/v1/messages` and `GET {root}/v1/models?limit=1000` (pagination via `has_more`/`last_id` → `after_id`), where `root` is `base_url` without a trailing `/` or `/v1` (both spellings work). Headers: `x-api-key: <key>` (not sent when the key is empty or the provider's custom headers contain `x-api-key` or `Authorization`), `anthropic-version: 2026-10-21` (a custom `anthropic-version` header replaces it), then the custom headers. The runtime, compaction, brain review, TEST and LIST MODELS still build OpenAI-shaped messages/tools and get an `LLMResult`; the client translates. *Request*: leading `system` messages → top-level `system` (one text block); a `system` message later in the conversation → a user text block wrapped in `<system-reminder>`; user text / `image_url` parts → `text` / `image` blocks (data URL → `base64` source for jpeg/png/gif/webp, http(s) URL → `url` source, anything else → a text note); assistant `content` + `tool_calls` → `text` + `tool_use` blocks (`arguments` parsed to an object, `{}` when unusable; ids reduced to `[A-Za-z0-9_-]`); `tool` messages → `tool_result` blocks; consecutive messages of one role are merged, so all results of one assistant turn and the screenshot message that follows them form ONE user message with the results first; a call without a result gets an `is_error` result, a result without its call directly before it becomes plain text; empty and whitespace-only text is dropped; the list always starts and ends with a user message (a trailing assistant turn would be a prefill, so `Continue.` is appended). Tools → `{name, description, input_schema}`. `max_tokens` is always sent: the caller's limit, else the provider's `max_output_tokens`, else 64000 (streaming) / 16000. `extra_body` is merged last (`messages`, `tools`, `stream`, `system` cannot be overridden). *Response* (SSE events or one JSON message): `text_delta` → content, `thinking_delta` → the reasoning channel (`Message.reasoning`; several thinking blocks are joined with a blank line), `tool_use` + `input_json_delta` → tool calls (argument text kept verbatim, so a call cut off by the output limit reaches the existing truncated-call handling), `stop_reason` → `finish_reason`: `end_turn`/`stop_sequence`/`pause_turn` → `stop`, `tool_use` → `tool_calls`, `max_tokens` → `length`, `model_context_window_exceeded` → `context_window` (see (7)); `refusal` raises an error that ends the run with the refusal category. `usage`: `prompt_tokens = input_tokens + cache_creation_input_tokens + cache_read_input_tokens`, `completion_tokens = output_tokens`, and the two cache counters under their own names when the API reports them. *Errors*: `{"type":"error","error":{type,message}}` is shown as the endpoint's message; 429, 5xx and 529 are retried like before (`Retry-After` honoured), and so is an `overloaded_error`/`api_error`/`rate_limit_error`/`timeout_error` event inside a stream as long as nothing was streamed. "prompt is too long" (400) and 413 are recognised by the existing overflow detection and trigger the forced compaction.
  (3) **Temperature**: API version 2026-10-21 refuses `temperature`/`top_p`/`top_k` on every model, so the provider's temperature is NOT sent on the anthropic protocol, and these three keys are also removed when they come from `extra_body`, unless the custom headers select an older version (e.g. `anthropic-version: 2023-06-01`); then it is sent, limited to 0–1, and dropped for good when the model answers 400 that it does not support it (most current Claude models).
  (4) **Thinking**: no `thinking` parameter is sent by default. Models that think on their own still do; summaries only arrive when `extra_body` asks for them (`{"thinking": {"type": "adaptive", "display": "summarized"}}`; depth via `{"output_config": {"effort": "low|medium|high|xhigh|max"}}`), otherwise thinking blocks are empty and the UI shows no reasoning. Thinking blocks are never sent back and their signatures are not stored: a signature is only valid for the exact system prompt, tool list and message prefix that produced it, Cybertron edits history (compaction, clipping, steering merges, a system prompt rebuilt each run), and a replayed block would then be refused with a 400. Leaving out all thinking blocks is always accepted. Consequences: the model does not see its earlier reasoning between tool calls, and an older model for which `extra_body` turns on `{"type":"enabled","budget_tokens":N}` thinking may refuse tool-result turns — use adaptive thinking or none. Reasoning is not stored in `history` on this protocol (`reasoning_content` is an OpenAI-protocol mechanism). The compaction summary request is capped at 8000 output tokens instead of 2000 and the provider TEST at 2048, because thinking counts against `max_tokens`.
  (5) **Prompt caching**: the system block carries `cache_control: {"type":"ephemeral"}` (one breakpoint; covers tools + system prompt, which do not change during a run). `extra_body: {"cache_control": false}` removes it; `extra_body: {"cache_control": {"type":"ephemeral"}}` additionally turns on the API's automatic caching of the conversation. Not sent: `eager_input_streaming` on tools, `tool_choice`, beta headers, server-side fallbacks.
  (6) **OpenAI protocol, newer OpenAI models**: the client still sends `max_tokens` and `temperature` (DeepSeek, vLLM, LiteLLM, Ollama need them). A 400 that names `max_tokens` as unsupported makes it repeat the request at once with `max_completion_tokens`; a 400 that names `temperature` as unsupported repeats it without temperature; a server that later refuses `max_completion_tokens` gets `max_tokens` back. Errors that merely mention the fields (a limit that is too large, a context overflow, a temperature out of range) change nothing: only the server's own words are read (`llm.server_said`: message, code and location of each error of a JSON body, never the request content some servers echo back, e.g. pydantic's `input`), the field and the complaint must stand in one sentence, and when the error names a `param` it must be that field. These repeats do not count against the 3 tries, each happens at most once per request, and the result is remembered per provider row + base URL + model + extra_body for the life of the process (`LLMClient(quirks=...)`, `Runtime._quirks`), together with the existing `stream_options` memory; `Runtime.forget_provider` clears it.
  (7) **Incomplete and context-full replies** (anthropic protocol): a stream that ends without `stop_reason` and without `message_stop` (a body closed cleanly half-way) is an `LLMError` "The model stream ended before the reply was complete", retried like a dropped connection while nothing has been shown yet; it is never returned as a finished reply or a runnable tool call. `finish_reason == "context_window"` (`llm.FINISH_CONTEXT`) means prompt + output filled the model's window: the runtime corrects its token estimate (`_note_overflow`), forces a compaction before that program's next model call, records a cut-off tool call with `CONTEXT_CALL` instead of the output-limit text, shows a notice that names the context window (not max output tokens), and after 3 such steps in a row stops the run pointing at the provider's context tokens.
  (8) **tool_use ids** are made unique across the whole converted conversation (history written by an OpenAI-compatible server may reuse an id in every turn): a repeated id gets `_2`, `_3`… and its `tool_result` follows it.
- **Pictures (chat attachments, `image_view`)** — additions to §3, §4.2, §4.3, §4.5, §4.7, §5, §7; nothing removed. Code: `common/cybertron_common/images.py` (type by magic bytes, pixel size from the header; no imaging library anywhere), `server/cybertron/attachments.py`, `web/js/attachments.js`.
  (1) **Upload**: `POST /api/programs/{id}/messages` also takes `multipart/form-data`: field `text` (may be empty when there are pictures) and up to 8 parts named `image`. Multipart, not base64 in JSON: each part is read in chunks under its own cap, so `client_max_size` (4 MB, all JSON routes) stays as it is; the Origin / `Sec-Fetch-Site` checks and the `X-Cybertron` header apply as to every POST (a cross-site form cannot set the header). Each picture: ≤ 10 MB (10·2²⁰ bytes) as uploaded → 413; PNG, JPEG, GIF or WebP **judged by its first bytes**, with a header its pixel size can be read from → otherwise 400 (the part's `Content-Type` and file name are never believed; SVG and everything else is refused); a 9th picture → 400; a second `text` or any other field → 400. The JSON form is unchanged (`text` required). `request.multipart()` is not bounded by `client_max_size`, and a chunked body declares no length, so the body is read through a counting wrapper (`attachments._CappedStream`): at most `MAX_BODY_BYTES` (the parts at their caps + 256 KiB) in all → 413, and at most 16 KiB between two parts (a boundary and one part's headers) → 400. A request therefore ends after one `text` and 8 `image` parts however it is framed. **Whole files only**: besides the header, the container is checked without decoding (`images.damage`): PNG chunk lengths, the CRC of critical chunks, a zlib header in the first IDAT, IEND; JPEG a frame header, a scan and an end marker after it; GIF its trailer; WebP the RIFF and first-chunk sizes against the file → otherwise 400 "damaged or incomplete". These checks and the size parsers are bounded (JPEG: 2048 markers before the picture data; PNG: 65536 chunks), so a crafted 10 MB file costs no more than a real one on the event loop. `image_view` in programd applies the same `inspect`.
  (2) **Provider caps**: nothing can be resized, so a picture the model's API would reject is refused at upload with the reason (413) when the program's provider has Vision on. Anthropic protocol (docs "Vision → Request limits"): 10 MB per image *base64-encoded* = 7,500,000 bytes of file, which the UI and the refusal show as 7.2 MB (sizes are shown in units of 2²⁰ bytes everywhere), and 8000×8000 px. A request never carries more than 11 images (below), so the stricter pixel limit for requests with more than 20 images and the 100/600 image count never apply. OpenAI protocol: compatible servers publish no common limit; only the 10 MB upload cap applies. The same check runs again when a request is built (the provider may have changed): a picture over the cap is left out with a note to the model, never sent.
  (3) **Storage**: table `message_images` (§4.5; created by `CREATE TABLE IF NOT EXISTS` on start, so existing databases gain it empty). `messages.image` remains the one picture of a tool call and its route is unchanged. Rows are deleted with their message, on RESET CONVERSATION and with the program. `Message.images` lists them without bytes; `GET /api/programs/{id}/messages/{mid}/images/{iid}` serves one with the content type of its bytes, `X-Content-Type-Options: nosniff`, `Content-Disposition: inline` and `Content-Security-Policy: default-src 'none'; sandbox` (the screenshot route sends the same headers now). Both routes send `Cache-Control: private, no-cache` and an `ETag` made from the bytes, and answer `If-None-Match` with 304: a row id is not an identity (SQLite hands the id of a deleted row out again after RESET CONVERSATION), so a cached copy is only used after asking. `message_images.id` is `AUTOINCREMENT` (never reused); `messages.id` is not. The UI fetches both with the session header and shows blob: URLs, cached under program id + message id + `created_at` (+ picture id) and dropped for a program on reset. **Stored tool pictures** are capped per program (`runtime.TOOL_IMAGE_BUDGET_BYTES`, 256 MiB): beyond it the oldest `messages.image` blobs are set to NULL (never the newest 3; `message.updated` with `has_image: false`), so `image_view` in a loop cannot grow the database without end. User attachments have no such cap; the user can remove old ones in Settings > Storage.
  (4) **Inbox**: before the message is queued each picture is written to the program's inbox through programd (`PUT /v1/file` with a bare generated name `chat-<UTC yyyymmdd-hhmmss>-<6 hex>-<n>.<png|jpg|gif|webp>`; nothing of the user's file name reaches a path). If that fails (desktop not running, timeout 30 s; after the first failure the rest are not tried) the message is still sent: `attachments.note` in the reply (the UI toasts it), a `notice` message in the timeline, `saved_path: null`. Audit `message.images {slug,count,bytes,saved}`.
  (5) **What the model gets**: the user message text is the user's words plus a note: how many images were attached and the saved paths (or that they could not be saved). With Vision on the pictures follow as `image_url` data-URL parts of that same user message (openai) / `image` base64 blocks (anthropic, through the existing translation). With Vision off no image bytes are sent and the text ends with a note that this model cannot see them. Pictures attached to an answer to `ask_user` / `request_human` belong to that tool result and are sent in the `user` message that follows the tool results, like screenshots. A user message is never empty: pictures without text still carry the note.
  (6) **History policy** (one rule for tool pictures and user pictures: only the newest are sent, older ones are replaced by a note): tool pictures (screenshots, `image_view`) the newest 3, as before; user pictures whole messages, newest first, while they total ≤ 8 pictures and ≤ 25 % of `context_tokens` (estimate per picture: `ceil(w/28)·ceil(h/28)` capped at 4784, the Anthropic formula; 1500 when unknown). Everything older gets "not included any more… use image_view on a saved path". The newest message with pictures is never dropped whole for being too much: when it exceeds the 25 % share (four 4784-token photos on a 64 000-token model), its first pictures that fit are sent and the text says "Only the first N of the M attached images are included…" (or that none fits); the upload reply carries `attachments.seen` and says the same in `attachments.note`. All pictures of one request together stay within `runtime.REQUEST_IMAGE_BYTES` (20 MiB raw, 26.7 MB of base64), newest first; older ones get a note for that request. Adjacent `user` messages are always sent as one (text joined, or the parts of both in order), with or without pictures. **A picture the provider refuses**: nothing here can decode a picture, so when a request is refused outright (HTTP 400/413/415/422, not a context overflow) and it carried pictures that no earlier request succeeded with, it is retried once without them; if that works they are marked in the transcript (`_image_bad` / `"bad"` on the ref), never sent again, the model reads "could not be given to you…", the user gets a notice, and the run continues. If the retry fails too, the first error stands and nothing is marked. **Estimates**: a user picture costs its own estimate both in the compaction overhead and in the request estimate that the provider's `prompt_tokens` is compared with (`_calibrate`), so pictures are not mistaken for dense text. Compaction counts the pictures that would be attached as fixed overhead of the request (like screenshots), not as message text, so `hard_clip` never cuts text to make room for pictures; a message that is summarised away takes its pictures out of the transcript (the summary keeps the paths, the UI keeps the pictures until the user removes old ones).
  (7) **`image_view`** (§3): programd returns the file as an image plus the facts; the runtime shows it on the tool card and, with Vision on, sends it like a screenshot; with Vision off the model gets the facts and a note that it cannot look. programd_client accepts tool images up to 14 MiB of base64 (a 10 MiB file). The fake backend implements it.
  (8) **mock_llm** (§7): every recorded request has `images` (`{message, role, media_type, bytes, sha256, source, tool_result}` per image part, both protocols). A user message with pictures and the user's own text is a script; only tool picture feedback (text starting `Screenshot` / `Image(s) from the tool call`) is skipped when looking for the script.
- **Program picture** — additions to §4.2, §4.3, §4.5, §5; nothing removed. The model and programd know nothing of it.
  (1) **Storage**: table `program_avatars` (one row per program: `mime`, `data` BLOB, `version`, `updated_at`; created by `CREATE TABLE IF NOT EXISTS`) and column `programs.avatar_version TEXT` (added to an existing database; NULL for every existing program, so nothing changes after an upgrade). The bytes live in their own table so the many `SELECT * FROM programs` never carry them. `version` = the first 32 hex digits of the SHA-256 of the bytes (also the route's ETag). Both are written in one transaction (`ProgramService.set_avatar/remove_avatar`); on every start `db.py` drops pictures of programs that are gone and sets `avatar_version` from `program_avatars`, so the two cannot drift apart. Deleting a program deletes its row with the rest of its data.
  (2) **Program JSON**: `"avatar_version"` (string or null), never the bytes. A change is published as `program.updated` and audited as `program.avatar {"slug","mime","size","width","height"}` / `program.avatar_remove {"slug"}` (removing when there is none changes, audits and publishes nothing).
  (3) **`PUT /api/programs/{id}/avatar`**: raw body, read in chunks and refused beyond 200 KB (413, also when Content-Length says so); judged by content with `cybertron_common/images.py` (`sniff` + `inspect`: header size and container damage checks), PNG/JPEG/WebP only (GIF, SVG and everything else 400), at most 512×512 px (400). The Content-Type of the request is ignored. Mutating route: Origin and `X-Cybertron` checks as everywhere. **`GET`**: the stored bytes with the content type of their bytes and the headers of the chat picture routes (`X-Content-Type-Options: nosniff`, `Content-Disposition: inline`, `Content-Security-Policy: default-src 'none'; sandbox`, `Cache-Control: private, no-cache`, `ETag`), 304 for a matching `If-None-Match`. Same authentication as every `/api` route.
  (4) **UI** (`web/js/avatars.js`; `avatar()` moved there from `dom.js`): with an `avatar_version` the badge holds an `<img>` (blob: URL, fetched with the session header from `/api/programs/{id}/avatar?v=<version>`; the query only makes the URL differ per version) and the class `has-img`; until it has loaded, or if it fails, the initials show. One blob URL per program for the version it was made from, shared by every badge: re-renders and polls fetch nothing; a new version fetches once and revokes the old URL; a removed picture or a deleted program revokes it. A failed load is retried after a minute at the earliest; a badge still on the page asks again by itself (`avatarTiming`), so a sidebar row, which keeps its badge until the name, colour or picture changes, recovers without a reload; a badge that left the page or shows an older version stops asking. The browser makes the upload: `createImageBitmap` (or an `<img>` on a temporary object URL, revoked at once), centre square, a 128×128 canvas, PNG (JPEG if a PNG were over 200 KB); files over 50 MB are not opened. Chat messages already on screen swap their badges when the picture, name or colour changes, and the empty-conversation card is redrawn.
- **Program order** — additions to §4.2, §4.3, §4.4, §4.5, §5; nothing removed.
  (1) **Storage**: column `programs.position INTEGER`. `db.py` adds it to an existing database and, on every start, numbers each program without a position after all placed ones in id order, so after the upgrade the list keeps its creation order. A new program gets `MAX(position) + 1` in its INSERT; a delete leaves a gap (harmless; the next save renumbers 1..n). Program gains `"position"`.
  (2) **Order everywhere**: `ProgramService.list()/list_fresh()` (`GET /api/programs`, `/api/state`) and the program loops of the shared-resource routes use `ORDER BY position, id` (`programs.ORDER_BY`).
  (3) **`PUT /api/programs/order {"order":[ids]}`** (`ProgramService.reorder`): ids must be JSON integers (not booleans), no duplicates, at most 256 → otherwise 400; the set must equal the programs in the database, checked inside the same transaction that writes → otherwise 409 and nothing changes. Mutating route: Origin and `X-Cybertron` checks as everywhere. A changed order is audited as `program.reorder {"order":[slugs]}` and published as `programs.reordered {"order":[ids]}`; resending the current order changes, audits and publishes nothing. Reply `{"programs":[Program]}` in the new order (cached desktop state, no probe).
  (4) **UI** (`web/js/reorder.js`, `views/sidebar.js`, `store.js`): `programList()` sorts by position, then id (a server without positions gives creation order, as before). A move is shown at once through an order override in the store that program.updated events and resyncs cannot undo while the save runs; saves go one at a time and moves made meanwhile are coalesced into the latest order. When the last save is confirmed the positions are stored and the override dropped; a failed save drops it (back to the last confirmed order), shows an error toast and is announced. Rows are not re-rendered during a drag; the focused row keeps the focus when it moves. The drop position comes from the pointer's height against the rows' boxes (`reorder.dropTarget`): before the first row whose middle is below the pointer, else after the last, so the gaps between rows and the padding above the first row drop between the right rows, not at the end. Only drags that started on a row of the list are accepted (files or text dropped on it are ignored). Grid View tiles follow `programList()`; dragging there is not offered.
- **Audience of shared items ("Shared with")** — additions to §4.2, §4.3, §4.5, §4.7, §5; nothing removed. Code: `server/cybertron/audience.py` (the access rule), `web/js/audience.js` (the editor).
  (1) **Model**: every shared brain file and every shared resource (`program_id = 0`, all kinds incl. MCP servers) has an audience: *every program* (the default) or a list of program ids (`[]` = no program). Stored in table `shared_audience(kind, ref, program_ids)` (§4.5): `kind` `brain` (ref = file name) or `resource` (ref = resource id); **no row = every program**. The table is created by `CREATE TABLE IF NOT EXISTS` on start, so after an upgrade it is empty and every existing item still applies to every program. A program created later gets only every-program items. JSON: `"audience": null | [ids]` on shared BrainFiles and shared Resources (not on a program's own items). An unreadable row means nobody (fail closed).
  (2) **Routes**: `PUT /api/brain/shared/{name}/audience` and `PUT /api/resources/shared/{rid}/audience`, body `{"audience": null | [program id]}` (the key is required; the resource is looked up after the body is read and nothing awaits until the rule is stored, so a shared PUT running meanwhile cannot leave the rule on a deleted id or on a new resource that took its id). Ids must be JSON integers > 0 (not booleans), at most 1000, and existing programs (400 otherwise); unknown file / shared resource 404. `PUT /api/brain/shared/{name}` also accepts `"audience"` (a new file is restricted before its text is written); `PUT /api/resources/shared` items also accept `"audience"` (a new resource is restricted in the same save); an item without the key keeps its stored audience. Audit: `brain.audience {"name","from","to"}`, `resources.shared_audience {"id","name","from","to"}`; `brain.write`/`resources.shared_update` entries carry `audience` when one was given. Events: `brain.updated` / `resources.updated` with `program_id: null` (every open view reloads).
  (3) **Enforcement** (server side, at every place a shared item reaches a program): `BrainStore.list_shared_for(program_id)` / `read_shared_for` / `list_all` / `always_chars` (prompt ALWAYS files and REFERENCE listing, `brain_read`, `brain_search`, `GET /api/programs/{id}/brain` and its budget, the brain review prompt); `audience.filter_resources` in `prompt.load_resources`, `McpManager.rows_for_program` (tool list, `describe`, slugs and ALWAYS ALLOW pruning), `api_resources.shared_rows_for` (a program's env file, the `shared` list of `GET /api/programs/{id}/resources`, the stdio limit). `McpManager.call` checks the audience on **every call**, so a program removed mid-run loses the server with its next call ("no longer configured for this program"); `brain_read`/`brain_search` re-list on every call. Test routes: `POST /api/programs/{id}/resources/{rid}/mcp/test` 404 and `POST /api/resources/shared/{rid}/mcp/test?program=` 403 for a program outside the audience. Routines and the brain review are ordinary runs and go through the same code.
  (4) **On a change**: env files of every program whose text changed are rewritten at once (secrets leave the shell of a program that lost the resource; failures → `warnings` + `resources.env_failed`, retried with the next change; the programs still to be written are kept in `settings.env_dirty` (JSON list of program ids, `db.PersistedIdSet`), so the mark survives a restart, and on start the server rewrites their env files once (`api_resources.retry_dirty_env`)); MCP sessions and command-server processes a program holds for a server no longer shared with it end (`McpManager.revoke_unshared`); for `PUT …/audience` on a command server, programd is also told directly to stop `r<rid>` under every program that lost it, whether or not this process holds a session (a server started before an unclean restart of the control server), retried after 5 s, 30 s and 120 s, audit `mcp.revoke_failed` when it never succeeds; ALWAYS ALLOW grants whose slug no longer stands for the same resource are dropped (`approval.grants_removed`). The stdio limit (8 per program) counts only shared command servers shared with that program; an audience change that would break it is a 400. Deleting a program removes its id from every audience in the delete transaction (ids can be reused); a deleted shared file or resource forgets its audience (a new file of that name is for every program again). On start `db.py` drops ids of programs that no longer exist and rows of shared resources that are gone.
  (5) **Not revocable**: what a program already received in a run (prompt text, tool results) stays in that conversation's history and may be summarised by compaction; a removal applies to the next prompt and the next tool call. Commands already running in a program's shell keep the environment they started with; programd restarts with the new env file (as for every resource change). The prompt calls a restricted item "shared with selected programs" instead of "shared with every program".
  (6) **UI**: Settings › Shared brain shows a chip per file (`All programs` / `N programs` / `No programs`; colour per case); Settings › Shared resources shows a "Shared with" row on each card. Both open the same dialog: an "All programs" checkbox, below it the programs (badge + name) as checkboxes (unticking "All programs" starts with every current program ticked; ids of programs deleted since the view loaded are dropped and the dialog says so, and a new shared resource's list save drops them too, since the server refuses unknown ids), a summary line, the hint *Programs created later receive "All programs" items only.*, Cancel / Save (Save only when something changed). A stored item is saved by the dialog's own request; a new shared resource keeps the choice until the list is saved and sends it in that PUT. "Test as program" offers only programs the server is shared with. A program's Brain and Resources tabs list only the shared items shared with it.
- **Local network (security review).** Programs may not reach the home or office network the VM sits in. Chain `program_lan` of table `inet cybertron`, reached by `meta skuid { every program } jump program_lan` as the last rule of `output` (after the UI port, 11434, VNC/X11, CDP and `INTERNET=off` rules, which keep their order): `fib daddr type local return` (loopback and the VM's own addresses), the nameservers of `/etc/resolv.conf` and `/run/systemd/resolve/resolv.conf` that lie in a blocked range on port 53 TCP/UDP, the per-program allow rules (`comment "lan <slug>"`), then reject (TCP reset, otherwise ICMP port-unreachable) for `0.0.0.0/8 10/8 100.64/10 169.254/16 172.16/12 192.168/16 224/4 240/4 fc00::/7 fe80::/10 ff00::/8`, the NAT64 forms of the blocked IPv4 ranges and of `127/8` inside `64:ff9b::/96`, `64:ff9b:1::/48`, and every directly attached network (`onlink_networks`: a route in the main table without a gateway, not on `lo`, unicast, at least /16 or /48, not already covered; this is how a home network's global IPv6 prefix is blocked under WSL mirrored networking or a bridged VM; Lima's guest has no global IPv6). The last rule carries `comment "lan <12 hex>"`, a digest of the nameservers, the attached networks, the fixed ranges and the programs' allow-lists (the per-minute `firewall-check` thus reloads the table when the network changes); `firewall-check` and `program-status` treat a table without it (or without a program's jump) as missing and reload it, so an existing install gains the block at its next provision, `firewall-sync` or the next timer run. Kernel traffic (IPv6 neighbour discovery, DHCP, systemd-resolved's upstream queries) has no program uid and is not matched; the control server (user `cybertron`) is not matched either, so HTTP MCP servers and model servers on the LAN still work. **Allow-list**: Program `local_network` (column `programs.local_network`, JSON list or NULL; conf `LOCALNET=`; `gridctl program-localnet`): up to 16 entries `IP`, `CIDR`, `IP:port`, `CIDR:port` (IPv6 with a port in brackets: `[fd00::5]:8080`); a port allows TCP and UDP to it. Refused: entries outside the blocked ranges, `0.0.0.0/8`, networks wider than /8 (IPv4) or /32 (IPv6), loopback, the UI port and 11434. Checked by `cybertron_common/localnet.py` (server, 400 "Local network access: …") and by `gridctl` (exit 2); an invalid entry found in a conf is logged and ignored. A change is audited as `program.local_network {slug, from, to}`. With `INTERNET=off` the list has no effect. The VM's own NAT gateway (`192.168.5.2` under Lima) is blocked like any other private address apart from DNS.
- **Programs may not hold the local model port (security review).** The program units do not carry `SocketBindDeny=`: Ubuntu 24.04's systemd is built without `BPF_FRAMEWORK`, so the lines are accepted and do nothing (checked on a live VM: a program can bind 127.0.0.1:11434), and changing the unit files would make every upgrade ask for a desktop restart for nothing. The defence is in the server: `portguard.squatter_error(url)` looks up the owner of the listening socket of a model URL on this machine (any port; loopback, `0.0.0.0`, `::`, IPv4-mapped and short IPv4 forms such as `127.1`, a trailing dot, any address of the VM itself, its host name and names `/etc/hosts` maps to those) in `/proc/net/tcp{,6}` before every model request and model listing; a listener owned by a member of `cybertron-programs` is refused with a plain error (`LLMError`; model listing returns `[]`). Not covered: a program binding the port between the check and the connection, and programs with sudo. `provision.sh` also writes `/etc/ssh/sshd_config.d/50-cybertron.conf` (`DenyGroups cybertron-programs`), so a program cannot get a login session outside its units over ssh to loopback.
- **MCP tool pins (security review).** The first listing of an MCP server records a sha256 per tool over the canonical JSON of `{name, title, description, inputSchema}` in `mcp_state.pins` (at most 256; `title` counts because it is what the model is told when `description` is empty). A later listing in which a tool's digest differs from its pin, or a tool name has no pin yet (a tool the server did not list before: otherwise renaming a tool would get around the check), puts the tool in `mcp_state.changed`: it is left out of every run's tool list (a notice tells the program), a call to it returns a tool error ("…has changed since it was accepted…"), its ALWAYS ALLOW grants are removed from every program (`approval.grants_removed`, reason "MCP tool definition changed") and `mcp.tool_changed {resource, tools, new, grants_removed}` is audited once per new definition. Pins survive a change to the connection settings (URL, headers, command, env…): the cached tools are dropped, the pins are kept (a command server: each program's instance keeps its own; when the transport changes, the pins all instances agree on are the seed every instance starts from). Program resources list it with `"changed": true`, `"new"` (no earlier definition), `"digest"` and `"input_schema"`, and `changed_tools`; the Resources view shows a "Definition changed" or "New tool" badge, the description and the input schema, and an "Accept" button: `POST …/mcp/accept {"digests": {tool: digest}}` with the digests shown (audited `mcp.tool_accepted`). A tool is accepted only where its pending definition still has that digest, so a definition that changed again after the page was loaded is refused with 409; from Settings > Shared resources a shared command server's instances are accepted only where their pending definition is the one shown. Accepting pins the new digest; grants are not given back. A tool that returns to its pinned definition is no longer changed. Only a server that was never listed (pins absent, also the first listing after the upgrade that introduced pins) is adopted silently.
- **New program wizard**: an "Internet access" switch (default on) sends `allow_internet` with `POST /api/programs`; the program is created with `gridctl program-create <slug> <display> off`, so its desktop never starts with internet access.
- **provision.sh, Chromium**: Chromium comes from the third-party `ppa:xtradeb/apps`, pinned so that only `chromium` is taken from it; `--browser none` skips it. On a re-provision where Chromium is already installed from it, `apt-get update` runs for that source only (120 s timeout) and then `apt-get install --only-upgrade chromium` (600 s); failures are warnings.
- **Model choice and local setup** — additions to §4.2, §4.6, §5, §6a; nothing removed.
  (1) **`POST /api/programs/{id}/model-test`** (`Runtime.test_program_model`): resolves provider and model with the helpers a run uses, then runs the provider test. Writes nothing to chat, history or runs; works while the program is paused or its desktop is stopped. No provider → 200 with `ok:false`, `provider_id:null` and a detail; unknown program → 404. Loading a local model can take minutes, so callers need a long timeout. Audit `program.model_test {"slug","ok"}`.
  (2) **Missing model** (`llm.is_model_missing`, `llm.explain_error`): a 400 or 404 whose own words (`llm.server_said`) say that the model does not exist is explained by the setting it came from, the program's Model override or the provider's model, followed by the endpoint's text (at most 240 characters). Applies to runs, condense calls and both tests. A condense call that fails this way ends the run and leaves the history untouched instead of falling back to the mechanical digest. Any other 404 keeps the base URL hint; a host name that does not resolve gets one too.
  (3) **UI** (`web/js/model-choice.js`, `forms.modelField`, `provider-presets.localGuide`): names are compared as Ollama does (`x` = `x:latest`). A name missing from a non-empty list is warned about and confirmed once, never refused; an empty list means unknown. Program settings sends provider and override only when they were edited there, so an open tab cannot undo a change made by the setup guide. The Local preset picks its text by `platform` of `GET /api/host` (`lima`, `wsl`, other); with the password login it says that the command prints the values for the form.
  (4) **`cybertron local-llm`**: a downloaded tag counts as table tag `T` when it is `T`, or `T-...` with a size within 15 % of the table's; the `cybertron-*` aliases never count. A build that Ollama says cannot call tools does not count either. The default choice is the model an earlier run set up (`MODEL` and `CONTEXT` in `$CYBERTRON_HOME/local-llm`) while Ollama still has it, listed after the tier's models when it is none of them; else the first downloaded model of the tier, else model 1. A provider is broken when its model list is empty and its test fails; it is tested only when the list is empty, because cloud tests cost money. A provider whose own model is missing from its non-empty list is named without a test; its programs are offered for the switch only when it uses the same Ollama, whose list is complete. A working default provider and all programs change only after a yes; `--yes` prints what to do instead. The steps are subcommands of `mac/register-provider.py`, which prints text from the grid on one line without control characters. A grid without the model-test route skips that step.
- **Desktop paste** — additions to §3, §4.3, §5; the UI no longer uses `rfb.clipboardPasteFrom`. Code: `common/cybertron_common/clipboard.py` (text rules), `programd/cybertron_programd/clipboard.py`, `web/js/desktop-paste.js`.
  (1) **`POST /api/programs/{id}/clipboard`**: text moved here from the VNC clipboard so that both kinds take one path, whose control check is the server's: `Runtime.status(id)["control"]` must be `"user"`, checked before the body is read and again before it is used. An image is read from the stream under its own 10 MiB cap (`client_max_size`, 4 MB, bounds `request.read()` only) and checked with `attachments.check_image`. Text is not trimmed. Audit `clipboard.paste {"slug","type","size"}`; the content is never logged or audited.
  (2) **Known gap, not changed here**: only this route checks control. The VNC proxy relays keyboard, mouse and `ClientCutText` from every connected viewer whoever has control; view-only is a setting of the browser. So the desktop as a whole is not protected by the control state against a client of its own making.
  (3) **xclip**: started without a shell, in its own session, with the program's `DISPLAY` and without resource secrets. It forks to serve the selection; only its parent is waited for (10 s), and stderr is a file because the forked process keeps it open. The process ends when another client takes the selection or the X server stops. It is in programd's cgroup, but that unit has `KillMode=process`, so it outlives a restart of programd; stopping the desktop ends it. After each new paste programd also ends what is left of the previous xclip: only processes it saw in that process group right after starting it, and only if `/proc` still shows the same pid, name, group and start time, so a reused pid is never hit. After a restart of programd nothing is known of an older xclip; it ends when the next paste takes the selection.
  (4) **Inbox**: each pasted image is also written to `~/.cybertron/inbox/paste-<UTC yyyymmdd-hhmmss>-<6 hex>.<ext>`, because many apps take only `image/png` from the clipboard, or no image. Nothing deletes these files. If saving fails the paste still counts: `saved_path: null`.
  (5) **Shortcut**: a capture-phase `keydown` listener around the canvas keeps the V from noVNC without `preventDefault`, so the browser fires its `paste` event (this also works on plain http, where `navigator.clipboard` does not exist). After the reply the UI presses Ctrl+V with `rfb.sendKey`, only if the same connection still has control and the desktop still has the focus. Without a paste event within 300 ms it does what the button does: `navigator.clipboard.read()`, else the dialog. Keys typed while an upload is under way reach the desktop before the paste.
  (6) **Latest copy wins**: after Ctrl+C / Ctrl+X in the desktop, or content placed with the button or dialog, the shortcut goes straight through and pastes the desktop's clipboard, until the browser window loses focus or something is copied elsewhere on the page. While this lasts the control bar shows "Ctrl+V: desktop's clipboard"; handing control back or stopping the desktop ends it too, and a send that finishes after the user left the window does not start it. A copy made from a menu inside the desktop is not noticed. On a Mac none of this applies: only Cmd+V is held back and Ctrl+V always reaches the desktop. Cmd+C there is not treated as a copy, because noVNC sends Cmd as Alt or Super and no copy happens.
- **Code tab** — additions to §3, §4.3, §4.4, §4.5, §4.6, §5; nothing removed. A coding agent in the style of OpenCode (https://opencode.ai), built
  into the control server. No code of OpenCode is used and nothing is installed. Code: `server/cybertron/code_agent.py` (sessions, runs, models,
  cards), `code_rules.py` (what needs a card, pure logic), `code_shell.py` (reads a command line), `code_tools.py` (tools and prompts), `code_store.py`, `api_code.py`, `code_fake.py`;
  `programd/cybertron_programd/code.py`, `offline.py`, `code_guard.py` (files that run later, git settings), `code_files.py` (opens files without following links); `common/cybertron_common/code_paths.py` (the
  lists of places); `web/js/views/code.js`, `code-*.js`, `web/css/code.css`.
  (1) **Models**: the agent is the server. Every call goes through `LLMClient` with a row of `providers`, as in the chat (same retries, errors,
  condensing). Nothing about a provider is sent to the program, and the agent has no tool to choose one.
  (2) **Context**: a model needs 64,000 tokens (`MIN_CONTEXT`). It is checked when a session is created, when its model changes, with every message
  and before every call. Below: refused, no way around it. Not known: only after `accept_unknown_context`. Not known is a model other than the one
  set for the provider, and the value 64,000 itself (`assumed`), because a provider gets it when nobody enters a number.
  (3) **Tools**: `read_file`, `list_files`, `find_files`, `search`, `edit_file`, `write_file`, `run_command`, `todo`, `explore` (a helper with its own
  conversation and the four reading tools only; what would need a card is refused to it). Plan mode offers no edit tools, and every command is a
  card. `AGENTS.md` is read from the project folder or the nearest folder above it, up to the home folder (32 KiB), unless a rule
  about reading covers the file it really is. Searches leave out files that a deny or ask rule covers, and say so.
  (4) **Cards**: order of the decision: a deny rule; leaves Cybertron → card, always; credentials (`code_paths.PRIVATE`), a file that something runs later
  (`.bashrc`, `.git/`, `bin/`, `.envrc`, ..), a command that writes outside the project folder, or any command while that is the home folder → card,
  always; plan mode; an ask or allow rule; the program's `approval_mode`. "Always allow" is offered for the last one only and adds a
  rule in front of the others, for exactly this command, or for editing. Deny and ask rules about commands look at every part of a command line, and
  also count for other ways to write it (`(rm x)`, `A=1 rm x`, `/bin/rm x`, `sh -c 'rm x'`, `xargs rm`, `find -exec rm`); redirections are taken out first and judged as changes to files, so an allow rule about a command does not cover them (`/dev/null` and
  `2>&1` do not count). While there is a deny or ask rule about commands, a line that cannot be read for certain is a card: `$'..'`, braces, a variable or a
  substitution as the command, a shell that reads its input or has another syntax (csh, fish), a line end that is taken out in the middle of something (backslash at the end of a line, also in a here-document), unknown wrappers, sums with names in them, text in quotes that holds `$(` or a backtick, deep nesting. A command that names a path with a deny or ask rule
  about reading or editing is a card. Allow rules mean just what they say. A card about a file that runs later has the whole text; more than 20,000
  characters are refused. Characters that are invisible or change the direction are written out as `⟨U+202E⟩`, in a path they make it a card, in a command it is refused. What was judged and shown is
  what is touched: a path that leads somewhere else by the time of the approval is refused. The approval's `tool` is `code_<tool>`, its `message_id` null,
  and it has `code: {"session_id","message_id","title","model","provider","reason","outside","always","resource","wide","private","unseen","later":[path],"addresses":[text],"cut","lost"}`. The chat's approvals have no `code`.
  (5) **Network**: a command without a card for the network runs behind a seccomp filter (`offline.py`) that every child inherits: no socket but netlink, so neither
  the internet nor loopback nor a unix socket; no datagram socketpair, io_uring, ptrace or pidfd_getfd; a Landlock domain (Linux 5.19 or later)
  that keeps it out of `/proc/<pid>/fd` and `/proc/<pid>/mem` of processes it has not started itself; `no_new_privs`, so sudo does nothing. The filter is checked before the
  command starts, and if it cannot be installed nothing runs (exit 125). Where the system cannot do it at all, every command is a card. Recognising commands
  such as `git push` by their text only serves to ask early: what it misses fails instead of getting out. An approved command runs once with the
  program's usual network, under the program's firewall rules. The same Landlock domain (ABI 3 or later) lets a command without network write only in the project
  folder, its own temporary folder, `~/.cache/cybertron-code` and a few devices (`/dev/null`, `/dev/tty`, ..; not `/dev/shm`), and keeps it from reading credentials and the resources' environment files (`/run/cybertron-env/<slug>.env`, and the older one in `/etc`), which no approval opens.
  A card that says so gives one command the whole home folder (`wide`) or the credentials (`private`). Writing anywhere else, such as `/tmp`, is refused with a hint.
  **Nothing of it outlives the command**: `offline.py` stays as its parent (child subreaper, outside the filter), ends everything that is left, and goes on until nothing is, also when programd
  has ended. The filter keeps signals, `prlimit` and signal owners (`F_SETOWN`) away from it and from every thread of programd (16 workers, all started before the first
  command, none later); with Landlock ABI 6 signals also cannot leave the domain. Each `offline.py` has a marker file, `/run/cybertron/<slug>/code-offline-<random>`: programd makes it before the
  start, and `offline.py` removes it as the last thing when nothing is left. While a marker is there, an `offline.py` has not been reaped, or one of the same user is found in `/proc` (by its option
  `--cybertron-offline=`, wherever it is installed, and the real UID in `status`), no command gets the network, also after a new start of programd. If it cannot do its work it ends itself with SIGKILL, the marker stays, and
  programd refuses every command with network until the program is stopped and started again (`gridctl` removes the markers once no process of the program is left). The folder is made by `gridctl`, not by a `RuntimeDirectory=`, so it outlives a restart of programd; a command that could write to it is refused. No cgroup per command: programd's unit has no delegated one.
  **With network** it is `bash --noprofile --norc` with the system's `PATH` and without the variables that make programs load something; git gets
  `core.hooksPath=/dev/null`, no fsmonitor, no `ext::`, and everything in a repository's own settings that starts a command (alias, filter, sshCommand,
  credential.helper, editor, pager, ..), also in included files, is taken back to the user's global value (`gpg.ssh.program` to `ssh-keygen`, `gpg.x509.program` to `gpgsm`; `lfs.extension.*`, `imap.tunnel` and `sendemail.headerCmd` to `false`). Settings that git cannot read, and `.git` or `commondir` files that are not clear or over 8 KB, mean no network. `gc.recentObjectsHook` cannot be taken back: with it nothing runs with network. **No shell of the Code tab has the secrets of resources** in its environment; where one turns up in
  a file, an output, a message, a command or an answer, the server takes it out before it is stored, shown or sent to a model, in the forms of section 15 ("In texts"); what was stored
  earlier is gone through as well. Ordinary values of a resource's variables of 8 characters or more become `***` in results. Unlike in the chat, the marker is never turned into the value
  again: a file or a command with it is refused, because the value would be in a file that a command can read. A call with a secret in it is carried out as the model wrote it, its card shows
  the marker, and a command with one has no "always allow". A rule that allows such a command is removed; one that asks or forbids stays as it is, with the value in it. Names of files stay
  as they are in the list of files that run later and in lists of changes from before the secret was stored. The user's own editor shows files as they are.
  **Files that run later** (`code_guard.Watch`): after every command the home folder is compared (names, sizes, times; at most 2,000,000 entries or 20 s. What could
  not be checked completely, for whatever reason but "not found", means that no command gets the network; `later_problem` names it). A watched folder that is a link is followed. Every file git takes settings from is among them, also included files, other working trees and folders a `.git` file leads to. The card lists the addresses in changed ones (`url.*`, `remote.*.url`, `http.*`; at most 20 and how many more), without passwords. A change counts as known after a card or the user's own save only.
  `code_settings.watch` has the start of programd the list is from, and whether an answer is missing. If programd started anew while a command was running, the next card says so (`lost`) and lists the addresses of all repositories. Changes are a notice at once and are listed on the next card for the network. Op `later` names them with `later_versions`, and the server sends back `known: [[path, version]]` after
  the approval: a file that has changed again since then is not known. Commands run one after the other under one lock in programd. For one with network it waits until nothing is left of those without, looks once more, and answers `changed: true`
  instead of running it when there is anything new, or when `watch` in the request is missing or another start of programd. The server sends the one that looked after the approval. After `changed` there is always a new card, in the same message, five at most.
  (6) **What this does not do**: a command with network is not in the sandbox, so it can open the resources' environment file like every other program of this user
  (a resource whose secrets only the server uses is not in it). An approved command with network runs what the project has (`package.json` scripts, a Makefile, a script file), and the agent may have
  written it. A program can open files without naming them, so a rule about files does not stop `make test`. Links are not followed when paths in a command are judged;
  the sandbox does follow them. Only well-known commands that read whole folders are recognised. Secrets shorter than 8 characters (16 when only the server uses them), or in a form that section 15 does not list, are not
  taken out. While the secrets are locked, nobody knows their values, and a file that has one is shown as it is, as in the chat. With the home folder as project every command is a card, and a command cannot read new files at the top of it that it has just made. A restart of
  programd forgets what the files that run later looked like; only one during a command is reported. A command without network can still crash programd or the desktop by a fault
  of theirs, or slow them down (priority, CPU affinity). What needs unix sockets or `/dev/shm` fails without network (Python's `multiprocessing` with locks, pools or a `Manager`, Gradle's daemon). One folder in the home folder that the program itself may not read keeps every command from the network until it is removed or can be read. `npm` and others write to their caches in the home folder only with a card. A repository's own
  sshCommand, aliases and helpers are never used with network; there is no card for them. Tests that open a port need a card. The chat's own `shell_exec` is as before.
  (7) **Runs**: one session of a program works at a time; the chat can work next to it. STOP, pausing, the kill switch, an upgrade that waits, and deleting the program
  count for it too, also for a command that is just about to start. A message sent while a run stops starts the next one. RESET leaves it alone. A restart ends a run with a notice and expires its card.
  (8) **Storage**: new tables only, without references to others. An older version ignores them; `code_store.reconcile` removes at start what belongs to a program
  that is gone. At most 500 changed files per session are kept, with their text up to a size limit; a file without text is listed without a diff.
  (9) **Audit**: `code.session`, `code.session_delete`, `code.stop`, `code.rules`, `code.edit_file`, `code.write_file`, `code.run_command {"session","what","network"}` (written when it has ended, was stopped, or gave no answer; at the next start, with `interrupted: true`, when the server was killed while it was at work), `code.run_command_not_run` (the same, when programd did not start it: `changed: true` or `ran: false`), `code.heavy {"on"}`, `code.save {"path"}`.
  (10) **Heavy coding**: the switch is per program, off at first, in `code_settings`. Off: 409 `heavy_off` for new sessions and messages, and what is at work stops.
  Files, editor and changes do not depend on it. An older version does not know the table, and after going back and forth the value is still there.
  (11) **Editor**: `web/js/code-editor.js`, a textarea with line numbers, colours and finds drawn behind it for the lines in view; no library. It saves through programd's
  op `save`, confined to the home folder like every other file operation, with the sha256 of the file that was opened. `\r\n` is kept; mixed line ends are read-only.
  (12) **Admin rules** (13.4, `code_admin.py`): every call of a tool goes through `Admin.before_tool` and every call of a model through `Admin.before_model`, for the agent and its helper. The call is put into the words
  of the chat: `run_command` is `shell_exec` in the project folder, `read_file` `file_read`, `list_files` `file_list`, `edit_file` `file_edit`, `write_file` `file_write`; `find_files` and `search` are `file_search`,
  which reads everything below a folder. A file counts by the name that was asked for and by where it really is. The result is only added to that of (4): a block refuses, a question is a card, and what the sandbox
  lets through (network, `wide`, `private`) still follows from (4) alone. The card has `rule: {"text"}` like one in the chat and `code.always` is false, so "always" is 403; an allow rule of the Code tab does not help either.
  After a yes it is checked again: a block that is new counts, and a rule that asks and was not on the card gets a card of its own. A rule about costs, tokens or hours can want a card of its own, `code_model_call` (`args: {"model"}`); "no" ends the run with a notice. Rules about everything also ask
  about `code_todo` and `code_explore`. Nobody is asked on behalf of a helper: it gets a refusal. `AGENTS.md` is not read when a rule covers it. Guidance is added to both prompts. What cannot be checked is refused.
  A run is known to the rules as `code-<session>-<random>`; its calls of models count for the day and for the run, as in the chat, with the same sums. The flight recorder (13.2) keeps what a rule has blocked, but no timeline of such
  a run, and the automatic snapshots before a risky step are not made for it. On a phone (13.9) a card of the Code tab can be denied, not approved, because its warnings only fit in the browser.
  (13) **Ready-made teams** (`code_teams.py`): in a team from the template `software-engineering` the roles `coder`, `qa-tester`, `code-reviewer`, `security-reviewer` and `release-engineer` get Heavy coding when the team is ready, and
  nothing else. Their instructions tell them to write, run, test or build code; those of the others do not. The list is in the code, because the index of the library is signed. A program that has a row in `code_settings` is
  left alone: the user, or an earlier start, has decided. At every start teams that are older get their turn, after an upgrade or maintenance has ended. Audit: `code.heavy` by `system`, with `team` and `role`.
- **Program teams** — additions to §4.3, §4.4, §4.5, §4.6; nothing removed. In §2 the sentence about ports on loopback is corrected: it promised more than nft can do, and `gridctl` is unchanged. Units with members and a manager, and rules about which program may send what to which other one. **Messages are off until the user switches them on (1): until then no program sees any of it or behaves differently because of it,** except that a paused unit pauses its programs. Code: `server/cybertron/team_policy.py` (the check, pure logic), `teams.py` (what is stored, `TeamService`), `api_teams.py`; the messages themselves: next entry. Only the user changes it, through the routes in §4.3, which have the same Host, Origin, session and `X-Cybertron` checks as every other one.
  (1) **The switch**: off until the user switches it on under Teams > Organisation. The dialog lists the links that will be active and the *open routes* (`teams.OPEN_ROUTES`: ports on the machine, shared temporary places, background jobs after Kill), which no rule for messages closes; the user has to tick that they know them, and `team.settings` in the audit log has `accepted_open_routes`. The list is empty once those routes are closed, and then nothing has to be ticked. `teams.UI_AVAILABLE` is a constant, `True` since there is a page to see and stop messages. Where it is `False`, `"enabled": true` is refused with `not_available` (also as a dry run), and a stored `team_enabled` has no effect. Switching off needs no revision and always works; a request that also has `limits` needs one. There is no setting and no environment variable for it on purpose.
  (2) **The check** (`Policy.decide(sender, receiver, kind, via)`), in this order: messages are off or something stored cannot be read → no; a deny rule covers the pair and the kind → no; no allow rule and no template covers it → no; the two differ in reach and the user has not confirmed it → no; the message may carry text of a third program (`via`) that may not reach the receiver → no; otherwise yes, with the rule or unit that allows it. A third program may not reach the receiver if a deny rule from it to the receiver lists any kind (unless what is sent is something it may send there itself; a reply counts as a note here), if the two differ in reach and the user has not confirmed it, or if it no longer exists. A deny rule in the other direction and a missing allow rule do not count here. Links, previews and "check a pair" use the same object and leave out the switch only.
  (3) **Kinds**: `note`, `question`, `task`, `reply`. An allow rule lists one or more of the first three. A reply needs no right of its own: it is allowed by whatever allows the question or task in the other direction. A deny rule may list `reply` too; without `kinds`, or with all four, it covers everything, also kinds a later version adds. Rules go in one direction, between programs or units; a unit means its manager and its direct members. A rule is never changed in place. A rule that exists already is not stored twice.
  (4) **Templates** of a unit, worked out each time and never copied into rules: `managers_peers` (default: manager to report note, question, task; report to manager and between members note, question), `managers` (the same without "between members"), `none`. Direct reports are the members of the unit and the managers of the units directly below; the people of a unit below without a manager are overseen by nobody.
  (5) **Reach**: internet, sudo, local network list, addresses of the enabled HTTP MCP servers that apply to the program (with the names of the tools that are switched off for it), its enabled command MCP servers (resource id and a digest of what is run and of the tools that are switched off), the secrets it gets (resource id and names of the variables, for every kind of resource, also an MCP server that is switched off), approval mode, and protocol and address of the provider it really uses (own, else default, else first). What is shared with both is the same for both; what belongs to one of them never is. `ask` counts as `auto` once a tool that would ask is on the always-allow list (`teams.acts` follows `runtime.needs_approval`). If two programs differ in any of it, their link waits for one confirmation by the user, for both directions. It is tied to a fingerprint over both programs (id, slug, creation time, reach) and counts exactly while that is the same: it stays stored when the reach changes, and counts again once both programs are back to what the user confirmed, unless a change of the organisation has made the pair wait anew in between. The model is not compared, only the address it is used through, so an address that passes some models on to somebody else (a gateway, a local server with cloud models) looks the same for all of them. It is shown with every link, confirmation and message. **Each link also has a note of both providers** (`team_links`), from the moment the user allowed or confirmed it. If one of them gets another protocol or address, the link waits again, also if both moved together and do not differ at all (from a local model to one in the cloud, for example). A link without a note, made by a version that had none, waits once. Revoking the confirmation also ends one that was only about the provider.
  (6) **Changes**: one route for all of them, because one step of the user often touches several rows. A preview does the same work in the same transaction and rolls it back. A request names the revision it is based on; only a request made of nothing but cuts works without a current one. Loops and levels are checked once all changes are made. Limits: 64 units, 5 levels, 500 rules (deny rules for everything do not count, so a cut is always possible), 200 changes per request. The revision also goes up when the switch or a limit changes, when a program is deleted or its creation fails, and when the start removes what belonged to a program that is gone; not when a pair is confirmed.
  (7) **`needs_you`**: pairs whose link closed because a setting changed, held programs, limits of the grid that are reached at the moment, programs with a link whose access is `unclear`, passes without which a message that was sent already is not delivered, plus one if something stored cannot be read or messages could not be put in order. A pair that waits because of a change the user has just made does not count, because the answer to that change listed it (`"lapsed": false`).
  (8) **Damaged or newer rows** are never guessed. One rule, unit, member or limit that this version cannot read stops everything, is named in `problem` (which has the first five), and can be deleted or changed through the same route (limits: by saving any limit through `/api/teams/settings`). A confirmation that cannot be read counts as none. Rows that mean nothing (members of a unit that does not exist, members and confirmations without an id) are removed at the next start. A rule or a manager whose id is not a number stays and stops everything like the others: if it went away by itself, a link that it forbids would open. `GET /api/state` always answers: if the teams cannot be worked out at all, it says `{"enabled":false,"needs_you":1}`. Bytes that are not UTF-8 in any text of the database are shown as U+FFFD and no longer stop the start or an answer (`db.py`).
  (9) **Programs that come and go**: creating and deleting a program updates `team_programs`, and a delete takes it out of units, rules and confirmations, in the same transaction as the row itself; a create that fails does the same. At start `teams.reconcile` compares id, slug and creation time, for programs that an older version created or deleted meanwhile. `tests/test_team_compat.py` runs the version before teams, and the one before messages, on a database with both. A rollback (§12) restores the teams of that moment with the rest of the database. When `PUT /api/programs/{id}` fails while it stores something, `program.updated` is now sent as well: a step before that one can have been stored (sudo changed, internet not), and links depend on it.
  (10) **Limits for messages** (`team_limits`, `teams.LIMITS`): each has a default, a minimum and a maximum; only the user changes them.
  (11) **Errors with a code**: `ApiError` and `error_response` take an optional `code`. An exception of the runtime that has an int `status` may also have a str `code`, which `runtime_call` passes on.
  (12) **Audit**: `team.change {"op",..}`, `team.cut`, `team.reach_confirmed {"program_ids","slugs","differs","provider_changed"?}`, `team.settings`, `team.pass`, `team.pause` and `team.resume` (units `{"unit_id","unit","slugs"}`; one program whose pause was set right at the start `{"slug","reason"}`). The purpose of a unit is free text and is never in it. A preview leaves no entry.
- **Messages between programs** — part of "Program teams"; additions only. `server/cybertron/team_messages.py` (the engine), `team_tools.py` (tools and texts). Text only, no files. A message is data from another program: it never carries authority, whatever it says.
  (1) **Sending** (`team_send`): notes and questions. A task has a tool of its own ("Managers: tasks and the user's list"). A program never waits for an answer. Subject and text are cleaned (characters nobody sees are left out, NUL and half surrogate pairs refused), size-capped, and refused if they contain a value of the sender's own secrets (environment and header values of its resources, from 8 characters on), or half of one in one piece if that is 32 characters or more; only the name of the variable is mentioned.
  (2) **Receiving**: a request, a reply and the outcome of a request start a *wake run* of the receiver as soon as it is free; a note never does and is read in a later run. A wake run begins with a notice of the server in the place of the user's message, `[Team inbox] … [End of notice]`, with names and numbers only. **The text of another program reaches a model only as the result of `team_inbox`**, one JSON object per line after a line that says where it is from. A text that is too long for one result comes in parts, always cut at the same places; `part` needs the `message_id`. A message that does not fit next to others stays for the next call. In the chat such a run begins with "Started by a question from Nova, not by you.", and its messages have `"source":"team"`.
  (3) **Chains and hops**: what one request sets off is one chain. A request from a wake run has one hop more than the highest it has read. One wake run is for one chain and one level. A reply belongs to the chain of its request and has the same hop.
  (4) **The check is asked three times**: when a message is sent, when a run starts for it, and when it is read; also for what the sender may pass on. Before a run starts, and again before a text is handed over, the VM has confirmed within the last minute what the reader, the sender and everybody whose text it may carry can get at; while a change of one of them is being made to its environment, or has an unknown outcome, the message waits. Changes of one program's environment are made one after the other. A change of rules, units, confirmations or reach is applied to everything that waits: what no confirmation could make possible again ends, the rest waits. A request that ends this way is called off like a task with `team_cancel` ("Managers: tasks and the user's list" (4)): the receiver's wake run stops unless it works on something else, the user has written in it or it has taken the user's answer to an item; what was passed on for the request ends; and its items close. Only its sender is told, by an outcome.
  (5) **Passed-on text**: what a program sends may carry text of every program whose messages it has ever read (`team_exposure`), also in other runs, after a RESET and a restart. It is refused where one of them may not send to the receiver (check, step "via"). A *pass* of the user lets one program do so for one pair; it ends when the access of one of the two or the rules between them change. The user is asked for each one that somebody needed, and a confirmation also lists those that its link will make necessary, for text of the two themselves and for what each of them has read from others.
  (6) **What a run may do**: a question starts a run at level `read`: only `file_read`, `file_list`, `image_view`, `brain_read`, `brain_search`, `ask_user` and the team tools without `team_task` and `team_cancel`, as a fixed list, no MCP server is contacted, and the program's own secrets file and values are masked, in files of the brain, in notes and in what is condensed before they are searched or cut. Where a result was cut, a piece of a value can be left. There everything goes that could be one, whatever it is: as many characters on both sides as the longest value has, rounded up to 64 (128 more where the words of one cut were cut by another). Hiding only what fits would tell letter by letter which guess is right. What the run itself writes is not masked. **Masking does tell whether a whole value is right**, to somebody who gets the program to read a list and to say what is hidden in it. So it protects long random values, not a password that can be guessed. A reply to a question that an own run has asked starts a run with all tools. In every run that has read a message, `memory_write` is refused, "always allow" is not offered and refused with `always_refused`, and approvals and questions to the user show whose messages were read (`origin`). In a run that the user's answer to an item has started, `origin` also has every message behind that item: what the run that wrote it, and the earlier runs of the program in the chain, had opened by then, notes and replies included. In ask mode every message needs an approval, which can be for always only for `team_send` and `team_reply`. It shows the text as it will be sent, nothing but the parameters of the tool, and who gets it (`to`), and is refused afterwards if the name has gone to another program meanwhile (`renamed`; compared are id and creation time). The audit entries of tools, approvals and questions name the messages, too (at most five). An approval is never given by a program.
  (7) **Afterwards** the results of `team_inbox` in the transcript are replaced by a reference, so later runs, condensing and older versions do not send the text to a model again. What the program itself wrote about it stays. If the program gets another provider while a run goes on, the text is replaced at once, and the new provider never sees it. A program can read a message again (`team_inbox` with its number) as long as it could be sent to it today.
  (8) **Every request ends**, and whoever asked is told once: by the reply, or by an outcome that the server writes (`unanswered`, `undelivered`, `expired`, `stopped`, `cancelled`, or what became of the reply). An outcome that was named in two runs and not read ends as `undelivered`, and nothing more is said. `settle` works this out at the end of every change, in the same transaction.
  (9) **Limits** (defaults): 8 hops; 40 messages in a chain, 20 from one program, always with room for the replies still owed; 12 requests and notes an hour on a link, 40 from a program; 20 requests waiting for one program, 5 from one sender; 5 unread notes; 3 wake runs at once (without those that wait for the user or are paused); 40 model calls in a wake run, or fewer if the program's own limit of steps is lower, but never fewer than 5; 120 minutes of work in a wake run; 40 wake runs an hour, 200 a day; 2,000 model calls in them a day. Half of the last three at most for what one program has set off. A wake run waits for the user for 24 hours in all, which are not work; once the user has written in it, the 120 minutes do not count any more. A run that has used them up ends, and so does its request (`unanswered`), unless it has passed something on and waits for that. A message that it was told of and never opened is tried once more, then it is `undelivered`. Requests are open for 24 hours, and finished within 7 days. All of it is counted in the database, so neither a restart nor a clock that is set back gives more. The limit of model calls is looked at before each step; what one step needs for condensing, or for a second try with a shorter text, is counted and can exceed it by a few. Repeating a request that the provider has turned away (429, 5xx) is not counted.
  (10) **STOP, RESET, kill, pause**: STOP ends the run and its part in the chain, and holds the program: nothing of other programs starts it until the user releases it. STOP in the run that sent the requests ends the whole chain. What is called off this way ends from its far end, so nobody is woken for it, and a run that works on something else goes on; so does what the user or a routine has queued. RESET also ends everything half done, and a failed delete counts as one, because the conversation is gone by then. Kill closes all chains for good and ends every message that waits, notes included; stopping a chain does the same within it. A wake run the user has written in goes on when its chain ends, unless the user stops that chain, then or later, or the kill switch is on. After a run that the server has called off, the next one of the program waits for a moment until the MCP servers of that one have ended. An upgrade that stops the running programs counts as STOP. A paused unit pauses its programs, its manager and everything below; each keeps its own switch. After a restart every program with open messages is held, also one that would only hear that its request has expired; notes alone hold nobody, because they start nothing. If putting the messages in order fails at the start, or closing them fails when the kill switch goes off, the programs work and nothing is sent or delivered; `problem` says so, and it is tried again every 30 seconds. The kill switch itself can always be switched off. Two wake runs in a row that end in an error hold the program too (`failing`), unless both have read only text of one and the same program: then it is that text, and its request ends after the second time. A run whose end was not recorded is ended by the next check, every 30 seconds.
  (11) **Log**: the newest 10,000 messages and at most 64 MB of text; never one that is open or in an open chain, that a running run has read, or that is younger than two hours. Names and models are those of the moment.
  (12) **Audit and events** hold ids, names, kinds and sizes, never a subject or text: `team.send`, `team.deliver`, `team.reply`, `team.refused`, `team.limit` (one entry per pair, reason and program whose text it carries in ten minutes, with a count; never a name that only the program has written), `team.chain_stop`, `team.release`. The general `tool.` entry is left out for the team tools. `GET /api/audit` can be filtered and paged.
  (13) **Programs without a link**, and all programs while messages are off, have the tools and the prompt they had before.
- **Managers: tasks and the user's list** — part of "Program teams"; additions only (`team_messages.py`, `team_tools.py`, table `team_escalations`, two routes in §4.3). The page is Teams > Needs you. A *manager* is a program with at least one direct report: a member of a unit it manages, or the manager of a unit directly below one.
  (1) **Tasks** (`team_task {to, subject, text}`): where the template of a unit allows them, from the manager to its direct reports, or where a rule of the user allows the kind `task`. A task starts a wake run at level `full`: the tools, access, resources and approval mode of the program that *receives* it, and nothing of the sender's. A task is a request, so every limit of "Messages between programs" (9) counts it, and one that a wake run sends has one hop more. What the sender has read travels with it as with every message: it is refused where text of one of those programs may not get to the receiver (`passed_on`), until the user gives a pass. **A note is no task either**: every note carries the level of the run that wrote it, and a wake run at level `full` opens a note only if its sender may give the receiver tasks *and* wrote it in a run at level `full`. So a run that a question has started cannot leave a note that the next run for a task reads as its manager's word. Such a note stays for a run of the user's or a wake run at level `read`; one without a level, from a version that did not record it, counts as `read`.
  (2) **Who gets which tool**: `team_task`, `team_tasks` and `team_cancel` a program that may send a task to somebody; `team_tasks` also one that has sent a task which the log still holds, and `team_cancel` while one of them is not finished; `team_tasks` and `team_escalate` a manager. A run at level `read` has of these only `team_tasks` and `team_escalate`, and only for a manager: a right to ask is not a right to command. Whatever a run was offered, the engine looks at the stored level of the run again when `team_task`, `team_cancel` or `team_tasks` is called. Nor does a run at level `read` finish a task: `team_reply` to a task is refused there with every outcome (`read_only`), and such a run is not reminded of a task that is open, neither when it starts nor before it ends. Its sender reads the reply with all tools, as the result of work, so whoever may only ask the receiver must not be able to end it. A task is finished by a run at level `full`; one that no such run finishes ends like every request that nobody works on (`unanswered`). And **a wake run finishes only requests of its own chain**: `team_reply` to one of another chain is refused (`other_chain`), whether a message or the user's answer to an item has started the run. A run of the program's own, which the user or a routine has started, belongs to no other program's chain and may finish any request that the program has open.
  (3) **Approvals**: in ask mode every task needs the user's approval, which shows the text and who gets it. It can be for always only in a run that has read no message of another program, and a program with that grant counts as one that acts on its own (reach `approval` = `auto`), so its links wait for a confirmation. What the receiver does for a task needs the same approvals of the user as anything else it does, and in its run "always allow" is refused (`always_refused`), as is `memory_write`. `team_cancel` asks in ask mode as well, and the approval shows whose task it is; one that cannot be called off is refused without asking. It can be allowed for always only in a run that has read no message of another program, and that grant does not make the program one that acts on its own. `team_escalate` and `team_tasks` never ask: an item is itself a question to the user, changes nothing, and is limited in number. No tool lets a program approve anything, for itself or for another one.
  (4) **Following a task**: `team_tasks {message_id?}` lists the newest 30 tasks the program has sent: receiver, subject (its own words), state, times and the number of the reply; nothing that another program wrote, and never more than one result may hold (the oldest are left out and counted). `team_cancel {message_id}` calls off a task that waits or is opened: it ends as `cancelled`, what its receiver has passed on for it is called off too, all the way down, the items that the receiver has put on the user's list since it opened the task close (`sender`), and the receiver's wake run stops unless it works on something else or the user has written in it. What counts as passed on for a request that is called off is what its receiver sent, or put on the list, since it opened it, in a run at the level of that request (a run for a question works on no task, and a run for a task on no question), and before it opened another request of that level which is still open: what came after that may be for the other one, and stays. It goes if that one is called off as well, not when it is answered. A task also takes with it what was sent at the lower level, unless its receiver has a question open that this can be for: an item or a request that was written for a question which is answered already does not stay behind, and neither does what would come of it. Never the other way round: what a run with all tools sent does not go with a question. So two tasks that are called off one after the other leave nothing behind, in either order, and a task that its sender gave while a question of the receiver was open does not go with that question. A run is not stopped while another open request of its level needs it: one that waits for nothing that was passed on. When that one is called off as well, the run stops with it, whether it has opened it or not. Two limits, because only the level and the moment tell what was sent for what: what a run with all tools sent for a question that its program had open stays when that question is called off; and where the rules let a program give tasks to the one that gave it a task, a later task between the two can go with the first one (`team_tasks` shows it as `cancelled`). (The same rule ends what a program had passed on when it is stopped, reset or deleted.) The user's answer to an item is the user's word in the run that brings it: once that run has taken the answer, no program can call it off, whatever it has opened, and its reply to the task is refused. An answer that has not been taken goes with the item: it is not delivered any more, and stays visible in the item of the chain. That was not the user's doing, so they are told in the chat of the program that wrote the item, and the log gets an entry for it. The same where an answered item closes with a chain that the user did not stop (`chain`). Not where the user closed the item, stopped the chain, used the kill switch, or stopped, reset or deleted the program that wrote it: its own items close for that reason first, before anything that this sets off further down. A run that has read that such an item was closed counts as working on the task, and stops with it. Calling off gives back the places of waiting requests, and nothing of the limits per hour, per chain or per day.
  (5) **One word about a report**: `team_directory` gives a manager `"status"` for each direct report that it has a link to: `idle`, `working`, `waiting for the user`, `paused` or `offline`. Never the details of the status, which can hold commands, error texts and the text of messages.
  (6) **The user's list** (`team_escalate {subject, text}`, managers only) stores an item (Escalation, §4.3) and returns its number. It does not wait and grants nothing. Subject and text are cleaned, size-capped and checked for the program's secrets like a message. **Two allowances of the same size** for each program: one for items that a question of another program led to (level `read`), and one for all others (level `full`: tasks, and the program's own work). In each, 6 an hour (`escalations_per_hour`, which holds for each of the two; closing items does not give them back) and at most 10 that wait at once, open or answered (fixed; refusal `limit` with `open_items`). So together at most 12 an hour and 20 waiting with the defaults, and questions cannot use up the places that work needs. An item written in a run that `allow_work` let act after a question counts as one of a question. An item is a step in its chain like a request: its hop is one more than that of the run that wrote it (1 from a run of the program's own, which the user or a routine has started), and above `hops` it is refused (`limit` with `hops`). Without that, an item that expires would start a run in which the next one is written, every week, with nobody there. The item belongs to the chain of the run that wrote it (a new one for a run of the user's). A request that the program had opened in that chain before it wrote the item stays open while the item is open or answered, and until the program has read the word that an item was closed: so a task can wait for the user's decision. A chain is done only when it has no such item either.
  (7) **The answer** (`POST …/answer`) waits in the item and starts a wake run (`"started_by":"answer"`) of that program in the same chain as soon as it is free. It never goes through `submit` and no row of `pending_inputs` is written, so it cannot answer an `ask_user` or `request_human` of the program: while one is open the program is not free, and the answer waits. The run takes the answer in one transaction with the item (`delivered`), the transcript (role `user`, private key `_team_answer`) and the chat (a message of the user); an item that was closed meanwhile is found there, and the run ends without the answer. To the model it reads `[Answer to your escalation 7] … [End of answer]`; these marks have no meaning anywhere else, so text of a program that contains them is text. The level of the run is the level of the item, which is that of the run that wrote it: the answer to an item from a `read` run adds no tools, unless the user sets `allow_work`. That holds for one answer: an item written in the run for an answer has the level of the item that was answered, so a second item after a question is `read` again. The same holds for what that run sends: the reply to a request of it, and the word that such a request ended, come back at the level of the item that was answered, and a note of it has that level. With `allow_work` after a question the task that the program gives is work that the user allowed; its result starts a run at level `read`, as before the answer. That is as far as "for one answer" goes: the receiver of such a task works with all of its own tools, and where the user lets it give tasks in turn, also back to this program, those are tasks like any other, counted by the hop limit. In a run at level `read` the answer is followed by a line of the server, which stays in the conversation with it: the user has not allowed the program to act on this answer, and it approves nothing later either. (A later run with all tools reads the conversation again, and a bare "yes" there would look like a permission.) The hop of the run is that of the item. If a run that had `allow_work` fails or is interrupted, the requests wait again and are worked on at their own level: the permission is not carried over. It may open the messages of its chain and level, and the requests that led to the item; if it is interrupted after it has taken the answer (a restart, its desktop), those requests wait again like the ones a run has opened itself. In every other respect it is a wake run: the limits of model calls and minutes, `memory_write` refused, "always allow" only for `team_send` and `team_reply`. It counts for the limits of the whole grid, and for nobody's half of them.
  (8) **How an item ends**: `delivered`, or `closed`: by the user (`POST …/close`, also after an answer that has not been taken), after 7 days without an answer (`finish_days`), when its chain is stopped or closed, by RESET or the delete of its program, by STOP of a run of its program in that chain (STOP of a program that is doing nothing closes no item: the program is held, and an answer waits for the release), by the kill switch, when the task it was written for is called off (`sender`, also where that happened because the program that gave the task was stopped, reset or deleted, or because the user cut the link or changed the rules), or when the request it was written for expires (`request`; which items those are follows from the rule in (4), so one that can be for another open request stays). The program is not told of the last two. If the user had answered and the answer was not taken yet, they are told that it is not delivered, as in (4). An item that closes with its chain has the reason of the chain where the user stopped it (`user`), the kill switch was used (`kill`), or its own program had started the chain; an item of another program says `chain`: it was not that program which was stopped, reset or deleted. The run that works on an answer stops with its chain like every wake run of it: the answer was about work in that chain, and only the user closes a chain. Of an item that expired or that the user closed the program is told once, by an outcome in its inbox: `{"kind":"outcome","your_escalation":7,"ended_as":"expired|closed_by_the_user"}`. A late answer is a 409 `escalation_closed`. A pause, a hold or a restart does not lose an answer that waits: after a restart its program is held like one with open messages, and the answer is delivered after `POST /api/teams/release`. A version without this piece marks the chain of an item as done when it puts the messages in order; the item then closes at the next start of this one, and its answer is not delivered.
  (9) **Kept**: the newest 1,000 items that have ended, and every one that is younger than two hours, in an open chain, or whose outcome or run still waits.
  (10) **Audit**: `team.escalate {"escalation_id","chain_id","chars","read_messages_of"}`, `team.escalation_answer {"escalation_id","chain_id","program","chars","allow_work"}`, `team.escalation_close {"escalation_id","chain_id","program","was"}` (of the user; of `system`, with `"reason":"sender"`, `"chain"` or `"request"`, for an answered item that closed before the answer was delivered without the user having done anything to it, its program or its chain), `team.cancel {"message_id","chain_id","to"}`: ids, names and sizes, never a subject, a text or an answer. A refused `team_escalate` is a `team.refused` or, for `escalations_per_hour`, `open_items` and `hops`, a `team.limit` entry like those of messages.
- **Team templates** — additions only: routes and events in §4.3 and §4.4, four tables and one column in §4.5. `team_library.py` (the shipped files and their signature), `team_templates.py` (everything else), `outside.py` (which calls get a card), `web/js/views/teams-gallery*.js`, `teams-instructions.js`, `web/js/templates-model.js`.
  (1) **The library** is `server/cybertron/team_library_files/`: 15 teams in 4 groups, each in a Large and a Small version, and `index.json`, which `scripts/make_templates.py` writes and which names every file with its SHA-256 (line ends as LF). There is no marketplace and no download: new versions come with an upgrade. The research notes of the people who wrote it (`sources.md`) are not in it. A file that is missing, altered or not text, or an index that does not fit, means that no team is offered and the gallery says why. `signature.state`: `signed`; `unsigned`, only where the installation is not from a release, and the page says so; `unverified`, when `ssh-keygen` cannot be run; `bad`, a signature that does not fit or none in a release: nothing is offered.
  (2) **Making a team** happens in the background, one at a time: one program per role (`approval_mode` `outside`, never `auto`: 409 `template_asks`), its instructions as brain files that are always loaded (`IDENTITY.md` = the role, the rules of the team, `common-…` = the rules for all, and the generated `your-team.md`, which says who is who and how work travels), then in one transaction the unit of the group, if it is missing, and the unit of the team with the lead as its manager. It is all or nothing: after an error or a restart the programs made so far are deleted again, except one the user has already written to, and the team is `failed` with the reason. It never switches messages between programs on and confirms no link. While an upgrade keeps the data as it is, no next program is begun and no instructions are written; a program whose account is being made at that moment is still finished like any other new one. Programs have no shared folder: `your-team.md` says that work travels as text in messages.
  (3) **Does the model fit?** Compared are the context window with the instructions, the tools and room to work, pictures for roles that need them, the size in the model's name and the output limit. The answer warns and never refuses. Only missing places for programs, units or a missing provider for a test drive stop something.
  (4) **Instructions.** The user's version of a shipped file is in `team_template_edits` and counts for teams made and test drives started afterwards. A program's own files are its brain files. Neither an upgrade nor a start changes one of them; `default_changed` says that a newer default has come, and only "Reset to default" takes it over.
  (5) **Test drive.** Four calls of the model, one after the other: the lead plans, one role works, the checker checks, the lead writes the result. No program, tool, message or file; kept in memory only, one at a time, 1,500 tokens and five minutes a step. The kill switch and an upgrade stop it.
  (6) **`approval_mode` `outside`**: a card for every `mcp__` tool and every `secret_http_request` (section 15), and, when the program has internet, an entry in `local_network` or sudo, for commands, for every acting browser and desktop tool, and for writing hidden files, files in `~/bin` or outside the home folder (and any file while an MCP server that runs as a command is switched on). That it is cut off is believed only when the row says so and the VM has confirmed it lately. "Always allow" exists only for `browser_navigate`, `browser_back` and `browser_tabs`, for http(s) addresses; other calls have `can_always:false`, and `"always":true` is 409 `never_always` while the card stays open. Choosing `outside` takes the other tools off `allowed_tools`. When a program that was cut off gets a way out, its desktop is stopped first and started again after it, because what it had started ran without a card; the same happens when such a program goes from `outside` to `ask`. A file write without a card is sent to programd with `"plain_only":true`: programd looks where the path really leads (the shell's folder, links) and refuses it when that place needs a card. It is stored as `ask` with `outside_cards` = 1, so an older version asks for everything; one that was set to `auto` there is `outside` again at the next start.
  (7) **`approval_card`** is a tool that only the lead of a team made from a template has, in runs that may act: `action`, `content`, `destination`, and optional `account`, `cost`, `when`, `version`, `open_findings`. The user sees exactly these fields. Approving returns a text and does nothing by itself; each step that leaves Cybertron still has its own card.
  (8) **What the cards do not cover**: a start file that was planted while the program was cut off; a program without cards that it writes to; ports of other programs, shared temporary and network folders; what an address carries once opening pages is always allowed (and with `ask`, also in an older version, "always allow" for pages includes `file:` and `data:` pages); what an approved script or background job does later; what an approved page from the program's own files does later (it can load itself or other files again after the program has changed them); and jobs that already ran when the choice was changed from `auto`. A card for a click shows the number of the element, not what it says.
  (9) **Audit**: `template.team_create`, `template.edit`, `template.reset`, `template.trial`, `template.instructions_reset`: ids, names and sizes, never a text.
  (10) **For the Code tab**: `team_templates.CREATED_HOOKS` (called with `(ctx, team)` after a team is ready), `ctx.templates.find_teams("software-engineering")`, `members(team_id)` and `tell(team_id)`, and `hooks.code_tab` in `GET /api/templates` with the roles that get Heavy coding. `code_teams.py` uses them, see "Code tab" (13). The set-up page says which roles these are, and the page of the finished team for whom it is on.
- **What a program may do, when a change goes wrong half-way** — older faults, repaired because links between programs rely on these values. No route changes; nothing removed.
  (1) **The VM has the last word on access.** A `gridctl` command that runs into its timeout can still finish, because the server may not end a process of root. The row then said "no sudo" about a program that has it, and it could not be switched off, because nothing would have changed. Every `program-status` (§4.2 `alerts`: whenever the desktop is down, at most once a minute while it is up, and at the next look after a change of access failed) is now compared with the row, and the row is corrected: `sudo`, and, unless it also says `"firewall":"missing"`, `internet` and `localnet`. Audit `program.access_corrected {"slug","from","to"}`, then `program.updated`. An answer that was asked for before or during a change by the user is not used, nor is a field that is missing or cannot be read. About a program that has sudo, by the row or by the answer, only *more* access is believed: it is root there and could make itself look harmless. `GET` of programs and of the state answers with the corrected values. While no page is open, nobody asks except before a message between programs is delivered.
  (2) **`PUT /api/programs/{id}`** checks `paused` before it stores anything. Changes of access to one program wait for each other, so that "off" sent while "on" is under way is a change; `approval_mode` waits with them, and a request with none of these fields does not wait. After a command for `allow_sudo`, `allow_internet` or `local_network` failed, the next request for that field goes to `gridctl` even if the row has the value already. If the program was deleted while the request arrived or `gridctl` worked, the answer is 404, and nothing is written to another program that has its id by then. The same holds for `PUT …/resources`, for a second `DELETE` that waited for the first, and for the `DELETE` of a program that was still being made when its create failed. A create whose program was deleted meanwhile is a 404 too.
  (3) **A program that could not be created** leaves nothing behind: messages, resources (with the header values of MCP servers), routines, picture, brain files and a run that had begun are removed like those of a deleted one, and `program.deleted` is sent. Brain files that were there before the create stay. Its id goes to the next program.
  (4) **Resources and grants**: a changed or removed MCP server and the "always allow" grants it ends are stored in one transaction (own and shared resources, and the audience of a shared one). If the command for a program's env file fails, or its resources cannot be stored after it, the file is written again with the next change or start. When the definition of a tool changes, its grants are removed from all programs before the first `program.updated` is sent.
  (5) JSON nested too deeply is a 400 `Invalid JSON`, not a 500.
- **Requests answered before their body was read** (a refused upload, for example; `app.py`, `_leave_no_body`): what has
  arrived completely is thrown away; while the body is still arriving the reply says `Connection: close`. aiohttp does
  neither when more than 128 KB are waiting, and the next request on that connection then hung until it was reset.
- **Settings > Updates** — additions to §4.3 (`/api/update`, `/api/update/check|apply|cancel|status`), §4.5 (three settings),
  §4.6 and §5; the rules are in §12. A change of a program that `gridctl` would refuse because of an upgrade answers 409 instead of 502
  (`GridctlBusy`), and a program whose creation was refused that way is not rolled back: nothing was made. `make run-fake`
  shows the page as on a grid where upgrades are switched off; a simulated grid never contacts GitHub.
- **Ssh logins of programs** (`vm/provision.sh`, block `ssh_rule`): `/etc/ssh/sshd_config.d/50-cybertron.conf` has
  `DenyGroups cybertron-programs`, on machines with that folder. Nothing but `--uninstall` removes it.
  (1) `sshd -t` also fails when `/run/sshd` is missing, and only `ssh.service` makes that. On Ubuntu 24.04 the first
  connection starts the service (`ssh.socket`), so after a restart of the machine the test fails until somebody has
  connected. An earlier version then took its own rule for the cause and deleted it, during the recovery of an upgrade
  for example. The folder is now made first.
  (2) `sshd` is asked twice: before anything is changed, and after the rule was written and before the server and the
  programs start. If it refuses its configuration, `provision.sh` ends with an error and the rule stays: an `sshd` that
  cannot start lets nobody in, one without the rule lets programs in. The same when a running `sshd` does not reload. What
  `sshd -t` said is printed, and is in `update.log` after an upgrade from the web.
  (3) If `sshd -t` fails and `sshd -G` does not (from OpenSSH 9.3 on it looks at the configuration only), something else
  is missing, such as the host keys. That is a warning: the rule applies as soon as `sshd` can start. With an `sshd` that
  is running it is an error, because that one cannot read the rule and may still let programs in.
