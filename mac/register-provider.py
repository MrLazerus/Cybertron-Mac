"""Registers, tests or removes the local-model provider, and checks that programs can use it.
Runs INSIDE the grid VM.

`cybertron local-llm` on the Mac pipes this file into `python3 -` in the VM (the Mac needs no
Python), so it talks to the control server on the VM's own loopback. Standard library only.

    python3 - register --port P --base-url URL --model NAME --context N --max-output N
                       --vision 0|1 [--id REMEMBERED] [--name NAME]
    python3 - test     --port P --id ID
    python3 - delete   --port P --base-url URL [--id REMEMBERED]
    python3 - default-check --port P --id ID       is another provider the default, does it work?
    python3 - default-set   --port P --id ID
    python3 - programs-check --port P --id ID [--broken ID] [--working ID]
                       programs that cannot work (PROGRAM): broken provider, or a model it lacks;
                       NOTE: the provider's own model is unlisted, which may still work
    python3 - programs-fix   --port P --id ID --programs 1,2    use provider ID, no override
    python3 - programs-using --port P --id ID      programs that use provider ID
    python3 - program-test   --port P --id PROGRAM
    python3 - program-say    --port P --id PROGRAM [--wait SECONDS]    one real chat message

register updates the remembered provider (while it still has URL), else one with URL and NAME,
else creates one. delete removes only the remembered provider, and only while it has URL.

Output: KEY=value lines on stdout; PROGRAM lines hold several values separated by tabs. Names and
texts from the grid are untrusted: printed on one line, without control characters. Exit codes:
0 ok, 1 error, 3 the grid needs a login (password mode: nothing can be done from here; the
launcher prints the values to paste instead), 4 the grid's server is too old for this.
"""

import argparse
import json
import sys
import time
import urllib.error
import urllib.request

NAME = "Local (Ollama on this Mac)"
MODEL_UNSET = "choose-a-model"       # what the server stores while no model was chosen
NO_MODEL = "has no model chosen"
SAY_TEXT = "Reply with the single word OK."
POLL_SECONDS = 2


class NeedsLogin(Exception):
    pass


class CallError(Exception):
    def __init__(self, message, status=0):
        super().__init__(message)
        self.status = status


def clean(value, limit=400):
    """Text from the grid for a terminal: one line, no control or invisible formatting characters."""
    text = "".join(c if c.isprintable() else " " for c in str(value or ""))
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 3] + "..."


def call(port, method, path, body=None, timeout=15):
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path), data=data, method=method)
    req.add_header("Accept", "application/json")
    req.add_header("X-Cybertron", "1")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    # no proxy: this is the VM's own loopback
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            text = resp.read().decode("utf-8", "replace")
            return resp.status, (json.loads(text) if text else {})
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            raise NeedsLogin()
        text = exc.read().decode("utf-8", "replace")
        try:
            detail = json.loads(text).get("error") or text
        except (ValueError, AttributeError):
            detail = text
        raise CallError("%s %s -> HTTP %d: %s" % (method, path, exc.code, clean(detail, 300)), exc.code)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise CallError("%s %s: %s" % (method, path, clean(exc, 300)))


def same_url(a, b):
    return (a or "").rstrip("/").lower() == (b or "").rstrip("/").lower()


def remembered_own(providers, remembered, base_url):
    """The provider this launcher made, by the id it remembered, and only while that provider
    still has our URL (the user may have pointed it somewhere else since)."""
    if not remembered:
        return None
    for provider in providers:
        if provider.get("id") == remembered:
            return provider if same_url(provider.get("base_url"), base_url) else None
    return None


def find_own(providers, remembered, base_url, name):
    """The provider made earlier: the remembered id when it still has our URL, else (the id was
    lost, e.g. after an uninstall that kept the VM) the first one with exactly our URL *and* our
    name. A provider the user made for the same URL under another name is never taken over."""
    own = remembered_own(providers, remembered, base_url)
    if own is not None:
        return own
    for provider in providers:
        if same_url(provider.get("base_url"), base_url) and provider.get("name") == name:
            return provider
    return None


