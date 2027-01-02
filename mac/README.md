# Cybertron on macOS

The grid, where your programs and their desktops live, runs in one private Ubuntu 24.04 VM made
with [Lima](https://lima-vm.io) (Apple's Virtualization framework). The Mac only shows the UI. One script does everything: `mac/cybertron`
(bash 3.2 and the tools macOS ships with; no Python, no Homebrew run on your behalf).

| File | Purpose |
|---|---|
| `cybertron` | The launcher: install, start, stop, status, resources, local-llm, uninstall, ... |
| `lima.yaml.in` | The VM definition (what the VM may see of the Mac; see [Security model](#security-model)) |
| `local-llm-models.json` | Recommended Ollama models by spare memory, for `cybertron local-llm` |
| `gpu-install.json`, `gpu-models.json` | What [Use GPU](#use-gpu) may install and download, and nothing else |
| `register-provider.py` | Runs inside the VM: adds, tests and removes the local-model provider, checks the programs that use it |
| `cybertron.icns`, `make-icon.sh` | The app icon and the developer script that makes it |

Tested on an Apple silicon Mac with macOS 26 and Lima 2.3.0 (by hand, and with the opt-in
`make test-mac-live`, which installs, checks, stops, starts and removes a throw-away grid).
macOS 13 or newer is required; Intel Macs are best effort and untested.

## Install

```bash
cd ~/Cybertron            # this folder, wherever you put it
bash mac/cybertron install
```

Always start it with `bash` like this. If the folder came from a zip downloaded with a browser,
macOS marks its files as downloaded and will not let you double-click or run them directly;
passing the script to `bash` works anyway.

What `install` does, step by step (each step is skipped when already done, so running it again
repairs or reconfigures):

1. Checks the Mac: macOS version, processor, hardware virtualization, free disk, the UI port.
2. Finds Lima 2.3 or newer: the one recorded before, then its own copy, then `limactl` on your
   PATH and Homebrew's usual places. If there is none (or with `--private-lima`) it downloads the
   pinned Lima release from GitHub, checks it against the SHA-256 written into the script, and
   unpacks it to `~/.cybertron/lima-dist`. It never runs `brew`.
3. Creates the VM `cybertron` in a Lima home of its own, `~/.cybertron/lima` (your `~/.lima`,
   and any VM you made with Lima, are never read or changed). The first time this downloads
   Ubuntu 24.04 (about 600 MB, checked against its pinned digest).
4. Copies this folder into the VM (`/opt/cybertron-src`, owned by root, without macOS metadata)
   and runs `vm/provision.sh --bind 127.0.0.1` there. The full output goes to
   `~/.cybertron/logs/install.log` (with `--auth password` the setup token is left out of it; it
   stays in `/etc/cybertron/setup-token` inside the VM).
5. Waits for the UI, installs the launcher (a copy of the script in `~/.cybertron/bin`, so the
   folder can move afterwards) and **Cybertron.app** in `~/Applications`, and opens the UI.

Options: `--port N` (default 7717), `--cpus N`, `--memory GB`, `--disk GB` (only used when the VM
is created; afterwards see [Scaling](#scaling)), `--auth password` (a login; see below),
`--with-node`, `--browser auto|chrome|chromium|none` (the programs' browser inside the VM),
`--browser-profile own|shared` (see below), `--private-lima`, `--local-llm` (run the
[local model guide](#a-local-model-ollama-on-the-mac) afterwards without asking) or
`--no-local-llm` (do not offer it), `--no-open`, `--allow-downgrade` (see
[Upgrading](#upgrading)), `--verbose`, `--yes`.

On an Apple silicon Mac with enough memory for a useful model, and none set up yet, the install
ends with "Set up a local model on this Mac now?" and runs the same guide after a yes. With `--yes`
or without a terminal it only prints the command. A no, or a guide that stops, never undoes the
install.

**Browser profile.** `--browser-profile own` opens the UI in a browser profile of its own
(`~/.cybertron/browser-profile`; Chrome, Edge, Brave or Chromium), so your extensions never see
the grid, but the window runs as a second copy of the browser with its own Dock icon.
`shared`, the default, opens it in your normal profile. The choice is remembered; running the
install again with `shared` switches back and deletes the profile.

Default size: half the cores (2 to 8), a quarter of the memory (4 to 16 GB), and 40 GB of disk
(20 GB when less than 60 GB is free). Memory is a ceiling, not a reservation, and the disk file only
takes the space the grid really writes, so these are safe to leave. Each running program's desktop
with its browser uses about 0.5 to 1 GB.

## Commands

After the install the launcher is `~/.cybertron/bin/cybertron` (put it on your PATH or call it
with its full name). `cybertron help` lists everything.

| Command | What it does |
|---|---|
| `start [--no-open] [--quiet]` | Starts the VM if needed (after checking the port), restarts the server if it does not answer, makes the local-model link again, opens the UI |
| `stop [--force]` | Stops the VM. All programs stop until the next start |
| `restart` | Stop, then start. Also hands the VM's memory back to macOS |
| `status [--json]` | The versions of the grid and of this launcher (an upgrade in the web UI changes only the grid), VM state and size, UI health, the Mac memory the VM holds, autostart, local model |
| `open [--print]` | Opens the UI as an app window of Chrome, Edge, Brave or Chromium if one is installed (in its own profile with `--browser-profile own`), else in the default browser. `--print` only shows the command. Always `http://127.0.0.1:<port>/`, never `localhost`: Lima forwards only IPv4, and `localhost` tries `[::1]` first, where another app on the Mac could listen |
| `resources [...]` | Shows or changes CPUs, memory and disk (see [Scaling](#scaling)) |
| `local-llm [...]` | A model on this Mac with Ollama (see [below](#a-local-model-ollama-on-the-mac)) |
| `gpu [...]` | Training jobs on this Mac's GPU, for an administrator (see [Use GPU](#use-gpu)); everybody else uses Settings |
| `upgrade [--fast] [--restart-programs] [--allow-downgrade] [--yes]` | Run from the updated Cybertron folder: copies it into the VM and provisions again. `--fast` skips the package updates. Programs, their data and settings are kept (see [Upgrading](#upgrading)) |
| `autostart on\|off\|status` | Start the grid when you log in (a LaunchAgent; off by default) |
| `logs [--server\|--vm\|--install\|--launcher] [-f]` | The server's journal, Lima's VM logs, the last install, the app's own log |
| `shell [command...]` | A shell (or one command) inside the VM, as the VM's admin user |
| `uninstall [--keep-vm] [--yes]` | See [Uninstall](#uninstall) |
| `version`, `help` | |

Exit codes: 0 ok, 1 error, 2 wrong usage, 3 something needed is missing, 4 the port is in use,
5 provisioning failed, 6 not installed, 7 the UI did not answer in time, 8 refused by a guard
rail, 130 cancelled (or a question that needed `--yes`).

**The app.** `~/Applications/Cybertron.app` is made on your Mac by `install` (never downloaded),
so macOS opens it without a security prompt. It runs `cybertron start` and exits once the UI is
open; if something fails it shows a dialog with a button for the log. Closing the browser window
does not stop the programs: they keep working in the VM until `cybertron stop`.

**After sleep** the VM pauses with the Mac and its clock is corrected by Lima. `start` (or the app)
after waking finds it running and only checks it.

### Upgrading

Update the Cybertron folder, then run `bash mac/cybertron upgrade` in it.

- **Do not change the grid by hand while an upgrade is running**: no second `install`, `upgrade` or
  `provision.sh`, no edits with `cybertron shell`. See [Updating](../README.md#updating).
- **Older versions are refused.** If the folder is older than the installed version, the command
  stops (exit 5) before the grid is changed. `--allow-downgrade`, for `upgrade` and `install`,
  installs it anyway; the older version may not understand the newer version's database and
  settings. A folder from before this check existed (without `vm/COMMIT`) is not checked. If the
  launcher does not know the installed version (after `uninstall --keep-vm`, a run that failed
  half-way, an upgrade in the web UI, or a change made inside the VM), only the VM can refuse:
  `install --port` has moved the port by then, and the next install from an up-to-date folder puts
  that right.
- **What is installed** is in `/opt/cybertron/VERSION.json` inside the VM:
  `cybertron shell cat /opt/cybertron/VERSION.json`. The commit is known when the folder is a git
  checkout and git is installed on the Mac, or when it is a ZIP downloaded from GitHub.
- **Private files** that git ignores are not copied into the VM from a git checkout. Any other folder
  is copied whole; see [Updating](../README.md#updating).

## What it changes on the Mac

Everything Cybertron keeps is in `~/.cybertron`:

| Path | Content |
|---|---|
| `~/.cybertron/config` | Port, the Lima in use, the Cybertron folder, version, login mode, browser profile (plain `KEY=value` lines) |
| `~/.cybertron/bin/cybertron`, `share/` | The installed launcher and its files |
| `~/.cybertron/lima/` | The private Lima home: the VM (its disk holds every program and all grid data) and its ssh key |
| `~/.cybertron/lima-dist/` | Only if Lima was downloaded |
| `~/.cybertron/local-llm` | Only after `cybertron local-llm`: the model, its alias, context and memory estimate, provider id and name |
| `~/.cybertron/browser-profile/` | Only with `--browser-profile own`: the browser profile the UI opens in (its session and cache, nothing else) |
| `~/.cybertron/gpu/` | [Use GPU](#use-gpu): its marks and record; after it was turned on also a private Python with its packages, models, datasets and results |
| `~/.cybertron/keychain-id` | The name of the keychain item below. Not the key |
| `~/.cybertron/logs/` | Install, Lima, app, autostart and GPU logs |

Outside it: `~/Applications/Cybertron.app`, one item in your login keychain ("Cybertron: key for stored secrets"), and with autostart on
`~/Library/LaunchAgents/io.github.mrlazerus.cybertron.grid.plist`. After `cybertron local-llm`,
Ollama has one more model name, `cybertron-<model>` (an alias: no second download). Nothing else:
no system settings, no network settings, no changes to Ollama's configuration, nothing installed
with Homebrew, no admin password asked for. Lima's shared download cache
(`~/Library/Caches/lima`) holds the Ubuntu image.

`CYBERTRON_HOME=/some/other/folder` makes a fully separate installation (for development): the
VM, app (`$CYBERTRON_HOME/Applications`), LaunchAgent (`$CYBERTRON_HOME/LaunchAgents`, its own
label) and everything else go there, and the real one is not touched.

## Security model

How the VM is set up (`lima.yaml.in`; every setting that matters is written out, so a newer Lima
with other defaults changes nothing):

- **No shared folders** of any kind: the VM cannot see your home or any other file on the Mac.
  The code is copied in, not mounted.
- **No ssh agent forwarding, no X11 forwarding, no host ssh keys.** The VM is reached with a key
  made for it (`~/.cybertron/lima/_config/user`, readable only by you; whoever can read it is root
  in the VM, which equals your Mac account anyway).
- **The Mac's loopback is closed** to the VM (`networkOpts.hostLoopback: false`): services that
  listen on the Mac's `127.0.0.1` cannot be reached from inside. The only exception is the
  local-model link, if you set it up (see below).
- **One port forward**, the UI, on the Mac's `127.0.0.1` with the same port number as inside.
  Everything else a program may listen on (its VNC, its browser's DevTools port, a web server) is
  explicitly not forwarded. The UI is not reachable from your network or over IPv6.
- No proxy settings, no Rosetta, no containerd, no host name or full name of the Mac user copied
  in. The VM uses the Mac's time zone.

Inside the VM everything is as described in the main README's
[security model](../README.md#security-model-and-its-limits): one Linux account per program, the
firewall, no login by default.

**Who can open the UI.** Without a login, every process and every user account on the Mac can
open `http://127.0.0.1:7717/` and so controls every program. Web pages in your browser cannot
(the server checks the Origin, a custom header on every change, and its own host name). If other
people use your Mac, or you run software you do not trust, install with `--auth password`; the
launcher then tells you how to read the one-time setup token.

**What the VM can reach.** The internet. Programs cannot reach your home or office network: the
VM's firewall refuses their connections to private addresses (`10/8`, `172.16/12`, `192.168/16`,
link-local, multicast, `fc00::/7` and the like), including Lima's gateway `192.168.5.2` (apart
from DNS) and Mac services that listen on all addresses (file sharing, an AirPlay receiver, an
Ollama you set to `0.0.0.0` yourself). If a program needs a device there, allow its address (or
one port of it) under **RESOURCES > Local network access** of that program. The VM itself - the
control server (for an MCP server or model server on your LAN) and a program with `allow sudo` -
still reaches the LAN like any VM behind NAT. Loopback-only services on the Mac are out of reach
for everything in the VM, apart from the local-model link.

**Port squatting.** The UI forward only exists while something listens on the UI port inside the
VM. If the server is down, a program could listen there and be shown on the Mac as a fake UI
(the server restarts and holds the port, so the window is small). For the local-model link,
`cybertron start` makes the link at every start, whether Ollama runs or not, so the VM's sshd
holds `127.0.0.1:11434` from then on and no program can take it. Should a program hold the port
first (in the seconds between the VM's start and the link), the link is refused, `cybertron
status` names the program, and the control server refuses to send model requests to a loopback
port that a program's account listens on.

## Scaling

```bash
cybertron resources                                  # current size, Mac totals, memory in use
cybertron resources --suggest --programs 4           # a size for 4 programs at once
cybertron resources --cpus 6 --memory 12 --disk 60   # change it (restarts the grid, about 30 s)
```

Lima can only change the size while the VM is stopped, so `resources` stops it, changes it and
starts it again (after asking; `--yes` skips the question). On a stopped VM the change applies at
the next start. Inside the VM the disk grows on its own.

Guard rails (refused with exit 8): CPUs between 1 and the Mac's cores; memory at least 2 GB and
never more than the Mac has; the disk only grows and is at least 10 GB. Memory above the safe
maximum - the Mac's memory minus max(4 GB, an eighth of it) minus the memory set aside for a
local model - needs `--force`. More CPUs than cores minus two, or a disk larger than the free
space, only warn.

**Memory is a ceiling.** The VM takes memory from macOS when programs need it and does not give
it back while it runs, even when they become idle; memory it never touched is never taken, and
macOS can compress or swap idle VM memory. `cybertron restart` hands it all back. Settings >
About in the UI shows memory, CPU load and disk as the VM sees them, and a hint when it runs
short.

## A local model (Ollama on the Mac)

```bash
cybertron local-llm --dry-run          # look and recommend; changes nothing
cybertron local-llm                    # do it, asking before each change
cybertron local-llm --model qwen3:14b --context 24576   # a model of your choice
cybertron local-llm --remove           # undo
```

1. **Hardware.** On Apple silicon the model shares the memory with macOS and the grid VM. Usable
   for a model: the smaller of 70 % of the memory (about what macOS lets the GPU use) and the
   memory minus the VM's ceiling minus 6 GB for macOS. Examples: 16 GB Mac with a 4 GB VM: 6 GB
   (below what agent work needs); 24 GB with 6: 12 GB; 32 GB with 8: 18 GB; 64 GB with 16:
   42 GB. Intel Macs: not worthwhile, the guide says so and stops.
2. **Recommendation** from `local-llm-models.json`: one to three models that fit together with
   their context window, all of them able to call tools. A model you already have is marked
   "already downloaded" and becomes the default choice; a longer name of the same build counts too
   (`qwen3:14b-q4_K_M` for `qwen3:14b`, when the size agrees), and is used as it is. A build that cannot call tools does not count. When a model is set up
   already and Ollama still has it, that one is the default, with the context it was given, so
   running the guide again repairs without changing the model; `--model` starts over. The file says
   when it was checked against the Ollama library. Below about 8 GB the guide says plainly that local models are too
   slow or unreliable for agent work and recommends a cloud or company provider.
3. **Ollama.** It uses the Ollama you have (and starts the app if its server is not running).
   It never installs it; if it is missing it prints `brew install --cask ollama` and the download
   page, and stops.
4. **Model.** `ollama pull` only after showing the size and asking. Then an alias,
   `cybertron-<model>`, that only adds the context window (`PARAMETER num_ctx`): Ollama's
   OpenAI-compatible API cannot set it per request, and without it models run with a few
   thousand tokens and forget what they were doing.
5. **Link.** Ollama keeps listening on the Mac's `127.0.0.1:11434`; nothing about it is changed.
   The VM reaches it through one forward on Lima's own ssh connection: VM `127.0.0.1:11434` to
   Mac `127.0.0.1:11434`, nothing else of the Mac's loopback. The VM's firewall rejects the
   programs' accounts on that port, so only the control server uses it. `cybertron start` makes
   the link again after every start (it ends with the VM), also when Ollama is not running (the
   link does not need it, and it keeps the port from being taken), and checks that it is the
   link, not a program, that holds the port. `cybertron status` then says "linked" or "linked,
   Ollama is not running on this Mac".
6. **Provider and proof.** The provider "Local (Ollama on this Mac)" is added through the API from
   inside the VM and tested with the same TEST as in the UI: a reply and a tool call. A second run
   updates the provider it made (by the id it remembered, while that still points at the link;
   without the id, only one with the same address and the name "Local (Ollama on this Mac)").
   A provider you made yourself for the same address under another name is never changed. Then `ollama ps` shows what was loaded. With the password
   login on, it prints the values to enter in Settings > LLM Providers instead, and stops there.
7. **Default provider and programs.** Only when the provider passed its test. If it is the only
   provider, or the default one does not work (it lists no models and its test fails), it becomes
   the default; a default that works is only replaced after a yes. Then the guide lists programs
   that cannot work, because their provider does not or because it does not list their Model
   override (or, for a provider on this Mac's Ollama, that provider's own model), and asks once
   whether to switch them to the new provider and clear the override. Each
   program that uses the new provider gets a PASS or FAIL for a reply and a tool call with its own
   settings; nothing is written to its chat. At the end it offers to send one real message
   to a program that is free. With `--yes` a working default and all programs stay as they are,
   no message is sent, and the guide prints what to change.

The memory the model needs is remembered and lowers the safe maximum for the VM in
`cybertron resources`.

`--remove` deletes the provider (only the one it remembered, and only while it still points at
the link), the link and `~/.cybertron/local-llm`, and offers to remove the alias from Ollama. Ollama and the models you downloaded stay; it prints the commands to remove
them (`ollama rm <model>`; Ollama itself: quit it and move Ollama.app to the Trash).

A program with `allow sudo` is root in the VM and can reach Ollama (and pull or delete models),
but still nothing else on the Mac.

**The key of the stored secrets.** API keys and passwords in the VM are encrypted
([Secrets](../README.md#secrets)). Their key is in your login keychain, and `cybertron start`, `open` and the app hand it to the VM, where it is in
memory only. It is never an argument of a command, and never in a file or a log. macOS lets a program of your own user ask for it the way the
launcher does (`/usr/bin/security`), so it protects the disk of the VM and its copies, not against software that runs as you. Over ssh the keychain is
usually locked: after a restart of the VM the secrets stay locked until Cybertron is opened at the Mac itself. If you will be
away, leave the Mac logged in and the grid running.

## Use GPU

Programs can ask to train a model on this Mac's GPU. **It is not in this version yet**: the two lists
below are empty, so Settings says so and nothing can be installed. This section describes the part on
the Mac.

It is turned on in the UI (Settings > Use GPU), with no terminal and no password. Every job still
asks first. It needs an Apple chip and 16 GB of memory.

**How a click reaches the Mac.** While the grid runs, one helper (`cybertron gpu-helper`, started by
`start`, the app and autostart) asks the VM over Lima's own ssh connection whether there is a
request. No port is opened for it. A request is one of nine fixed words with an id, a one-time
number and at most a model name or a SHA-256. It cannot name a package, an address, a path or a
command; what does not fit is dropped and noted. "Off" works always; without the helper nothing
stays on: the service turns itself off when it has not heard the helper for 10 minutes (sleep does
not count).

**What runs.** A Python service of its own, in a private Python below `~/.cybertron/gpu`. It talks to
the grid through one Unix socket (again over Lima's ssh connection) with a key made anew each time,
checks every approval again, runs one job at a time in a sandbox and keeps a record in which each
line carries the hash of the one before. It is turned off when a program with `allow sudo` runs,
when the grid stops, and when the VM is gone for 10 minutes. When only the server does not answer for
10 minutes, a running job is paused.

**Off ends the jobs**: the running one stops, waiting ones are cancelled, and the last save of a job
is kept (see below). Only the restart after an upgrade keeps the jobs you had approved. Turned off,
locked or stopped at this Mac (`gpu off`, `gpu lock`, `gpu stop-all`, `stop`, `restart`), it stays off
until somebody turns it on again; when it went away by itself, the server turns it on again.

| Command | |
|---|---|
| `gpu`, `gpu status [--json]` | State, job, helper, lock |
| `gpu on [--yes]`, `gpu off` | As in Settings |
| `gpu pause`, `gpu resume` | A running job ends at its last save and goes on from there |
| `gpu test [--conformance]` | Tests this Mac; `--conformance` checks the rules of the service one by one, in a temporary folder of its own (best while no job runs) |
| `gpu stop-all`, `gpu clear` | Ends everything at once, also when something hangs; nothing starts again before `gpu clear` (or the same in Settings) |
| `gpu lock`, `gpu unlock` | Locked: Settings shows no switch, and the Mac takes no request but off, also none to upgrade its files |
| `gpu log [--last N] [--verify]` | The record; `--verify` checks its chain, and against the macOS log as far back as that goes |
| `gpu models [add\|remove NAME]` | The models of the list |
| `gpu remove` | Off, and removes the Python, the packages and the converter; models, results and the record stay |

An administrator of the Mac can lock it for every user: `sudo mkdir -p /Library/Cybertron && sudo touch
/Library/Cybertron/lock-gpu`. Only an administrator can undo that. A lock that was set in the VM
(`gridctl feature-lock gpu on`) is not touched by the Mac.

`stop` and `restart` ask first when a job runs (`--yes` answers). An upgrade, here or in the web UI, turns Use
GPU off while the files change and on again by itself, when the test of this Mac passes; the jobs you had
approved go on. If the list of what is installed changed, it stays off and Settings asks first.
What a failed or cancelled job had saved stays in `workspace/jobs` for 7 days, counts towards the 100 GB of
the workspace, and is then removed (while Use GPU is on, or the next time it is turned on). `uninstall --keep-vm` keeps models, results, the record and a lock; `uninstall`
deletes them.

**Limits to know.** While it is locked and off, nothing the web UI asks reaches this Mac, and that
includes the files of an upgrade. They then come with the installer or with `cybertron upgrade` from a current
folder, or with the next start of Cybertron after `gpu unlock`. The sandbox uses `sandbox-exec`, which Apple calls
deprecated; the test before every start shows whether it still works. Whoever is logged in to this
Mac as you can change the record; `--verify` then notices it only as far as the macOS log still has
the witness lines.

### The two lists of Use GPU

Both are part of a release and of its signature. Nothing outside them is ever downloaded. Every
`size` (bytes) and `sha256` has to be taken from the file itself, never from a web page. `released`
is `true` once that was done for every file. Then Settings offers Use GPU.

`gpu-install.json` has two lists, `install` and `converter`, of

```
{"name": "a-z0-9-", "title": "...", "version": "...", "size_mb": 0, "files": [
  {"kind": "runtime|wheel|folder", "name": "file name", "url": "https://...", "size": 0, "sha256": "..."}]}
```

- `runtime`: a `.tar.gz` with exactly one top folder, `python/`, in it `bin/python3`.
- `wheel`: also `"package"` and `"version"`; every dependency has to be listed, because pip runs
  without the network and without looking for dependencies.
- `folder` (only in `converter`): a `.tar.gz` with exactly one top folder, `converter/`, or the official
  source archive of llama.cpp at one commit, with the one top folder `llama.cpp-<40 hex>`. Of that archive
  only `convert_hf_to_gguf.py`, `conversion/`, `gguf-py/`, `models/templates/` and `LICENSE` are kept.

`gpu-models.json` has `models`:

```
{"name": "a-z0-9-", "title": "...", "billions": 0.0, "bits": 4, "size_mb": 0, "license": "...",
 "files": [{"name": "file name", "url": "https://... (with the exact revision)", "size": 0, "sha256": "..."}]}
```

`billions` may be a fraction; the other numbers are whole. A title has only letters, digits, spaces
and `().,+_-`, at most 80.

### The files on the Mac after an upgrade in the UI

The helper takes them from the VM (`gridctl gpu-host-bundle`) as a tar of exactly two files:
`host-bundle.tar` and `host-bundle.tar.sig`, a signature of the release key (`ssh-keygen -Y sign -n
cybertron-host-bundle`), or two, one after the other, during a change of keys. `scripts/make_release.py` makes them. It is used only if the signature, the SHA-256 that was confirmed in
Settings, every file name and the version (not older) are right. In `host-bundle.tar` are ordinary
files only, without folder entries: `VERSION`, `cybertron`, `gpu-install.json`, `gpu-models.json`,
`hostgpu/cybertron_common/{__init__,hostgpu}.py`, `hostgpu/cybertron_hostgpu/...`, and if wanted
`release-signers`, `lima.yaml.in`, `cybertron.icns`, `local-llm-models.json`, `register-provider.py`.

The keys on the Mac (`~/.cybertron/share/release-signers`) follow the rule of the keys in the VM. A signed
upgrade brings its own list, which has to accept that upgrade itself. An upgrade from a folder keeps the
installed keys and says so when the folder has others; `upgrade --replace-release-key SHA256:...` takes over the
folder's, in the VM and on the Mac.

Until the checked files are complete in one folder (`~/.cybertron/.host-update`), nothing has changed. An upgrade
that is interrupted after that is finished by the next helper.

## Uninstall

```bash
~/.cybertron/bin/cybertron uninstall            # everything, the VM with all programs included
~/.cybertron/bin/cybertron uninstall --keep-vm  # keep the VM (and the local-model choice)
```

It lists what will go and asks first. It removes the LaunchAgent, deletes the VM (**all
programs, their files, brains and settings**), the app, the keychain item and `~/.cybertron`. With `--keep-vm` the
keychain item stays, because the kept VM needs it. The
VM is stopped and kept in `~/.cybertron/lima`; `bash mac/cybertron install` brings it back on the same port, as it
was. If Lima is gone and the VM still runs, `--keep-vm` stops with an error and removes nothing
(it could not stop the VM). The UI's own browser profile (`--browser-profile own`) is removed
in both cases: it only holds the UI's session and cache. Left alone, and named at the end: a Lima installed with Homebrew, `~/.lima`, Lima's download
cache (`limactl prune` empties it), Ollama and its models. Uninstall only deletes a folder that
Cybertron made (it carries a `.cybertron-home` marker, the launcher's config or the VM), never `$HOME` or
a folder above it, so a mistyped `CYBERTRON_HOME` is refused instead of deleted.

## Troubleshooting

| Symptom | What to do |
|---|---|
| "port 7717 ... is already in use by 'X'" (exit 4) | Stop X, or move Cybertron: `bash mac/cybertron install --port 7727` from the Cybertron folder. The VM and programs stay. |
| "Lima ... is no longer found" (exit 3) | Lima was uninstalled or moved. `brew install lima`, or `bash mac/cybertron install --private-lima` to use the pinned copy. |
| The app shows "could not start" | Press "Show log", or `cybertron logs --launcher`. `cybertron start` in Terminal shows the same with more detail. |
| The UI does not answer (exit 7) | `cybertron logs --server`; `cybertron shell systemctl status cybertron`. `cybertron upgrade --fast` from the folder repairs a broken install. |
| Provisioning failed (exit 5) | `bash mac/cybertron logs --install` (from the folder; the installed `cybertron` exists only after a first install finished) has the whole output. Re-running the install is safe; until it finishes, `start` says to run it again. |
| The VM is in state "Broken" | `cybertron logs --vm`; `cybertron stop --force` (it forces Lima to stop from any state but Stopped) then `cybertron start`. |
| The UI says "Secrets locked" | The VM runs without its key. Open Cybertron at the Mac itself (not over ssh), or run `cybertron start` there. If the keychain item was deleted, **Settings > Stored secrets** lets you enter the secrets again. |
| The Mac feels slow / memory is used | `cybertron resources` shows what the VM holds; `cybertron restart` gives memory back; a lower `--memory` caps it. |
| A program using the local model fails with "Cannot reach the model endpoint … Server disconnected" (or "connection refused") | `cybertron status` shows whether the VM reaches Ollama. "linked, Ollama is not running": start the Ollama app (the link is already there; while Ollama is closed, the link takes the request and drops it, hence "Server disconnected"). "NOT linked": `cybertron start` ("connection refused" usually means this). If a program holds the port, `status` names it, and the model request is refused with "port 11434 on this machine is held by the program account …"; stop that program's desktop. |
| A program says the model was not found, although the provider's TEST passes | Its Model override names a model the provider does not have. Clear it in the program's settings, or run `cybertron local-llm` again: it keeps the model that is set up (press Enter), finds such programs and offers to repair them. |
| A local model is very slow | `ollama ps` should say `100% GPU`. If not, the model and its context do not fit: choose a smaller one or a smaller `--context`, or give the VM less memory. |
| Start the grid at login | `cybertron autostart on` (off: `autostart off`). |
| Ctrl+Space (talk to text) does nothing in the chat | macOS often uses Ctrl+Space for "Select the previous input source": turn it off in System Settings > Keyboard > Keyboard Shortcuts > Input Sources so the browser receives it. |
| The microphone does not work for talk to text | The first time, the browser asks to use the microphone; allow it there, and in System Settings > Privacy & Security > Microphone for that browser. |

## Developers

`make test` covers the launcher without a VM (a stub `limactl`). `make test-mac-live` (Apple
silicon, Lima installed) runs a real install in a throw-away `CYBERTRON_HOME` under your home
folder on port 7737, checks status, the UI and what the VM can see of the Mac, stops and starts
it, and always uninstalls it again; about 3 to 10 minutes. `CYBERTRON_LIVE_PARENT` and
`CYBERTRON_LIVE_PORT` choose another folder and port. `CYBERTRON_OLLAMA_URL` is a test hook for
the Mac-side Ollama checks only; the link always goes to the Mac's `127.0.0.1:11434`.
