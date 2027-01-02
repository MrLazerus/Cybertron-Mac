# CYBERTRON

Self-hosted AI programs that each own a live Linux desktop.

Cybertron runs entirely on your own machine. A Mac or a Windows PC shows the interface; one
Ubuntu 24.04 virtual machine holds everything else (on a Mac a private Lima VM that the launcher
creates; on Windows WSL2, Hyper-V, VMware, VirtualBox or Parallels; or any Ubuntu 24.04 machine you
already have). You create programs, each one powered by the AI model you choose and each one a
separate Linux account with its own XFCE desktop, browser and terminal. You watch each program's
desktop live, take control of it when a human is needed, chat with your programs, feed them
markdown "brain" files, and point them at any OpenAI-compatible LLM endpoint or at the
Anthropic API.

No cloud service, no account, no build step: Python 3.12 from Ubuntu's own packages and a
vanilla-JS web UI.

## Screenshots

Captured from a running grid (Ubuntu 24.04 VM, two programs, a local Ollama model).

**A program at work: chat and tool calls on the left, its live desktop on the right**

![Chat with a live desktop](docs/screenshots/01-program-chat-live-desktop.png)

**Take control: your mouse and keyboard drive the desktop, the program's screen tools pause**

![Take control](docs/screenshots/08-take-control.png)

**Grid view: every desktop at once**

![Grid view](docs/screenshots/02-grid-view.png)

**Brain: markdown files that shape each program**

![Brain editor](docs/screenshots/03-brain-editor.png)

**Talk to text: hold Ctrl+Space and speak; the words land in the message box**

![Talk to text](docs/screenshots/13-talk-to-text.png)

| | |
|---|---|
| ![New program wizard](docs/screenshots/09-new-program.png) New program wizard | ![LLM providers](docs/screenshots/10-global-settings.png) LLM providers |
| ![Resources](docs/screenshots/04-resources.png) Resources, secrets and MCP servers | ![Routines](docs/screenshots/05-routines.png) Scheduled routines |
| ![Files](docs/screenshots/06-files.png) Files | ![Program settings](docs/screenshots/07-program-settings.png) Program settings |
| ![Shared resources](docs/screenshots/11-shared-resources.png) Shared resources (Settings) | ![Speech to text settings](docs/screenshots/12-speech-settings.png) Speech to text (Settings) |

## Architecture

```
 Windows host                         Ubuntu 24.04 VM  ("THE GRID")
┌──────────────────────┐   HTTP/WS   ┌───────────────────────────────────────────────────────────┐
│ Cybertron app window │────────────▶│ cybertron.service   user "cybertron"   port 7717          │
│ (Edge/Chrome --app)  │   :7717     │  control server: web UI, API, SSE, agent loop, scheduler  │
│                      │             │  SQLite /var/lib/cybertron/grid.db  + brain files         │
│ Start-Cybertron.ps1  │             │  holds the LLM API keys ──────────────▶ LLM endpoint      │
│  keeps the VM alive  │             │        │ sudo gridctl (root helper, validated arguments)  │
└──────────────────────┘             │        ▼                                                  │
                                     │  per program  "program-<slug>"  (own Linux user and home) │
                                     │ ┌───────────────────────────────────────────────────────┐ │
                                     │ │ cybertron-desktop@<slug>   Xtigervnc :N + XFCE        │ │
                                     │ │    └ /run/cybertron/<slug>/vnc.sock  ◀─ live view     │ │
                                     │ │ cybertron-programd@<slug>  tool daemon (shell, files, │ │
                                     │ │    └ /run/cybertron/<slug>/programd.sock              │ │
                                     │ │                            browser, GUI)              │ │
                                     │ │ Chrome/Chromium  (DevTools port 9300+N, loopback)     │ │
                                     │ └───────────────────────────────────────────────────────┘ │
                                     │  nft table "inet cybertron": programs cannot reach the    │
                                     │  server, each other's browser ports, or (optionally) the  │
                                     │  internet; port 7717 only answers this PC (no login)      │
                                     └───────────────────────────────────────────────────────────┘
```

- The **agent loop runs in the control server**, not in the program's account. The program has a shell,
  so anything in its account is readable by it; the LLM API key therefore never leaves the server.
- The **program daemon** (`programd`) only executes tools (shell, files, browser over CDP,
  mouse/keyboard) as the program's user.