def list_providers(port):
    _, data = call(port, "GET", "/api/providers")
    return data.get("providers", []) if isinstance(data, dict) else data


def register(args):
    own = find_own(list_providers(args.port), args.id, args.base_url, args.name)
    values = {
        "base_url": args.base_url,
        "model": args.model,
        "context_tokens": args.context,
        "max_output_tokens": args.max_output,
        "vision": bool(args.vision),
    }
    if own is not None:
        call(args.port, "PUT", "/api/providers/%d" % own["id"], values)
        print("ACTION=updated")
        print("PROVIDER_ID=%d" % own["id"])
        print("PROVIDER_NAME=%s" % clean(own.get("name")))
        return 0
    values.update({"name": args.name, "protocol": "openai", "verify_tls": True})
    _, data = call(args.port, "POST", "/api/providers", values)
    provider = data.get("provider", data) if isinstance(data, dict) else {}
    print("ACTION=created")
    print("PROVIDER_ID=%d" % int(provider.get("id") or 0))
    print("PROVIDER_NAME=%s" % clean(provider.get("name") or args.name))
    return 0


def print_test(data):
    print("OK=%d" % (1 if data.get("ok") else 0))
    print("TOOLS_OK=%d" % (1 if data.get("tools_ok") else 0))
    print("LATENCY_MS=%d" % int(data.get("latency_ms") or 0))
    print("DETAIL=%s" % clean(data.get("detail"), 600))
    return 0 if data.get("ok") else 1


def test(args):
    # the server's own test: a reply and a tool-call round trip, exactly like the UI's TEST button
    return print_test(run_test(args.port, args.id))


def run_test(port, provider_id):
    return call(port, "POST", "/api/providers/%d/test" % provider_id, {}, timeout=900)[1]


def delete(args):
    # only the remembered id, and only while it still has our URL: nothing is guessed here
    own = remembered_own(list_providers(args.port), args.id, args.base_url)
    if own is None:
        print("ACTION=none")
        return 0
    call(args.port, "DELETE", "/api/providers/%d" % own["id"])
    print("ACTION=deleted")
    print("PROVIDER_ID=%d" % own["id"])
    print("PROVIDER_NAME=%s" % clean(own.get("name")))
    return 0


def list_programs(port):
    return call(port, "GET", "/api/programs", timeout=60)[1].get("programs", [])


def get_program(port, program_id):
    data = call(port, "GET", "/api/programs/%d" % program_id, timeout=60)[1]
    return data.get("program", data)


def program_name(program):
    return clean(program.get("name"), 80) or "program %d" % program["id"]


def provider_of(program, providers):
    """The provider a run would use (the server's rule): its own, else the default, else the first."""
    by_id = {p["id"]: p for p in providers}
    if program.get("provider_id") in by_id:
        return by_id[program["provider_id"]]
    return next((p for p in providers if p.get("is_default")), providers[0] if providers else None)


def same_model(a, b):
    """As Ollama compares names: "x" is "x:latest"."""
    def full(name):
        return name if ":" in name.rsplit("/", 1)[-1] else name + ":latest"
    return full(a) == full(b)


def lacks(model, offered):
    """Is the model missing from a list? An empty or unreadable list says nothing."""
    return bool(offered) and not any(same_model(model, m) for m in offered)


class Checker:
    """Asks about each provider at most once. A test can cost money (cloud), so it runs only
    when the provider lists no models; whatever cannot be found out counts as working."""

    def __init__(self, port, broken=(), working=()):
        self.port = port
        self.lists = {}
        self.verdict = {i: True for i in broken}
        self.verdict.update({i: False for i in working})

    def models(self, provider_id):
        if provider_id not in self.lists:
            try:
                data = call(self.port, "GET", "/api/providers/%d/models" % provider_id, timeout=120)[1]
                self.lists[provider_id] = [str(m) for m in data.get("models") or []]
            except CallError:
                self.lists[provider_id] = None
        return self.lists[provider_id]

    def broken(self, provider_id):
        if provider_id not in self.verdict:
            bad = False
            if self.models(provider_id) == []:
                try:
                    bad = not run_test(self.port, provider_id).get("ok")
                except CallError:
                    bad = False
            self.verdict[provider_id] = bad
        return self.verdict[provider_id]

    def own_model_issue(self, provider):
        """What is wrong with the provider's own model, as far as its list tells ("" = nothing)."""
        model = str(provider.get("model") or "").strip()
        if model in ("", MODEL_UNSET):
            return NO_MODEL
        if lacks(model, self.models(provider["id"])):
            return 'is set to "%s", which it does not list' % clean(model, 80)
        return ""


def same_ollama(a, b):
    """Do both providers use this Mac's Ollama? Its list is complete, unlike some gateways'."""
    def norm(p):
        return str(p.get("base_url") or "").replace("//localhost:", "//127.0.0.1:")
    return same_url(norm(a), norm(b))


def default_check(args):
    providers = list_providers(args.port)
    current = next((p for p in providers if p.get("is_default")), None)
    if current is None:
        print("STATE=none")
        return 0
    checker = Checker(args.port)
    if current["id"] == args.id:
        print("STATE=already")
    elif checker.broken(current["id"]):
        print("STATE=broken")
    else:
        print("STATE=working")
        issue = checker.own_model_issue(current)
        if issue:
            print("DEFAULT_ISSUE=%s" % issue)
    print("DEFAULT_ID=%d" % current["id"])
    print("DEFAULT_NAME=%s" % clean(current.get("name"), 80))
    print("PROVIDERS=%d" % len(providers))
    return 0


def default_set(args):
    call(args.port, "PUT", "/api/providers/%d" % args.id, {"is_default": True})
    print("ACTION=default")
    return 0


def programs_check(args):
    providers = list_providers(args.port)
    checker = Checker(args.port, broken=args.broken, working=args.working + [args.id])
    ours = next((p for p in providers if p["id"] == args.id), {})
    for program in list_programs(args.port):
        provider = provider_of(program, providers)
        if provider is None:
            continue
        name = clean(provider.get("name"), 80)
        override = str(program.get("model") or "").strip()
        reason = note = ""
        if checker.broken(provider["id"]):
            reason = 'its provider "%s" does not work' % name
        elif override:
            if lacks(override, checker.models(provider["id"])):
                reason = 'its Model override is "%s", which the provider "%s" does not list' % (clean(override, 80), name)
        elif provider["id"] != args.id:             # ours has just passed its test
            issue = checker.own_model_issue(provider)
            if issue and (issue == NO_MODEL or same_ollama(provider, ours)):
                reason = 'its provider "%s" %s' % (name, issue)
            elif issue:
                note = 'its provider "%s" %s' % (name, issue)
        if reason or note:
            print("%s=%d\t%s\t%s" % ("PROGRAM" if reason else "NOTE", program["id"], program_name(program), reason or note))
    return 0


def programs_fix(args):
    wanted = {int(i) for i in args.programs.split(",") if i}
    providers = list_providers(args.port)
    failed = 0
    for program in list_programs(args.port):
        if program["id"] not in wanted:
            continue
        values = {"model": None}
        if (provider_of(program, providers) or {}).get("id") != args.id:
            values["provider_id"] = args.id
        try:
            call(args.port, "PUT", "/api/programs/%d" % program["id"], values, timeout=60)
            print("FIXED=%d\t%s" % (program["id"], program_name(program)))
        except CallError as exc:
            failed = 1
            print("FAILED=%d\t%s\t%s" % (program["id"], program_name(program), clean(exc)))
    return failed


def readiness(program):
    if program.get("paused") or program.get("status") == "paused":
        return "paused"
    # offline: its desktop is stopped; error: the last run failed. Both take a message.
    return "ready" if program.get("status") in ("idle", "offline", "error") else "busy"