- The **live desktop** is the program's real X display. The browser connects to
  `/api/programs/<id>/vnc` (a WebSocket that only the UI's own origin may open) and the server relays
  to the program's VNC unix socket. There is no VNC TCP port.
- **There is no login.** The UI opens straight into the grid. The PC it runs on is protected by
  your own sign-in; what protects Cybertron is that its port only answers that PC (see
  [Security model](#security-model-and-its-limits)).
- **gridctl** is the only code that runs as root. The server reaches it through one sudoers rule.

On a Mac the picture is the same with the Mac in the place of the Windows host: the VM is a
private [Lima](https://lima-vm.io) VM, and the UI port is forwarded to the Mac's `127.0.0.1` and
nowhere else (see [`mac/README.md`](mac/README.md)).

Repository layout: `server/` control server, `programd/` tool daemon, `common/` shared constants and
tool schemas, `web/` UI, `vm/` provisioning + root helper + systemd units, `windows/` installer and
launcher, `mac/` macOS launcher, `scripts/` dev helpers, `tests/`. [`SPEC.md`](SPEC.md) is the interface contract.

## Install

Pick the one for the computer you sit at. All three end with the same grid; the differences are
only in how the Ubuntu VM is made and how the UI window is opened.

### macOS (Apple silicon)

Requirements: macOS 13 or newer (tested on macOS 26 with Lima 2.3.0), an Apple silicon Mac, about 8 GB of free
disk, 16 GB of memory or more for more than one or two programs at a time, and
[Lima](https://lima-vm.io) 2.3 or newer (`brew install lima`; without it the installer downloads
the pinned Lima release and checks its checksum - it never runs Homebrew for you). Intel Macs are
best effort and untested.

1. Put this folder anywhere, for example `~/Cybertron`.
2. Open **Terminal** in that folder and run:

   ```bash
   bash mac/cybertron install
   ```

   Run it with `bash` exactly like this: it also works when the folder came from a zip that a
   browser downloaded (macOS does not let you double-click such a script). It creates the grid VM
   (`cybertron`, in its own Lima home under `~/.cybertron`; anything you run with Lima yourself is
   not touched), copies this folder into it, provisions it (5-15 minutes the first time) and adds
   **Cybertron.app** to `~/Applications`.
3. The UI opens at `http://127.0.0.1:7717/`, straight into the grid. Afterwards, open the app, or
   use `~/.cybertron/bin/cybertron start | stop | status | resources | local-llm | help`.

Closing the window does not stop the programs; `cybertron stop` does. `install --browser-profile
own` opens the UI in a browser profile of its own, which your extensions never see (it runs as a
second copy of the browser); the default is your normal profile. Everything about the Mac
launcher - what it changes on the Mac, its security model, resizing the VM, a local model with
Ollama, uninstalling - is in [`mac/README.md`](mac/README.md).

### Windows (WSL2)

Requirements: Windows 10 2004+ or Windows 11, virtualization enabled, about 6 GB of free disk,
8 GB RAM or more (each running program's desktop with its browser uses roughly 0.5-1 GB).

1. Put this folder on a local drive, for example `C:\Cybertron`.
2. Open **Windows PowerShell** in that folder and run:

   ```powershell
   powershell -ExecutionPolicy Bypass -File .\windows\Install-Cybertron.ps1
   ```

   It creates a dedicated WSL distribution called `Cybertron` (Ubuntu 24.04; an Ubuntu you already
   have is not touched), provisions it (5-15 minutes the
   first time) and creates a **Cybertron** shortcut on the Desktop and in the Start menu.
   If WSL itself was never installed, the script tells you the one command that needs an
   administrator PowerShell and a reboot.
3. The Cybertron window opens, straight into the grid. There is nothing to type: no password, no
   setup token, on the first run or later. (A password login still exists as an opt-in for people
   who open the UI to a network: `--auth password`, see the security section.)

Using a "real" VM instead (Hyper-V, VMware, VirtualBox, Parallels), or installing by hand:
see [`windows/README.md`](windows/README.md).

### Linux (any Ubuntu 24.04 machine or VM)

On any Ubuntu 24.04 machine the whole Linux side is:

```bash
sudo bash vm/provision.sh        # idempotent; prints the URL and who can reach it
```

Run over ssh, it lets the machine you are connecting from open the UI (and nothing else); run at
the VM's console, the VM's private subnets. `--allow-from <ip[,ip/cidr...]>` sets the list
explicitly. `--bind 127.0.0.1` keeps the UI on the machine itself (what WSL and the Mac launcher
use). The options are listed at the top of `vm/provision.sh`.

## Connecting an LLM

**SETTINGS → LLM providers → add.** Any endpoint that speaks the OpenAI Chat Completions API
with streaming and tool calls works, and so does the Anthropic Messages API (Claude models).
Which of the two a provider speaks is its **protocol**: `openai` (the default) or `anthropic`.
Press **TEST** after saving: it checks a plain reply and a tool call.

The form starts from a preset. **Cloud** presets only need an API key pasted: **DeepSeek**,
**Claude**, **OpenAI**. **Your own** presets need the address of your server: **Corporate** and
**Local**. A preset fills in the protocol, sensible limits and, except for Local, a base URL;
everything stays editable. On a Mac or Windows (WSL) grid the Local preset first shows the one
command that sets up Ollama on that computer (the guides below); fill in the form yourself only
for a model server on another machine, or, on a grid with the password login, with the values the
command prints.

**LIST MODELS** saves the form and asks the endpoint what it offers, so it also works before a model is chosen. A provider added that way has no model yet (it is stored as
`choose-a-model`, shown as "no model"): pick one and press **Save**, otherwise programs that use
the provider's default model stop with "No model is chosen for this provider yet". On a provider
that already has a model, LIST MODELS with an empty model field leaves the stored model alone.

| Provider | Base URL | Model (example) | Notes |
|---|---|---|---|
| DeepSeek | `https://api.deepseek.com/v1` | `deepseek-chat` or `deepseek-reasoner` | API key from the DeepSeek console. Reasoning text is shown as a collapsible "thinking" block. |
| Corporate: an OpenAI-compatible server or gateway in your network (vLLM, TGI, LiteLLM, ...) | `https://llm.example.internal/v1` | whatever the server lists | Use **LIST MODELS**. Extra headers and a "verify TLS" switch are available for internal gateways with private certificates. The model must support tool/function calling. |
| Local: Ollama on the Mac or Windows PC the grid runs on | filled in by the guided setup | chosen by the guided setup | Run the one command the preset shows; see the guides below. |
| Local: Ollama, LM Studio, vLLM on another machine | `http://<address>:11434/v1` (Ollama's port) | one that **LIST MODELS** shows | No API key. The server must listen on the network. Pick a model with tool support. |
| OpenAI | `https://api.openai.com/v1` | whatever **LIST MODELS** shows | Protocol `openai`. Models that want `max_completion_tokens` instead of `max_tokens`, or accept only their default temperature, are detected from the first refusal and handled from then on. |
| Claude (Anthropic) | `https://api.anthropic.com` | e.g. `claude-opus-5-5`, `claude-fable-5-2`, `claude-sonnet-5-5`, `claude-haiku-5-5` | Protocol `anthropic`. API key from the Claude Console. `/v1` at the end of the URL is accepted too. Tick **vision**; set the context size to the model's window (1 000 000 for the models named here). |

A program uses its provider's model. **Model override** (in the new program wizard and in the
program's settings) picks another one for that program only: a list of what the provider offers,
or **Other…** for a name of your own. A name the provider does not list gets a warning and one
question when you save it; it is not refused, because some gateways accept unlisted names.
**Test this program's model** in the program's settings checks a reply and a tool call with the
provider and model that program really uses, and writes nothing to its chat.

Notes for the `anthropic` protocol:

- **Max output tokens** is always sent (the API requires it) and includes the model's thinking.
  8192 is fine for everyday work; raise it if replies or large file writes are cut off.
- **Temperature** is not sent: the current API version refuses it on every model (the same goes
  for `temperature`, `top_p` and `top_k` in the extra body, which are left out too). To use it
  with an older model, add the header `anthropic-version: 2023-06-01` to the provider; it is then
  sent limited to 0–1, the range that API accepts.
- **Extra body** is merged into the Messages request as it is. Fields of the OpenAI dialect
  (`reasoning_effort`, `max_completion_tokens`, ...) left over from a provider that was switched
  to this protocol are refused by the API ("Extra inputs are not permitted"): remove them.
- **Context tokens** must not be higher than the model's real window. If a reply stops because the
  window is full, the grid condenses the conversation and says so; it does not help to raise max
  output tokens in that case.
- **Thinking**: current Claude models think on their own, but return no thinking text unless
  asked. To see it in the "thinking" block, put
  `{"thinking": {"type": "adaptive", "display": "summarized"}}` into the provider's *extra body*.
  `{"output_config": {"effort": "low"}}` (or `medium`, `high`, `xhigh`, `max`) sets how hard the
  model works. Cybertron shows thinking but does not send it back to the model on later steps.
- **Prompt caching** of the system prompt and tool list is on (cheaper, faster steps within a
  run). `{"cache_control": false}` in the extra body turns it off.
- Gateways that speak the Anthropic API (LiteLLM, a company proxy) work the same way: their URL
  as base URL, and custom headers if they want `Authorization: Bearer ...` instead of `x-api-key`.

Reaching an LLM server that runs **on the Windows host** from inside the VM (for the Mac, see
the next sections): `localhost` inside
the VM is the VM itself. For Ollama on a WSL installation, the guide below does all of it. By
hand (or for a VM): use the Windows machine's address as the VM sees it, make the LLM server
listen beyond `127.0.0.1` (for Ollama: set `OLLAMA_HOST=0.0.0.0`) and allow **only the VM's
address** through the Windows firewall, so the model server is not open to your whole network.

### A local model on your Windows PC (guided)

```powershell
powershell -ExecutionPolicy Bypass -File .\windows\Setup-LocalLLM.ps1 -DryRun   # look and recommend only
powershell -ExecutionPolicy Bypass -File .\windows\Setup-LocalLLM.ps1           # do it, asking before each change
```

(`Install-Cybertron.ps1 -LocalLLM` starts the same guide after the installation.) It goes from
the hardware check to a tested provider:

1. **Hardware.** Graphics card and its own memory, system memory, free disk space.
2. **Recommendation** from `windows/local-llm-models.json`: one to three Ollama models that fit
   the card *together with their context window*, all of them able to call tools (programs cannot
   work without tool calls). The table says when it was last checked against the Ollama library.
   Be realistic: below about 8 GB of GPU memory the guide says plainly that local models are too
   slow or unreliable for agent work and recommends a cloud or company provider; even a 24 GB
   card does not match the large cloud models on long tasks. You can continue anyway.
3. **Ollama.** Uses the one you have, or offers `winget install --id Ollama.Ollama -e --source winget`.
4. **Model.** `ollama pull`, then a small alias model `cybertron-<name>` that only sets the
   context window (Ollama's OpenAI-compatible API cannot set it per request; without this every
   model runs with a few thousand tokens and "forgets" mid-task).
5. **Reachability, without opening Ollama to your network.** The Cybertron distribution reaches
   the PC under the fixed name `windows-host.cybertron.internal`. With WSL's default (NAT)
   networking Ollama has to listen beyond `127.0.0.1` (`OLLAMA_HOST=0.0.0.0`), so the guide first
   adds three Windows firewall rules - allow port 11434 from the WSL virtual network only, block it
   from every other address and on every other address of the PC, IPv6 included - and only then
   changes Ollama. That step needs administrator rights once (one UAC question), and the guide
   refuses if Windows Defender Firewall is off. Other WSL distributions can reach Ollama too;
   Cybertron's programs cannot (its own firewall rejects their connections to port 11434). With
   mirrored WSL networking nothing has to be opened at all.
6. **Provider and proof.** The provider "Local (Ollama on this PC)" is created through the API
   (never twice) and tested with the same TEST as in the UI: a reply and a tool call, made from
   inside the distribution. With the password login switched on, the guide asks for no password:
   it prints the three values to paste into **SETTINGS → LLM providers → Local**.

Undo everything the guide changed with `Setup-LocalLLM.ps1 -Remove` (Ollama and the downloaded
models stay; it prints the commands to remove those). Details, the list of what is changed on
the PC, and what is not automated for VM installations: [`windows/README.md`](windows/README.md#local-llm-ollama-on-this-pc).

### A local model on your Mac (guided)

```bash
~/.cybertron/bin/cybertron local-llm --dry-run    # look and recommend only
~/.cybertron/bin/cybertron local-llm              # do it, asking before each change
```

(The installation offers the same guide at its end when the Mac can run a useful model;
`install --local-llm` starts it without asking, `--no-local-llm` does not offer it.) Apple
silicon shares one memory between macOS, the grid VM and the model, so the guide works out what
is left: the smaller of 70 % of the memory and the memory minus the grid VM's ceiling minus 6 GB
for macOS (a 64 GB Mac with a 16 GB VM: about 42 GB). It recommends models for that budget from
`mac/local-llm-models.json`, uses the [Ollama](https://ollama.com) you have (it never installs it:
`brew install --cask ollama` or the download from ollama.com), prefers a suitable model you have
already downloaded, downloads one only after you say yes, makes the same `cybertron-<name>` alias
with the context window as on Windows, and creates and tests the provider "Local (Ollama on this Mac)" through the grid (never twice).

When that test passes, the guide makes sure your programs can use the model. The new provider
becomes the default if it is the only one or the current default does not work; a working default
is replaced only after a yes. Programs whose provider does not work, or whose Model override
their provider does not list, are shown with the reason and switched only after a yes. Then the
model is tested with each program that uses it, and you can send one real message. With `--yes`
a working default and your programs stay as they are; the guide prints what to change.

Ollama keeps listening on the Mac's `127.0.0.1` only; nothing about it is changed and nothing is
opened to your network. The VM reaches exactly that one port through a forward on Lima's own ssh
connection (VM `127.0.0.1:11434` to Mac `127.0.0.1:11434`), and the VM's firewall keeps the
programs' accounts away from it. `cybertron start` re-makes the link, also while Ollama is not
running, so that inside the VM the port always belongs to the link and never to a program;
`cybertron status` says "linked" or "linked, Ollama is not running". While Ollama is closed, a
program's model request fails with "Cannot reach the model endpoint … Server disconnected": start
the Ollama app. `cybertron local-llm --remove` undoes it (Ollama and downloaded models stay). Details:
[`mac/README.md`](mac/README.md#a-local-model-ollama-on-the-mac).

Set the provider's **context size** honestly: Cybertron compacts old conversation turns when the
history passes 75 % of it. Tick **vision** only for models that accept images; screenshots are
then sent to the model, otherwise the program works from text snapshots of the page.

### Giving a program pictures

In the chat, attach images with the picture button next to the text box, paste one from the
clipboard, or drop files onto the chat. Thumbnails appear above the text box (each with a remove
button); Send posts your text and the pictures together, and a message may be pictures only.
Limits: PNG, JPEG, GIF and WebP (checked by the file's content, not its name; SVG is refused), up
to 8 per message, 10 MB each. With an Anthropic provider that has vision on the limit is 7.2 MB
(7,500,000 bytes, which is 10 MB once encoded for the Claude API) and 8000x8000 px per picture;
Cybertron has no image library and cannot shrink a picture for you, so a larger one is refused
with that explanation. A file that is cut off or damaged is refused too.

Pictures may take up to a quarter of the model's context window. When the pictures of one
message need more (four large photos on a model with 64,000 tokens, for example), the model gets
the first ones that fit, the chat tells you so when you send, and the program can still open the
rest from its inbox one at a time. If the model's API refuses a request because of a new
picture, that picture is left out from then on and a notice says so; the conversation goes on.

Every attached picture is also saved in the program's inbox (`~/.cybertron/inbox/chat-...png`) and
the program is told the paths, so its tools and scripts can use the files. If the desktop is not
running the message still goes through and a notice says the files were not saved.

- **Vision on**: the model sees the pictures. To save context only the most recent ones are sent
  with each request (up to 8, and never more than a quarter of the context size); older ones
  stay in the chat and in the inbox, and the program can look again with its `image_view` tool.
  (Settings > Storage can remove old pictures from the chat. The copies in the inbox stay.)
- **Vision off**: the chat shows a warning before you send. The model is told how many pictures
  there are, where they are saved, and that it cannot see them.

`image_view` also lets a program look at any image file on its own computer: a download, a chart it
drew, a photo you uploaded through the Files tab.

### Talk to text

In a program's view, hold **Ctrl+Space** (or hold the microphone button next to SEND) and talk;
let go and what you said is put into the message box at the cursor. It is never sent by itself:
read it, fix it if needed, press Enter. While you talk a pulsing *Listening…* line sits above the
box (with the words as they are recognised, for the browser engine). A press shorter than a
quarter of a second does nothing; switching window, tab or view while talking stops and keeps
what was heard; one hold lasts at most 2 minutes.

Choose the engine in **Settings → Speech to text** (it applies to every browser of the grid):

- **Browser** (default): the browser's own speech recognition. Chrome sends the audio to Google,
  Edge to Microsoft, Safari to Apple, for transcription. Firefox has none; there the button is greyed out.
- **Model provider**: the browser records, the grid sends the recording to one of your
  OpenAI-compatible providers (`/audio/transcriptions`, model `whisper-1` by default; Claude
  providers have no such API) and returns the text. The API key never reaches the browser, and
  the grid does not keep the audio. A provider without that endpoint answers "This provider does
  not offer speech to text".

**Language** is optional (`en-US`, `de`, ...); empty means the browser's language or automatic
detection. The browser asks once for the microphone. It only gives it to pages opened at
`http://127.0.0.1` / `localhost` or over HTTPS; on any other plain-HTTP address the microphone
button says so. On a Mac, Ctrl+Space is often the system shortcut "Select the previous input
source": turn it off in System Settings → Keyboard → Keyboard Shortcuts → Input Sources, or the
browser never sees the keys.

## Creating a program

**+ NEW PROGRAM** → name, role, colour, provider, optional starting identity → create. The server
allocates a display, `gridctl` creates the Linux user `program-<slug>` and starts its desktop; the
live view appears on the right after a few seconds. Then just type in the chat.

- **Approval mode** `auto` lets the program act freely; `ask` makes every state-changing tool call
  (shell, file writes, changes to its own memory, clicks, typing) wait for APPROVE / DENY /
  ALWAYS ALLOW.
- **Internet access** (on by default) can be switched off in the wizard already, so the program's
  desktop never starts with a way out. It can be changed later on the program's **RESOURCES** tab.
- Sending a message while the program is working **steers** it at its next step. **STOP** cancels the
  current run, **PAUSE** holds the program, **KILL** (top right) stops every program and refuses new runs.
- The window titled **PROGRAM TERMINAL** on each desktop is a live transcript of every shell command
  the program runs.
- **Order of the programs**: drag a program in the sidebar list to another place (a glowing line
  shows where it lands), or focus it and press **Alt+Up** / **Alt+Down**. The order is saved on
  the server and used everywhere, the Grid view included; new programs go last. Reordering is
  off while the search box filters the list.
- **Picture of a program**: the program's **SETTINGS** tab → Identity → **UPLOAD PICTURE**. Any
  photo works: the browser crops the centre square and stores it at 128×128 px. It replaces the
  two letters in the sidebar, the chat, the Grid view and the approvals, inside the same
  coloured frame; **REMOVE** brings the letters back. The server keeps it in its database
  (PNG, JPEG or WebP, at most 200 KB and 512×512 px) and deletes it with the program; the
  program itself never sees it.
- **Routines** run a prompt on a schedule (`every 30m`, or cron such as `0 9 * * 1-5`).
- **Resources** tell a program about systems it may use (URLs, shares, hosts) and can carry secret
  environment variables that are exported into the program's shell. The program can read those values, unless you switch on
  **Keep the secrets from the program**: see [Secrets](#secrets).

### MCP servers

A resource of kind **MCP server** connects a program to a [Model Context Protocol](https://modelcontextprotocol.io)
server; its tools appear to the program as extra functions named `mcp__<server>__<tool>`.

- **HTTP server**: choose transport *HTTP*, enter the URL (for example `https://mcp.example.com/mcp`)
  and, if the server wants a token, a header such as `Authorization` = `Bearer …`. **TEST CONNECTION**
  saves the list and connects: the server's tools are listed and each can be switched off (save
  again to keep the switches). The control server makes
  the connection, so the header values never reach the program's desktop, the model or the logs, and
  they are never shown again (leave a value empty to keep it; after changing the address to
  another host they must be entered again).
- **Command server**: choose transport *Command* and give the command and its arguments one per
  line, exactly as you would type them without a shell, e.g. `npx` with `-y` and
  `@modelcontextprotocol/server-filesystem` and `/home/program-scout/projects`. It runs inside the
  VM as the program's own Linux user, with the program's permissions and network policy, at most 8 per
  program. What the command needs (`node`, `uvx`, …) must be installed for that user. Variables
  entered here are given to this process only.
- **Shared resources** (Settings, next to Shared brain; the same editor) apply to the programs they
  are shared with and show read-only under *Shared* in those programs' Resources tab. To test a
  shared command server, pick the program to run it as (only programs it is shared with are
  offered). They work like this: an MCP server added there is available to those programs, notes and
  locations appear in their prompts, and secret variables are exported into their shells (a
  program's own resource wins when both define the same name).
- **Shared with.** Every shared resource and every shared brain file is shared with *All
  programs* by default (everything that existed before this setting keeps doing that). Its
  "Shared with" control lets you untick *All programs* and pick programs instead; the list shows
  the result compactly (*All programs*, *3 programs*, *No programs*). Programs created later
  receive *All programs* items only. This is enforced by the control server, not just hidden in
  the UI: a program outside the list does not get the item in its prompt, cannot open or search
  the file, is not offered the MCP server's tools and cannot call them (a change applies to its
  very next call, also mid-run), and its shell no longer gets the resource's secret variables
  (an env file that could not be rewritten is retried with the next change and after a restart
  of the control server, and a command server it was running is stopped even if it was started
  before such a restart).
  Deleting a program removes it from every list. What a program already read before it was
  removed stays in that conversation.

Security notes: an MCP server is third-party code and text. Tool descriptions and results are
treated as untrusted content, but a server you add can still mislead a program or receive whatever
the program passes to it, so add only servers you trust. In approval mode `ask` every MCP tool call
waits for approval (ALWAYS ALLOW is per tool of one server: it ends when that resource is
renamed or removed, or when another server takes over its name). KILL, STOP and PAUSE cancel
running MCP calls and stop command servers.

- **Tool definitions are pinned.** The first time a server's tools are listed, Cybertron remembers
  each tool's name, title, description and argument schema. If the server later describes a tool
  differently, that tool is marked **Definition changed** on the Resources tab, its ALWAYS ALLOW
  is removed from every program, and no program gets it until you read the new description and
  argument schema and click **ACCEPT** (both are in the audit log). A tool the server did not list
  before is marked **New tool** and waits for you the same way, so renaming a tool does not get
  around the check. If the definition changes again while you are reading it, ACCEPT is refused
  and you are shown the newer one. Changing the server's address, headers, command or variables
  keeps what you accepted: whatever the server lists next is compared with it. This stops a
  server you approved from quietly turning a harmless tool into a different one.

- **A local HTTP server must hold its port.** The control server sends the configured headers
  to whoever answers at the URL. On the VM any program can listen on a free port of 1024 or above
  (the firewall cannot tell who owns a listening socket), so for a URL such as
  `http://127.0.0.1:8098/mcp` a program could take the port while your server is down and would be
  handed the headers at the next run or TEST CONNECTION. Run such a server as a service that
  starts before the programs and stays up, or give it a port below 1024. The editor warns about
  such addresses.
- **HTTP MCP servers work for programs with Internet off.** They are contacted by the control
  server, not from the program's desktop, so the program's firewall is not involved: a program with Internet
  off is still offered the tools of its own and of every shared HTTP MCP server and can pass
  data to them as tool arguments. Do not share an external MCP server if one of your programs must
  stay offline; use per-program MCP resources for the others instead. (Command servers do follow
  the program's network policy.)
- **Command servers are per program.** A shared command server runs once per program, as that program's
  user, and each program is offered only what its own instance lists; one program cannot change the
  tools another program sees. Variables given to a command server can be read by that program; they are
  masked (`***`) in tool results and error messages, like header values.
- A server whose tool list cannot be read is left out of the run and tried again after a pause
  (1 minute, growing to 5); TEST CONNECTION tries at once and, for a command server, always
  starts a fresh process. A command server that stops answering is stopped and started again at
  the next use. Tool schemas a model provider would refuse (for example `anyOf` at the top
  level) are replaced by "any arguments" and marked in the tool list.

Supported: protocol revision 2025-11-25 (and 2025-06-18, 2025-03-26,
2024-11-05 servers) over Streamable HTTP and stdio; the old HTTP+SSE transport, OAuth sign-in,
sampling and MCP resources/prompts are not supported. To try it without a real server:
`python3 scripts/mock_mcp.py --http --port 8098` and add `http://127.0.0.1:8098/mcp`.

## Brain files

A program's long-term context is a set of markdown files (tab **BRAIN**): drag and drop `.md` files or
edit them in place.

- `IDENTITY.md` - who the program is and how it should work. Always first.
- `MEMORY.md` - written by the program itself (`memory_write`); what it wants to remember.
- Anything else you add: procedures, glossaries, project notes.
- **ALWAYS** files are put into the system prompt in full on every run (budget 48 000 characters;
  what does not fit is demoted for that run). **REFERENCE** files are only listed, and the program
  opens them on demand.
- **Shared brain** (Settings) applies to every program, or only to the programs chosen under *Shared
  with* (see Shared resources above; the same rule).

### Zip import and structure review

Drop a `.zip` (up to 50 MB, 2000 entries, 200 MB unpacked) into the brain step of the New Program
wizard or into the **BRAIN** tab. The grid reads it without unpacking it to disk: every `.md`,
`.markdown`, `.mdown` or `.txt` file inside becomes a **REFERENCE** brain file named after its
path (`guides/deploy/rollback.md` becomes `guides - deploy - rollback.md`). Nothing you already
have is replaced: a clashing name gets a number, and an `IDENTITY.md` or `MEMORY.md` from the
archive arrives as `Imported IDENTITY.md` / `Imported MEMORY.md`. Everything else (images, PDFs,
oversized or non-UTF-8 files, symlinks, hidden files) is listed as skipped with the reason.
Encrypted archives are refused.

For a program (not the shared brain) the original archive is also placed in its home as
`~/brain-import/<name>.zip`, so it can unpack and inspect the parts that did not become brain
files.

With **Review brain structure on first start** ticked in the wizard (the default), the program's
first run, as soon as its desktop is up, is a read-only audit of its brain: it reads every file,
unpacks the archives, checks for one topic per file, clear titles, duplicated or contradicting
instructions, files that are too large for **ALWAYS**, secrets that belong in Resources, and so
on. It writes `~/brain-review/REPORT.md`, puts proposed restructured files in
`~/brain-review/proposed/`, and ends with a summary in chat. It never changes the brain itself;
you apply what you agree with. **Review structure** in the BRAIN tab runs the same audit at any
time.

## Code tab

The **CODE** tab of a program is a place for real coding work: the files of a project on the left, the file you are reading or what was
changed in it in the middle, and a conversation with a coding agent on the right. It works in the style of
[OpenCode](https://opencode.ai), but it is part of Cybertron: there is nothing to install or to sign in to.

**Turning it on.** The coding agent is off until you turn on **Heavy coding** in the program's **SETTINGS** tab. The i button next to the switch says
what it means, and a dialog asks you to confirm. While it is off, you can still browse, read and edit the files in the CODE tab.

When you add the ready-made **Software Engineering** team, Cybertron turns Heavy coding on for the roles that write, test, review or build code: Coder,
QA Tester, Code Reviewer, Security Reviewer and Release Engineer. The page that makes the team says so. Teams you added before get it at the next start.
Nothing runs until you start a session, and what you choose with the switch afterwards stays.

**Editing files yourself.** Click a file to open it in the editor: line numbers, find (Ctrl/Cmd+F), undo, colours for common languages, save with
Ctrl/Cmd+S. If the agent changed the file meanwhile, you are told and choose whose text stays. You are warned before you leave with unsaved
changes. Tab indents; to leave the editor with the keyboard, press Escape and then Tab. Files over 512 KB, files that are not UTF-8 text and files with mixed
line ends can only be read.

Press **New session**, choose a project folder in the program's home and a model, and say what should be done. The agent
reads and searches the code, changes files, runs builds and tests, and shows each step. You can write more while it works.
**Plan** mode only looks and proposes; **Build** mode does it. Earlier sessions stay in the list behind the session's name.

- **Models**: it uses the models from Settings, LLM providers. The model needs a context size of at least 64,000 tokens. If it has less, the
  tab says so and lists those that have enough. If Cybertron does not know the size, it asks you. A new provider has the value 64,000
  until you enter the real one, so that counts as not known.
- **Approvals**: inside the sandbox the program's approval mode counts. Anything that leaves Cybertron (pushing, publishing, downloading and
  installing packages, any other use of the network) shows a card every time, with the program, the model and the reason.
- **What always asks**: reading saved keys and logins (`~/.ssh`, `~/.aws`, `~/.netrc`, `~/.cybertron` and the like), commands that change files outside the
  project folder, and changes to files that other tools run later (`.bashrc`, git hooks, `~/bin`, ..). Such a card shows the whole text, and
  characters that cannot be seen are written out.
- **Rules**: under **Rules** you can allow, forbid or ask for single commands and files. A rule can forbid what leaves Cybertron, but not allow it.
  With a rule that forbids or asks, a command line that Cybertron cannot read for certain asks you. A command that names a file with such a rule asks you too.
- **Rules for all programs**: what you wrote under Settings, **Rules** counts for the coding agent too: files, commands, websites, hours, costs and tokens. Such a rule
  can stop a step or ask you, each time and without "Always allow". It never makes anything looser. You answer these cards in the browser; on a paired phone you can only deny them.
- **Instructions**: a file `AGENTS.md` in the project folder is read at the start of each run, for example to say how the tests are run.

Commands that you were not asked about run without any network, not even to the program itself. So tests that open a port need your approval. They can
write only in the project folder, a temporary folder and a cache of their own, and cannot read saved keys and logins. If the project folder is the whole home folder,
every command asks. Tools that talk to a helper process of their own, such as Gradle, or that use shared memory, such as Python's `multiprocessing`, may need your approval too. Commands are not given the keys of the program's resources, and without network they cannot read them. An approved command runs once with network access, without the start files
of the shell, without `~/bin`, and without the hooks, aliases and helpers of a git repository. If files that run later have changed, the next card for the network lists them,
and the addresses that changed git settings name. If more of them change before the command runs, you are asked again. Nothing that a command without network has started keeps running after it.

**What this does not catch**

- An approved command with network access runs what is in the project: `npm install` or `make` can start a script that the agent wrote before. Look at the
  changes before you approve. It could also read the keys of the program's resources from their file. For a key that only Cybertron should use,
  keep it from the program: see [Secrets](#secrets).
- A program can open files without naming them. A rule about a file does not stop `make test` from reading it.
- Keys of resources are taken out of what the agent sees: it says "[secret NAME hidden]" there. Not when they are shorter than 8 characters (16 for a key that only Cybertron uses), or changed into a form that Cybertron does not recognise.
- With an extremely large home folder (about two million files) no command gets network access, because not everything can be checked.
  The same goes for a folder in it that the program itself cannot read, and for a git settings file that git cannot read. The message names it.
- If a command could not be ended completely, no command gets network access until you stop the program's desktop and start it again.
- After a restart of the program's desktop, changes from before the restart to files that run later are not reported. If it restarted while a command
  was running, the next card for the network tells you that Cybertron lost track.

## Take control

The desktop pane is view-only until you press **TAKE CONTROL**. From then on your mouse and
keyboard drive the program's desktop and the program's screen tools are refused (shell and file tools
keep working), so you can sign in to a site, solve a CAPTCHA or fix something by hand. **HAND
BACK** returns control; the program is told a human used the desktop and re-inspects it. A program can
also ask for this itself ("request human"). Fullscreen gives the desktop the whole window.

**Pasting from your computer.** While you have control, **Ctrl+V** (**Cmd+V** on a Mac) with the
desktop focused pastes your own clipboard there: text (up to 400,000 bytes) or a screenshot / image
(PNG, JPEG, GIF or WebP, up to 10 MB). The **Paste** button only places it on the desktop's
clipboard; press Ctrl+V in the desktop afterwards (Ctrl+Shift+V in its terminal). Where the
browser does not let the page read your clipboard, the button opens a dialog to paste, type, drop or
choose. After you copy something *inside* the desktop with Ctrl+C, or fill its clipboard with the
Paste button, Ctrl+V pastes that until you leave the browser window; the bar above the desktop says so
while it lasts. After a copy from a menu inside the desktop, paste from the menu too. On a Mac, use
**Ctrl+C and Ctrl+V** for copying and pasting inside the desktop (it is a Linux desktop: Cmd+C does not
copy there), and Cmd+V for what you copied on the Mac. Every pasted
image is also saved in the program's `~/.cybertron/inbox`, for apps that take no pasted images; those
files stay until you or the program delete them.

Logins you perform stay in that program's browser profile (`~/.cybertron/chrome-profile`).

## Power features

All of these are in **Settings**. Nothing here needs a terminal, and every switch has an **i** button that says what it does, what it changes and how to undo it. Only the flight recorder and the automatic snapshots are on from the start.

**Flight recorder.** Shows for every run each model call, tool, file change and approval, with the time and the cost. Replay walks through a run step by step; it only shows, and never does anything again. It keeps 30 days and 200 MB (both can be changed). Type in what your models cost under *Prices* to see dollars. Passwords and keys that Cybertron knows are hidden; a password that you typed into a chat as an ordinary word cannot be recognized.

**Log forwarding.** Sends the events to a log collector such as Splunk or Elastic, as syslog (RFC 5424) over TLS. Choose which kinds go out. Message contents stay here unless you switch them on. While the collector is away, events wait on disk. *Test* sends one event and says how it went.

**Snapshots.** Before risky steps Cybertron keeps the files of a program as they are. Under a program's *Snapshots* you can see what going back would change, and go back with one click. The state before that is kept too, so going back can itself be undone. If a program has made so many files that they cannot be kept, you can still go back without that. Snapshots cover the home folder of the program. They do not cover what a program with sudo changed elsewhere, or anything it did on the internet.

**Rules.** Write a rule in your own words, such as "Never delete anything outside Projects" or "Ask me before anything costs over $5". Before you save it you see exactly what will be enforced. A rule that cannot be turned into an exact check is marked *Guidance only*: programs are told about it, but nothing stops them. Try a rule with *Test*. An AI can look at risky actions too, but only to ask you more often, never less.

**Model scorecards.** Short tests of your own models, with answers that can be checked, such as whether code gives the right result. Each model has a tab with its scores, speed, memory use and history. When two models are too close to call, it says so. Tests run while no program works. With a paid provider they cost tokens; you see how many first.

**Triggers.** Let work start at a time, or when a file, an email, new code or a web form arrives. A trigger is off until you switch it on, and has a limit per hour and per day. In work that a trigger started, every step that could reach something outside waits for your approval, even in a program that otherwise does not ask. What arrived stays in the program's conversation, so give work from strangers (mail, web forms) to a program of its own.

**Machines.** Another computer with Cybertron can do jobs for this one, for example a PC with a big graphics card. Make a pairing link here, paste it there under *This computer as a worker*, compare the two numbers and confirm. Every job needs your yes. The main computer must be reachable in your network on port 7718. On a Mac, and on Windows with WSL, Cybertron runs in a virtual machine that only this computer reaches, so there it can be the worker but not the main one.

**Phones.** The side of Cybertron that a phone app will use for alerts, approve, deny and stop. The apps come later.

**Role suggestions.** A program looks back at what went wrong and suggests changes to its own instructions. You see each change before you accept it, and can take it back. Nothing changes by itself.

What these features do not protect against is in [SPEC.md](SPEC.md), section 13.

## Security model and its limits

What Cybertron enforces:

- **One Linux account per program.** Homes are `0750`; a program cannot read another program's files or the
  server's data directory. Each program has its own private `/tmp` (so files you want to hand to a program
  go into its home, not into `/tmp`).
- **A program only runs inside its two systemd units** (`cybertron-desktop@<slug>`, `cybertron-programd@<slug>`).
  There is no login session and no `systemd --user` manager for program accounts, cron and `at` are
  denied (`/etc/cron.deny`), lingering and every other polkit action are refused for the group
  `cybertron-programs`. Inside the units a program does not see other accounts' processes
  (`ProtectProc=invisible`). **Stopping a desktop ends every process of that account**, wherever
  it was started.
- **Browser sandbox stays on.** On Ubuntu 24.04 Chromium only gets its sandbox through an AppArmor
  profile, which `provision.sh` installs (`/etc/apparmor.d/cybertron-chromium`). If the sandbox
  cannot start, the program's browser does not start either; running it with `--no-sandbox` is an
  explicit operator decision (`provision.sh --allow-no-sandbox`, undo by deleting
  `/etc/cybertron/allow-no-sandbox`).
- **Keys stay in the server.** LLM API keys live in the server's SQLite database
  (`/var/lib/cybertron`, mode `0750`, owner `cybertron`), encrypted. Programs never receive them. See [Secrets](#secrets).
- **No exposed desktops.** VNC is a unix socket per program (`0660`, group `cybertron`) and each X
  display requires that program's X authority cookie.
- **No login - the network is the lock** (`CYBERTRON_AUTH=none`, the default). The UI asks for
  nothing; it is as protected as the PC it runs on, which you already sign in to. What Cybertron
  enforces instead is *who can connect to port 7717 at all*:
  - **WSL:** the server listens on `127.0.0.1` inside the distribution (`CYBERTRON_BIND`). Windows
    reaches it through WSL's localhost forwarding; no other machine can.
  - **Mac (Lima):** the same: `127.0.0.1` inside the VM, and Lima forwards that one port to the
    Mac's `127.0.0.1` - not to the network, not to IPv6.
  - **Any other VM:** the server listens on `0.0.0.0`, and everything except the VM itself and the
    addresses in `CYBERTRON_ALLOW_FROM` (`/etc/cybertron/cybertron.env`, comma separated IPs/CIDRs)
    is dropped - twice: by the firewall (`nft` table `inet cybertron`, chain `input`, rebuilt by
    `gridctl firewall-sync` and checked every minute) and again by the server itself, so a
    flushed ruleset does not open the UI. The list is written once, when Cybertron is first
    installed: the address the installer's ssh connection came from (your Windows PC), or, when
    provisioned at the console, the VM's directly connected private subnets. Re-provisioning
    never changes it; only `--allow-from` does. IPv6 is loopback-only unless you list addresses.
    `sudo /opt/cybertron/vm/gridctl access` shows the policy in force, and so does
    Settings > About in the UI.
  - **Programs stay locked out** of the port by their own firewall rule, wherever the server listens.
- **Web pages cannot drive the UI.** With no login, these checks are the only thing between a
  page open in your browser (including one served by a program) and the grid, and they apply to every
  request: the server only answers to its own host names (IP addresses, `localhost`, the machine
  name; `CYBERTRON_ALLOWED_HOSTS` adds more - this is what stops DNS rebinding); every `/api`
  request whose `Origin` is not the UI's own address is refused, as is anything the browser
  itself marks as coming from another site (`Sec-Fetch-Site`); the live-desktop WebSocket must
  carry the UI's own `Origin`; every state-changing request must carry the `X-Cybertron: 1`
  header, which a foreign page cannot add.
- **Firewall** (`nft list table inet cybertron`): programs cannot connect to the control server port
  (on any address of the VM, nor to that port number anywhere else),
  a browser DevTools port is reachable only by its own program, and programs with internet access switched
  off can only reach loopback.
- **Programs cannot reach your home or office network.** Every private, link-local, shared
  (CGNAT) and multicast address range (`10/8`, `172.16/12`, `192.168/16`, `100.64/10`,
  `169.254/16`, `224/4`, `240/4`, `fc00::/7`, `fe80::/10`, `ff00::/8`, and NAT64 addresses that
  lead to them) is refused to program accounts (chain `program_lan`), and so is every network the VM is
  attached to directly. That last part matters where the VM shares your home network's IPv6
  (WSL mirrored networking, a bridged VM): there the router and the NAS have public IPv6
  addresses. So a program cannot probe your router, printer, NAS or the cloud metadata
  address. The internet, the VM's own addresses and the DNS server the VM uses stay reachable.
  To let one program reach one device, add it on that program's **RESOURCES** tab under
  **Local network access**: an address, a network or `address:port` (`192.168.1.20:631` allows
  only that port), at most 16 entries. Entries must be private, link-local or similar addresses;
  a device on a directly attached public IPv6 network is reached through its private IPv4 address
  instead. Each change is audited. The control server itself is not
  limited, so model servers and HTTP MCP servers on your network keep working.
  Changes reach running desktops at once; nothing needs restarting.
- **The local model port is checked before use.** Before every request to a model server on
  the VM's loopback (`127.0.0.1:11434` and any other port), the server looks up who is
  listening there and refuses to send anything if it is a program account. (systemd's
  `SocketBindDeny=` would do nothing here: Ubuntu 24.04's systemd is built without BPF support.)
  Program accounts cannot log in over
  ssh (`DenyGroups cybertron-programs`). That rule is never removed to get an installation through: when the
  machine's ssh server does not accept its configuration, `provision.sh` stops and says so, before it has changed
  anything. `sudo sshd -t` shows what is wrong. If you install an ssh server on the machine later, run `provision.sh`
  once more, so that it gets the rule. For those programs DNS is closed too, including the system resolver's
  own API (systemd-resolved over D-Bus and its varlink socket), which would otherwise look names
  up on the program's behalf.
- **Fail closed.** A desktop does not start unless that program's rules are present in the live
  ruleset, and a program is not created when they cannot be loaded. A restart of `nftables.service`
  reloads the table; a watchdog timer (`cybertron-firewall-check.timer`, every minute) reloads it
  if anything else flushed it.
- **One audited root entry point.** The server is unprivileged; `gridctl` validates every
  argument and never evaluates config files. Tool calls, approvals and control changes are in the
  audit log.

What it does **not** protect against - read this before giving a program real credentials:

- **Whoever can reach the UI owns the programs.** There is no password in front of it. That means
  **any local process and any user account on the Windows PC** (through `localhost` in WSL mode,
  from the PC's address in VM mode - including other WSL distributions, which share Cybertron's
  network stack), **and every machine or address listed in `CYBERTRON_ALLOW_FROM`**, has full
  control: it can read every chat and file, drive every desktop, read the secrets you gave the
  programs, and run commands as any program. Malware on the PC needs no further step. A whole subnet in
  the list (the default when provisioning at the VM's console) means every device on that
  network. The traffic is plain HTTP and addresses can be spoofed on a hostile LAN: keep the VM
  on a host-only/NAT network. If that is not the trust you want, **turn the password back on**:

  ```bash
  sudo bash /opt/cybertron/vm/provision.sh --skip-packages --auth password
  ```

  This sets `CYBERTRON_AUTH=password` and `CYBERTRON_SESSION_KEY=required` and prints the **setup
  token** (`/etc/cybertron/setup-token`) with which the admin password is chosen in the browser on
  the next visit. Sessions are then an HttpOnly/SameSite=Strict cookie plus a session key kept in
  the browser's storage for exactly this address and port. `CYBERTRON_ALLOW_FROM` keeps applying
  if it is set; remove the line (and run `sudo /opt/cybertron/vm/gridctl firewall-sync && sudo
  systemctl restart cybertron`) to open a password-protected UI to a whole LAN. `--auth none`
  switches back.
- **What you paste into a desktop, its program can read.** Programs are untrusted: do not paste a password or
  a screenshot you would not give to that program. Pasted images also stay in its inbox until deleted.
- **The firewall is the only thing between a program and the UI.** A program is a local process: it
  connects over loopback like you do, and the server cannot tell the two apart. What keeps programs
  out is the nft rule on their user ids, nothing else.
  If root or another tool flushes the nft ruleset (`nft flush ruleset`, a firewall manager, a
  program with `allow sudo`), every program can drive the whole grid until the watchdog reloads the
  table (within a minute). For other machines the server's own check of the client address
  stays in force meanwhile; for programs it does not. If programs must stay locked out even then, use
  `--auth password`.
- **Do not forward the UI port on the host.** A port forward on the PC (VirtualBox/VMware NAT
  port forwarding, `netsh interface portproxy`, an ssh `-R`/`-L` listener, a reverse proxy) that
  a program can reach hands the program's connection back to Cybertron with the PC's own, allowed address.
  The firewall stops programs from connecting to the UI port *number* on any address, which covers
  a forward on the same port; a forward listening on a **different** port cannot be recognised.
  Reach the VM by its own address instead, or use `--auth password` behind a forward or proxy.
- **A program is untrusted code with a shell.** Whatever it can reach (the internet, your LAN,
  the secrets you put in its Resources, sites you signed in to on its desktop) it can use or leak,
  including under the influence of a web page it reads (prompt injection). Use `ask` mode and
  dedicated low-privilege accounts for anything that matters.
- **`allow sudo` is root on the VM.** A program with sudo can read the server's database (API keys),
  rewrite the firewall and reach other programs. Treat it as "this program owns the VM".
- **The VM is the trust boundary, not the program account.** Programs share a kernel; a local privilege
  escalation in Ubuntu breaks the separation between programs. Do not put anything in the VM that no
  program may ever see.
- **WSL2 is a thinner wall than a real VM.** By default a WSL distribution can start Windows
  apps as you ("interop": `powershell.exe`, or `wsl.exe -u root` straight back in as root) and
  mounts your Windows drives readable *and writable* (`/mnt/c`). `provision.sh` therefore writes
  `[interop] enabled=false`, `appendWindowsPath=false` and `[automount] enabled=false` to
  `/etc/wsl.conf`, and hides WSLg (`/mnt/wslg`, the X/Wayland server that draws on your Windows
  desktop) from the programs. It also switches off the Windows GPU for this distribution
  (`[gpu] enabled=false`, `[automount] ldconfig=false`). If you installed something in it yourself that
  needs the GPU, run `provision.sh --skip-packages --wsl-keep-gpu`; programs still get none.
  **This applies after the distribution restarts** (`wsl --terminate
  <distro>` or `wsl --shutdown`; the Windows installer does it for you); until then program desktops
  refuse to start. `--wsl-keep-windows-drives` (Windows installer: `-KeepWindowsDrives`) keeps the Windows access - for every program. A program
  with `allow sudo` can undo all of it. For a machine that only runs Cybertron in WSL, also set
  `guiApplications=false` under `[wsl2]` in `%USERPROFILE%\.wslconfig`. A normal VM
  (Hyper-V/VMware/VirtualBox) isolates better.
- **Loopback services of other programs.** The firewall cannot tell who owns a listening socket: if
  program A starts a web server on `127.0.0.1:3000`, program B can connect to it.
- **An allowed local address is open to that program on every protocol you allowed.** An entry
  without a port opens every port of that device (or network); one with a port opens it for both
  TCP and UDP. A program with `allow sudo` can rewrite the firewall and reach the whole LAN.
- **Internet "off" does not cover HTTP MCP servers.** They are reached through the control
  server (see MCP servers above), so a program with Internet off can still use them.
- **Internet "off" is network-level only.** It blocks sockets, not ideas: such a program still talks
  to the LLM through the server (its messages and tool results go to your LLM provider), can use
  services on loopback, including ones another program runs, and can be given `allow sudo`, which
  removes every limit.
- **Display names are not private.** Another program cannot read or draw on a desktop (X authority
  cookie, private `/tmp`), but X also uses a machine-wide socket *name* per display. A program that
  grabs the name of another program's display keeps that desktop from starting; Cybertron detects this
  at the next start of the victim, kills every process of the offending program and logs it
  (`journalctl -u 'cybertron-desktop@*' | grep SECURITY`).
- **Plain HTTP.** The UI is served without TLS on port 7717. Never expose it to the internet,
  with or without the password. To bind differently: `sudo bash /opt/cybertron/vm/provision.sh
  --skip-packages --bind <address>`.

### Secrets

API keys of providers, secret variables of resources and headers of MCP servers are encrypted in the database. There is nothing to
set up: an existing installation is changed over at the first start after the upgrade. **Settings > Stored secrets** shows how they are kept.

- **Where the key is.** In the keystore of your computer: the macOS Keychain, or a file that Windows protects for your user (DPAPI).
  The launcher hands it over each time it starts Cybertron; in the VM it is in memory only. On a Linux machine or in a VM that is reached over ssh, `systemd-creds`
  keeps it. Its own key is on the same disk, so there it protects a copied database, not a copied disk.
- **Start Cybertron with its launcher.** When only the VM was started, or the Mac's keychain is locked (for example after a login over ssh), the secrets
  stay *locked*: programs cannot reach their model until Cybertron has been opened on the computer. Nothing is lost, and nothing is overwritten.
- **Backups.** A copy of the database has no readable secrets in it, and neither has the copy that an upgrade keeps, once that upgrade has ended. On another computer
  Cybertron says which secrets have to be entered again.
- **Using a secret without seeing it.** For a resource with a web address, a program can ask Cybertron to send the request (`secret_http_request`). The secret goes only
  to that address, not to where it redirects. With *Keep the secrets from the program* this is the only way. Without it the program can still read the variables, and for
  ssh, databases, file shares and command line tools it has to.
- **In chats and logs** the value of a stored secret is replaced by `[secret NAME hidden]` (in logs by `[secret hidden]`). Not replaced are values of fewer than 8
  characters and ones that look like a word, a path, a web address or a user name. Passwords and keys inside a web address are replaced too. Give a variable a name that says what it is: `NAS_PASSWORD=correcthorse` is
  replaced, `NAS=correcthorse` is not. A program that has a value can also disguise it. Treat this as a safety net.

What can still read them: a program with *allow sudo* and anyone who is root in the VM, and every process of your own user on the Mac or PC.

### Program teams

Programs can work together: a manager hands out tasks, colleagues ask each other questions, and you
see and can stop all of it. Press **Teams** at the top of the window.

1. **Organisation:** add units such as Marketing or Support ("Add starter units" makes the usual ones),
   and put programs in them. Before a change is saved, you see which links it opens and closes.
2. **Switch on "Messages between programs"** on the same page. It is off until you do. The dialog lists
   who will be able to write to whom, and the ways in which programs can reach each other whatever the
   rules say: ports on the machine, shared temporary places, and background jobs that outlive Kill.
3. **Who can talk** has every open link and your own rules. You can cut a link there, confirm a link
   between programs with different access, and check what a program may send to another one, and why.
4. **Messages** shows everything programs have written to each other, as plain text, and "Stop chain"
   ends a piece of work with everything that belongs to it.
5. **Needs you** collects what waits for you: questions from managers, programs whose messages are on
   hold, links that closed because a setting changed, and limits that are reached.

**Ready-made teams.** "Add a team" shows 15 teams in four groups, from Software Engineering to Customer
Support, each in a Small and a Large version. Pick one, read what each role is told, try it with a test
drive that creates and sends nothing, and choose the models. Cybertron says in plain words when a model may
be too small for a role; you can go on all the same. Creating the team makes one program per role and puts
them in a unit whose lead gives out the work.

- **You can change every role's instructions,** before or after, and go back to the default. An upgrade
  never overwrites your version; it only tells you that there is a newer default.
- **The programs ask you before something can leave Cybertron:** commands, clicks and typing while they have
  network access, and MCP tools always. They cannot be set to act on their own. If you change one to "ask
  before every change", you can always allow single tools there. The cards are a strong brake, not a wall:
  what you approve can do more than its text says, a program without cards can pass on what it is told, and
  a web address can carry information once you always allow opening pages.
- **The team can only work together after you switch on messages** (step 2). Programs have no shared folder,
  so they send each other their work as text.

What to expect:

- **Nothing is allowed until you allow it.** A question from another program starts a run that can look
  things up, but not change anything. No program can approve something for another one, or for you.
- **A program gives tasks only to those that report to it,** or where a rule of yours says so. Whoever
  gets a task works with its own tools and access, never with those of the sender, and still asks you
  for everything it has to ask you for. A manager sees one word about each of its reports, such as
  "working" or "paused", and not what they do.
- **A manager can put a matter on your list.** Your answer goes to that program alone, as a new run, and
  is never taken as the answer to something else it has asked you. If a question from another program
  led to the matter, the run with your answer can still only look things up, unless you allow it to act.
  Matters that questions led to have a limit of their own, so they cannot crowd out those about work.
- **Cutting a link stops the work that came over it,** with everything that was passed on for it, unless
  you have written in that run yourself. The matters on your list for that work close, and so do those
  for a request that has expired. If you had already answered one, you are told that your answer was not
  delivered.
- **Two programs with different access need your confirmation** before they can exchange messages, and
  again when the access of one changes or its provider moves, for example from a local model to one in
  the cloud. Another model at the same provider does not count as a difference.
- **There are limits** for hops, messages, runs and model calls, so that programs cannot keep each other
  busy. STOP, RESET and the kill switch also stop what other programs have asked for, and after a
  restart nothing goes on until you release it.

What the rules will not do, whatever you set up:

- **They cover what programs do through Cybertron, not every way between them.** Programs can still
  reach each other through a port on loopback, shared folders such as `/var/tmp`, the internet, a
  device on your network, or an MCP server or account that both use. A program with `allow sudo` can
  bypass everything.
- **Cutting a link stops messages, also when another program passes them on.** So do a rule that forbids
  something and a difference in access that you have not confirmed. None of them stops what you pass on
  yourself. Two programs that merely have no link can still hear of each other through a third.
- **A program can be asked for what it knows,** and can quote its files and its conversation with you in
  the answer. Secrets from its resources are held back where they appear word for word, not otherwise.
  Models can be talked into things; rules limit what follows from that, no more.
- **An older version of Cybertron ignores units, rules and messages** and keeps them for the next
  upgrade. When an upgrade from the web fails, the data from before it comes back, and with it the
  units, rules and messages of that moment: what came after it is lost, like all other data
  ([Updating](#updating)).

### Use GPU

Programs can train and measure models on the GPU of the computer that Cybertron runs on. This is off until you turn it on under
**Settings > Use GPU**, which first shows what would be installed, and it says there when your computer cannot do it. Then you choose which
programs may ask. What to know:

- **You are asked every time.** Every job, every dataset and every result that is copied needs your yes, also for a program
  that works without approvals otherwise. "Always allow" does not exist here, and routines cannot ask.
- **Hours for a unit.** Under **Teams > Organisation > Edit > GPU hours**, or under **Settings > Use GPU**, you can give a
  unit of your teams GPU hours for 7 days. Its manager can then
  ask for jobs for the unit, also when the work reached it as a task from another program that you had started. A unit has no hours
  until you give it some, and you are still asked about every job.
- **Not together with sudo.** A program with `allow sudo` could use the connection without asking. So Use GPU goes off before such a
  program starts, and cannot be turned on while one runs.
- **Off and "Stop all jobs now" work at any time,** and the kill switch ends GPU jobs as well. Running and waiting jobs end, also when
  you only turn Use GPU off; the last save of a running job is kept as a result. To stop for a while and go on later, use
  **Pause GPU jobs**. When you turn it off at the computer itself, it does not come back on by itself. If the GPU part of your computer does not answer
  at that moment, it is told again at the next contact, and no new job starts before that.
- **Programs never see the GPU itself.** Only an approved job uses it, outside the programs' machine. Programs also cannot open any
  other device, so tools that need one (FUSE mounts, VPN tunnels, KVM) do not work in a program. The installer's last lines say
  under "GPU and devices" whether this could be confirmed on your computer. Desktops that were running during the upgrade that
  brought this keep their old `/dev` until you restart them. A program with `allow sudo` can undo it.
- **After an upgrade it comes back on by itself,** if it was on before and the test of your computer passes. Jobs you had approved
  go on. If the upgrade would install something new for it, it stays off, and Settings asks you first.
- **What is in a dataset can end up in the model.** Cybertron refuses a dataset that contains a secret of the program word for
  word. It does not recognize other private things. A model that you add to Ollama can be used by everybody who uses that Ollama.

**Windows (Preview).** This version cannot turn Use GPU on under Windows yet: the lists of what it
would install are empty, and the code has not been run on a Windows PC with an NVIDIA card. It is
made for NVIDIA cards with 16 GB of memory or more. AMD Radeon RX 7000 / 9000 (Preview) and Intel
Arc (Experimental) are seen, but cannot train. Details:
[`windows/README.md`](windows/README.md#use-gpu-preview). An upgrade in Settings does not replace the
Windows part of Cybertron, which Use GPU needs: after one, run the Windows installer of the new
version once. Settings says so when the two do not fit.

**Linux and Docker.** Not available on this device yet.

### On a Mac

What the Mac launcher adds (details in [`mac/README.md`](mac/README.md#security-model)):

- **The VM sees nothing of the Mac.** No shared folders of any kind, no ssh agent or keys, no
  proxy settings, no Rosetta; the Mac user's full name is not copied into the VM. The VM cannot
  reach services on the Mac's `127.0.0.1` (Lima's `hostLoopback` is off), with one exception that
  you switch on yourself: after `cybertron local-llm`, Ollama's port. Programs are kept from that
  port by the VM's firewall; a program with `allow sudo` is root in the VM and can reach Ollama
  (and pull or delete models), not anything else on the Mac's loopback.
- **Programs cannot reach your LAN** (see the firewall above), including services on the Mac
  that listen on all addresses (file sharing, AirPlay receiver, an Ollama you set to `0.0.0.0`),
  unless you allow an address under **Local network access**. The VM itself (the control server,
  and a program with `allow sudo`) can still reach them, like any VM behind NAT.
- **Every local process and every user account on the Mac** can open `http://127.0.0.1:7717/`
  and so has full control of the grid while there is no login. On a Mac with more than one user
  account the installer says so; `bash mac/cybertron install --auth password` turns the login on.
- **The part of Cybertron outside the VM** is upgraded as well when you upgrade a Mac from Settings. Your Mac checks the signature
  itself before it uses the new files. While you have locked Use GPU and it is off, this does not happen; run `bash mac/cybertron
  upgrade` from a current folder instead. On Windows, run the installer again.
- **Port squatting.** The UI forward and the local-model link exist only while the server and the
  link hold their ports inside the VM. If the server is down, a program could listen on its port
  and be shown on the Mac as a fake UI; WSL has the same exposure for the UI. The local-model
  link is made at every `cybertron start`, whether Ollama runs or not, so it holds
  `127.0.0.1:11434` inside the VM from a few seconds after the start on. A program that takes the
  port before that is named by `cybertron status`, the link is refused, and the control server
  does not send model requests to a loopback port that a program's account listens on.

## Updating

- **Updating a grid in place**: run the installer of the same build again (Mac launcher, Windows
  installer, or `sudo bash vm/provision.sh` in the VM). It keeps your programs, their desktops and
  data. Every grid carries a small record, `/etc/cybertron/layout`, that updates check before they
  change anything.
- **Do not change the grid by hand while an upgrade is running.** Almost nothing stops you, and the
  upgrade does not notice: your change can be overwritten, or the grid can end up with a mix of old and
  new settings. (Only an upgrade from the web makes `provision.sh` and changes of programs refuse.)
  This means everything outside the UI: a second run of an installer or of
  `provision.sh` (also for one setting, like `--auth password`), edits to
  `/etc/cybertron/cybertron.env`, `gridctl` commands, and your own scripts or cron jobs that write
  below `/var/lib/cybertron` (the database and the brain files). Wait until the upgrade has
  finished, then make the change.
- **What is installed**: `cat /opt/cybertron/VERSION.json` in the VM shows the version, the commit
  it was made from (`unknown` when that could not be told, `-dirty` when files of a git checkout had
  been changed; in a downloaded ZIP changes are not noticed) and the time of the installation.
- **Older versions are refused.** An update from a folder that is older than the installed version
  stops before the grid is changed, because the older version may not understand the database and
  settings of the newer one. The same version can always be installed again. To go back anyway:
  `bash mac/cybertron upgrade --allow-downgrade`, `Install-Cybertron.ps1 -AllowDowngrade`, or
  `sudo bash vm/provision.sh --allow-downgrade`. The check is part of the folder you install from:
  a folder from before it existed (without `vm/COMMIT`) is installed without a question.
- **Private files in the Cybertron folder**: the installers copy the folder into the grid, where every
  program can read it. From a git checkout they leave out what git ignores (`.gitignore`, or
  `.git/info/exclude` for your copy alone). Any other folder, such as an unpacked ZIP, is copied whole
  except for `.env` files, databases and logs, so keep nothing private in it. The same happens, with a
  warning, when git is not installed or refuses to read the checkout.
- **Releases are signed**, from v0.2.0 on. A release on GitHub has a `manifest.json` with a signature and
  the SHA-256 of the tarball. The public key is in `vm/release-signers`, and its fingerprint is
  `SHA256:XEpSLUmPj7NugY0r8onCKLl6u4ws/bpmcYMkWCnWupg`. To check a release by hand, download its files
  into one folder and run this there. `<folder>` is a Cybertron folder you already have and trust, not the
  one you are checking:

  ```bash
  ssh-keygen -Y verify -f <folder>/vm/release-signers -I release@cybertron -n cybertron-release \
    -s manifest.json.sig < manifest.json
  shasum -a 256 cybertron-*.tar.gz
  ```

  The first command must say `Good "cybertron-release" signature` and show that fingerprint. The second must
  print the `sha256` in `manifest.json`. Also look at `repo` and `version` there, which must be the ones you
  wanted, and at `expires_at`, which must not have passed: an old release is still correctly signed. If your
  folder is from before v0.2.0, it has no `vm/release-signers`; take that file from this repository and
  compare the fingerprint. GitHub's own "Source code" downloads are not signed.
- **Upgrades from the page are off** until you switch them on in **Settings > Updates**, "Upgrades from this page".
  Switching them off is one click. Without a login, everybody who can open the UI can switch them on and start one,
  but only to the newest signed release. An installation from before this switch gets it with its next upgrade.
  - To lock them, so that the page has no switch, run this in the VM: `sudo /opt/cybertron/vm/gridctl feature-lock
    web-updates on` (`off` unlocks). Somebody who can use the page can still give a program sudo, and a program with
    sudo can remove the lock; `sudo /opt/cybertron/vm/gridctl feature-lock sudo on` closes that too. A program that
    had sudo before you locked it may have left something behind. Going back to an older version ignores the lock.
  They work on Ubuntu 24.04 only and need about 2.5 GB of free disk space.
- **Settings > Updates** shows what is installed and looks for a new version when you press the button; Cybertron
  never looks by itself. You see the release notes, and once upgrades from the web are on, a button to install it.
  - Before it starts you are asked once more. If programs are working, choose whether to wait for them (at most two
    hours; you can cancel) or to stop them. From then on no new work starts, and routines are skipped. The kill
    switch ends the work of all programs, so an upgrade that waits for them starts then.
  - If Cybertron's data file holds much empty space, that is given back first, so the backup is smaller. This takes
    up to 3 minutes, and the upgrade starts afterwards in any case. It can be switched off in Settings > Storage.
  - While the upgrade works, nothing can be changed in the UI; only the kill switch can be switched on. The page
    loses its connection when the server restarts, and then goes on by itself. Afterwards, reload it.
  - In the VM the same is `sudo /opt/cybertron/vm/gridctl update-apply vX.Y.Z`, and `journalctl -u cybertron-update -f`
    to watch it. That does not wait for programs: their work is interrupted when the server restarts.
  - If a check did not work, the page says why in plain words. The technical reason is in the server log
    (`journalctl -u cybertron`).
  - If the page says that a version has to be installed by hand, get the new Cybertron folder and update in place as
    described above.
- **When such an upgrade fails, the old version comes back by itself**, also after a power cut in the middle.
  **Your data then is as it was just before the upgrade, and everything after that is lost.** That is not much,
  because the UI refuses changes during that time: new logins, and the chats of programs that were still working when
  the upgrade was started in the VM. Two things are kept: a kill switch that was switched on stays
  on, and a session that was ended stays ended. Brain files, uploads and the programs' own files are not put back.
  The newer database is kept in `/var/lib/cybertron/update/replaced` until the next upgrade. How it went is in
  Settings > Updates, with more under "Technical details" there, and in `/var/lib/cybertron-update/status.json`.
  Everything is in `update.log` next to it (readable by root). After an upgrade that worked there is no way back from
  the UI; see "Older versions are refused".
- **When the page says that the upgrade was interrupted**, nobody is working on it any more, and nothing can be changed
  until it is finished or undone. Restart the machine with the grid, or run the command on the page
  (`sudo systemctl start cybertron-update-recover.service` in the VM). Cybertron then does one or the other by itself.
- **The release keys a grid trusts** are set when the updater is installed, and after that only an upgrade from the
  web changes them. Installing by hand never does: it tells you when the folder has other keys. To take those over,
  compare the fingerprint it shows with the one published here, and then run this in the VM:
  `sudo bash /opt/cybertron/vm/provision.sh --skip-packages --replace-release-key SHA256:...`. The same is needed
  once when a grid has only been upgraded by hand for a long time and says that a release needs a newer updater.

## Operating it

**Settings > Storage** shows how much space each program uses: history and tool details, pictures, and its home
folder. Everything there is done on the page:

- **Clean up…** removes the details of old tool steps, old pictures from tools, and old pictures you attached. You
  choose how old, see what would go, and are asked before anything is removed. Conversations and brain files are never
  removed. What was removed cannot be brought back, except that an upgrade that fails puts back the data from just
  before it.
- **Give back empty space now** makes Cybertron's data file smaller after something was deleted. On a grid from before
  this page existed, press it once: the first time takes a few minutes, and nothing can be changed meanwhile. It needs
  free disk space of about twice the data that stays, and says so if there is too little. After that, Cybertron does it
  by itself in small steps while no program is working. There is a switch for that.
- **Limit stored tool details** keeps the details of tool steps of each program below a size you choose. It is off until you
  switch it on.

This makes room inside the grid. It does not by itself make the grid's disk file on your computer smaller.

| Task | Command (inside the VM) |
|---|---|
| Server log | `journalctl -u cybertron -f` |
| A program's desktop / tool daemon log | `journalctl -u cybertron-desktop@<slug> -u cybertron-programd@<slug> -f` |
| List programs and unit states | `sudo /opt/cybertron/vm/gridctl list` |
| Restart one desktop | `sudo /opt/cybertron/vm/gridctl desktop-restart <slug>` |
| Show the firewall | `sudo nft list table inet cybertron` |
| Reload the firewall and all program isolation rules | `sudo /opt/cybertron/vm/gridctl firewall-sync` |
| Update after changing the code | `sudo bash vm/provision.sh --skip-packages` - restarts the server and the tool daemons of running programs; desktops and browsers keep running. Add `--restart-programs` when provision.sh says the desktop units changed (it closes the programs' browsers). |
| Remove Cybertron from the VM | `sudo bash /opt/cybertron/vm/provision.sh --uninstall` (programs, their homes and the server data are deleted). Are there accounts named `bot-<name>`? Then read [this](#troubleshooting) first. |
| Who can reach the UI | `sudo /opt/cybertron/vm/gridctl access` (and `grep -E 'AUTH|BIND|ALLOW_FROM' /etc/cybertron/cybertron.env`) |
| Let another address in / change the list | `sudo bash /opt/cybertron/vm/provision.sh --skip-packages --allow-from <ip[,ip/cidr...]>` - or edit `CYBERTRON_ALLOW_FROM` in `/etc/cybertron/cybertron.env`, then `sudo /opt/cybertron/vm/gridctl firewall-sync && sudo systemctl restart cybertron` |
| Turn the password login on / off | `sudo bash /opt/cybertron/vm/provision.sh --skip-packages --auth password` / `--auth none` |
| Lost admin password (password mode only) | stop the server, `sudo sqlite3 /var/lib/cybertron/grid.db "DELETE FROM settings WHERE key='admin_pw'"`, start it, set up again with the setup token |

On a Mac (from Terminal, `~/.cybertron/bin/cybertron ...`): `status`, `stop`, `start`,
`restart` (also hands the VM's memory back to macOS), `resources` (show or change CPUs, memory
and disk), `logs --server -f`, `shell` (a shell inside the VM, where the commands in this table
work), `upgrade` (from the updated Cybertron folder), `uninstall`. See
[`mac/README.md`](mac/README.md#commands).

On Windows: `Start-Cybertron.ps1 -Stop` shuts the WSL distribution down. `Install-Cybertron.ps1
-AllowFrom auto` (ssh mode) lets this PC in again after its address changed.

Development without a VM (macOS/Linux): `make test` runs the unit tests (`make test-mac-live`,
opt-in, installs and removes a real throw-away grid on an Apple silicon Mac), `make run-fake` starts
the server with simulated desktops against the mock LLM (no login; `make run-fake AUTH=password`
for the password mode). `scripts/dev-parallels.sh user@vm`
syncs the repository to a VM over ssh and re-provisions it.

## Troubleshooting

**The Cybertron window says it cannot connect / the launcher times out.**
In the VM: `systemctl status cybertron` and `journalctl -u cybertron -n 50`. Under WSL, check that
systemd is running (`wsl -d Cybertron -u root systemctl is-system-running`; use the distribution name from `wsl -l -v` if yours differs); if not, run
`wsl --update`, `wsl --shutdown`, and start Cybertron again. Re-running the installer is always safe.

**The desktop pane stays on "starting" or shows a stopped desktop.**
`journalctl -u cybertron-desktop@<slug> -n 80`. Typical causes:
- *"programs could reach the computer's devices"*: a GPU could be opened from inside the program, so it was stopped. Run
  `sudo bash /opt/cybertron/vm/provision.sh --skip-packages`, then `sudo /opt/cybertron/vm/gridctl devices`.
- *Xtigervnc refuses an option* (different TigerVNC build): the one invocation is in
  `/opt/cybertron/vm/session/desktop-session.sh`; the TCP-listener flags can be replaced without
  editing it by writing them to `/etc/cybertron/xvnc-tcp-flags` (for example `-localhost`).
- *`gridctl session-prep` fails* (it runs as root before every start and is the safety gate;
  its message is in `systemctl status cybertron-desktop@<slug>`):
  - "firewall rules ... refusing to start": `sudo /opt/cybertron/vm/gridctl firewall-sync` shows
    why the rules do not load (the kernel must support nftables: `sudo nft list ruleset`).
  - "Windows interop is enabled" / "Windows drive mounted" (WSL): restart the distribution once
    from Windows, `wsl --terminate <distro>` or `wsl --shutdown`, then start Cybertron again.
  - "X display :N is in use by ...": something other than a Cybertron program occupies that display number.
- *Status `226/NAMESPACE`*: the program's private `/tmp` directory is missing;
  `sudo /opt/cybertron/vm/gridctl firewall-sync` recreates it.
- The unit hit its restart limit: `sudo /opt/cybertron/vm/gridctl desktop-restart <slug>`.

**The program says the browser will not start.**
`cat /etc/cybertron/browser` must name an existing binary; try it by hand on the program's desktop
(TAKE CONTROL → the browser icon). On arm64 the browser is Chromium from `ppa:xtradeb/apps`;
on amd64 it is Google Chrome. Re-run `sudo bash vm/provision.sh` if the download failed.
"No usable sandbox": the AppArmor profile is missing or was refused; `sudo bash
/opt/cybertron/vm/provision.sh --skip-packages` installs it and tests the sandbox (look for
"browser sandbox: ok"), `sudo dmesg | grep -i apparmor` shows denials. Only if the sandbox cannot
be made to work on your kernel: `--allow-no-sandbox`.

**Provider TEST fails.**
The error text is the endpoint's own answer. Check the base URL ends in `/v1` (protocol
`openai`; for `anthropic` it is just `https://api.anthropic.com`), that the protocol matches the
endpoint, the model name exists (LIST MODELS), and that the VM can reach the host
(inside the VM: `curl -v <base_url>/models` for protocol `openai`, `curl -v <base_url>/v1/models`
for `anthropic`, e.g. `https://api.anthropic.com/v1/models`; any HTTP answer, even 401 without a
key, means the host is reachable). "tools_ok: false" means the model answered but did not produce a tool call: pick a model
with function-calling support.

**Provider TEST passes, but a program says the model was not found.**
The program has a **Model override** that its provider does not have; the message in the chat names
both. Open the program's settings, set Model override to "Provider's model", save, and press
**Test this program's model**. On a Mac, running `~/.cybertron/bin/cybertron local-llm` again keeps
the model that is set up (press Enter), finds such programs and offers to repair them.

**"The host name ... cannot be found."**
Either the provider's base URL names a machine that does not exist (correct it in **SETTINGS → LLM
providers**), or the grid has no network connection at the moment. For Ollama on the Mac or PC the grid runs on, use the guided setup instead of typing
an address.

**A program cannot reach the internet / can reach it although switched off.**
`grep INTERNET /etc/cybertron/programs/<slug>.conf` and `sudo nft list table inet cybertron`. If the
table is missing: `sudo systemctl restart cybertron-firewall` and read its log; the kernel must
support nftables (`nft list ruleset` must work). `gridctl program-status <slug>` reports
`"firewall": "missing"` while a program's rules are not live.

**The UI does not load from my PC (VM mode), but `curl http://127.0.0.1:7717/api/auth` works inside the VM.**
The VM only accepts the addresses in `CYBERTRON_ALLOW_FROM`, and your PC is not (or no longer) one
of them - typically after its address changed. `sudo /opt/cybertron/vm/gridctl access` shows the
list; the server log (`journalctl -u cybertron`) names the refused address. Fix it from Windows with
`Install-Cybertron.ps1 -AllowFrom auto`, or in the VM with `sudo bash /opt/cybertron/vm/provision.sh
--skip-packages --allow-from <address of the PC>`.

**WSL: the window stays empty / "did not answer".**
In WSL the server listens on `127.0.0.1` and relies on WSL's localhost forwarding. Make sure
`localhostForwarding=false` is not set in `%UserProfile%\.wslconfig` (then `wsl --shutdown`).

**WSL: programs stop when I close the window.**
WSL shuts idle distributions down. The launcher keeps one hidden `wsl.exe` process alive for this;
start Cybertron through the shortcut (or install with `-Autostart` to start it at sign-in).

**Mac: the app or `cybertron start` says the port is in use.**
Another app on the Mac listens on 7717; the message names it. Stop it, or move Cybertron:
`bash mac/cybertron install --port 7727` (from the Cybertron folder; the VM and its programs stay).

**Mac: the grid uses a lot of memory although the programs are idle.**
The VM's memory setting is a ceiling: the VM takes memory as programs need it and only gives it
back when it restarts. `~/.cybertron/bin/cybertron restart` hands it back; `cybertron resources`
shows the numbers and changes the ceiling. Settings > About in the UI shows memory, CPU load and
disk inside the VM.

**Mac: the local model stops answering after the Mac slept, or Ollama was quit.**
`~/.cybertron/bin/cybertron status` says whether the VM reaches Ollama ("linked, Ollama is not
running": start the Ollama app); `cybertron start` starts Ollama if needed and makes the link
again. `cybertron logs --server` shows the provider errors.

**Something is stuck after an experiment.**
Deleting a program in the UI removes its Linux user, home, desktop and firewall rules. Removing
Cybertron entirely under WSL: `powershell -ExecutionPolicy Bypass -File .\windows\Install-Cybertron.ps1
-Uninstall` removes Cybertron from the distribution, the launcher and the shortcuts; add
`-RemoveDistro` to delete the dedicated `Cybertron` distribution as well (a distribution the
installer did not create is never unregistered). In a VM: `sudo bash /opt/cybertron/vm/provision.sh
--uninstall`. On a Mac: `~/.cybertron/bin/cybertron uninstall` (`--keep-vm` keeps the programs
for a later install).

**There are accounts named `bot-<name>` on the machine.**
They are the programs of an installation from before the first published version. The current version cannot use them,
but there can be work in their homes that you want.
- **The old installation is still there:** do not remove it with `/opt/cybertron/vm/provision.sh`, nor with `-Uninstall` on
  Windows, before you have copied what you need from `/home/bot-<name>` (as root). Both run the old version's own
  uninstaller, and that one deletes these accounts with all their files. Run `sudo bash vm/provision.sh --uninstall` in the
  current Cybertron folder instead: it ends what they run, locks them, lists them at the end, and **keeps them with all
  their files**. Add `--remove-old-programs` to have them deleted as well.
- **They are left over after an uninstall:** copy what you need, and then delete each of them:
  `sudo userdel --remove bot-<name>`. Do not run `--uninstall` again for that when there is a new grid on the machine
  already: it always removes the whole grid.

## License

MIT. See [LICENSE](LICENSE). The Mac launcher uses [Lima](https://github.com/lima-vm/lima)
(Apache-2.0), which is installed by you or downloaded from its official releases; it is not
part of this repository.