def programs_using(args):
    providers = list_providers(args.port)
    programs = list_programs(args.port)
    print("TOTAL=%d" % len(programs))
    for program in programs:
        if (provider_of(program, providers) or {}).get("id") == args.id:
            print("PROGRAM=%d\t%s\t%s" % (program["id"], program_name(program), readiness(program)))
    return 0


def program_test(args):
    try:
        _, data = call(args.port, "POST", "/api/programs/%d/model-test" % args.id, {}, timeout=900)
    except CallError as exc:
        if exc.status == 405 or (exc.status == 404 and "No such program" not in str(exc)):
            print("UNSUPPORTED=1")
            return 4
        raise
    print("MODEL=%s" % clean(data.get("model"), 200))
    return print_test(data)


def outcome(program, messages):
    """(RESULT, text) of our message once the program is done with it, else None."""
    for message in messages:
        if message.get("kind") == "error":
            return "error", message.get("content")
    state = readiness(program)
    if program.get("status") in ("waiting_user", "waiting_approval"):
        return "waiting", program.get("status_detail")
    if state == "paused":
        return "paused", ""
    if state == "busy":
        return None
    replies = [m for m in messages if m.get("role") == "assistant" and m.get("kind") == "text"
               and not m.get("streaming") and str(m.get("content") or "").strip()]
    if replies:
        return "reply", replies[-1]["content"]
    notices = [m for m in messages if m.get("kind") == "notice"]
    return ("notice", notices[-1].get("content")) if notices else None


def program_say(args):
    # looked at again right before sending: a message must not interrupt work or answer a question
    state = readiness(get_program(args.port, args.id))
    if state != "ready":
        print("RESULT=%s" % state)
        return 1
    path = "/api/programs/%d/messages" % args.id
    sent = call(args.port, "POST", path, {"text": SAY_TEXT}, timeout=60)[1]
    sent_id = int((sent.get("message") or {}).get("id") or 0)
    deadline = time.monotonic() + args.wait
    errors = 0
    while time.monotonic() < deadline:
        time.sleep(POLL_SECONDS)
        try:
            # the program first: its messages are then at least as new as its status
            program = get_program(args.port, args.id)
            messages = call(args.port, "GET", path + "?limit=50", timeout=60)[1].get("messages", [])
            errors = 0
        except CallError:
            errors += 1
            if errors >= 5:
                raise
            continue
        found = outcome(program, [m for m in messages if m["id"] > sent_id])
        if found:
            print("RESULT=%s" % found[0])
            print("TEXT=%s" % clean(found[1], 600))
            return 0 if found[0] == "reply" else 1
    print("RESULT=timeout")
    return 1


ACTIONS = {
    "register": register, "test": test, "delete": delete, "default-check": default_check,
    "default-set": default_set, "programs-check": programs_check, "programs-fix": programs_fix,
    "programs-using": programs_using, "program-test": program_test, "program-say": program_say,
}


def main(argv):
    parser = argparse.ArgumentParser(prog="register-provider")
    sub = parser.add_subparsers(dest="action", required=True)
    for name in ACTIONS:
        p = sub.add_parser(name)
        p.add_argument("--port", type=int, required=True)
        p.add_argument("--id", type=int, default=0)
        if name in ("register", "delete"):
            p.add_argument("--base-url", required=True)
        if name == "register":
            p.add_argument("--model", required=True)
            p.add_argument("--context", type=int, required=True)
            p.add_argument("--max-output", type=int, required=True)
            p.add_argument("--vision", type=int, choices=(0, 1), default=0)
            p.add_argument("--name", default=NAME)
        if name == "programs-check":
            p.add_argument("--broken", type=int, action="append", default=[])
            p.add_argument("--working", type=int, action="append", default=[])
        if name == "programs-fix":
            p.add_argument("--programs", required=True)
        if name == "program-say":
            p.add_argument("--wait", type=float, default=600)
    args = parser.parse_args(argv)
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    try:
        return ACTIONS[args.action](args)
    except NeedsLogin:
        print("NEEDS_LOGIN=1")
        return 3
    except CallError as exc:
        print("ERROR=%s" % exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
