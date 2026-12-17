"""Registers, tests or removes the local-model provider. Runs INSIDE the grid VM.

`cybertron local-llm` on the Mac pipes this file into `python3 -` in the VM (the Mac needs no
Python), so it talks to the control server on the VM's own loopback. Standard library only.

    python3 - register --port P --base-url URL --model NAME --context N --max-output N
                       --vision 0|1 [--id REMEMBERED] [--name NAME]
    python3 - test     --port P --id ID
    python3 - delete   --port P --base-url URL [--id REMEMBERED]

register updates the remembered provider (while it still has URL), else one with URL and NAME,
else creates one. delete removes only the remembered provider, and only while it has URL.

Output: KEY=value lines on stdout. Exit codes: 0 ok, 1 error, 3 the grid needs a login (password
mode: nothing can be done from here; the launcher prints the values to paste instead).
"""

import argparse
import json
import sys
import urllib.error
import urllib.request

NAME = "Local (Ollama on this Mac)"


class NeedsLogin(Exception):
    pass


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
        except ValueError:
            detail = text
        raise SystemExit("ERROR=%s %s -> HTTP %d: %s" % (method, path, exc.code, str(detail)[:300]))
    except (urllib.error.URLError, OSError) as exc:
        raise SystemExit("ERROR=%s %s: %s" % (method, path, exc))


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
        print("PROVIDER_NAME=%s" % own.get("name", ""))
        return 0
    values.update({"name": args.name, "protocol": "openai", "verify_tls": True})
    _, data = call(args.port, "POST", "/api/providers", values)
    provider = data.get("provider", data) if isinstance(data, dict) else {}
    print("ACTION=created")
    print("PROVIDER_ID=%d" % int(provider.get("id") or 0))
    print("PROVIDER_NAME=%s" % (provider.get("name") or args.name))
    return 0


def test(args):
    # the server's own test: a reply and a tool-call round trip, exactly like the UI's TEST button
    _, data = call(args.port, "POST", "/api/providers/%d/test" % args.id, {}, timeout=900)
    print("OK=%d" % (1 if data.get("ok") else 0))
    print("TOOLS_OK=%d" % (1 if data.get("tools_ok") else 0))
    print("LATENCY_MS=%d" % int(data.get("latency_ms") or 0))
    print("DETAIL=%s" % " ".join(str(data.get("detail") or "").split())[:400])
    return 0 if data.get("ok") else 1


def delete(args):
    # only the remembered id, and only while it still has our URL: nothing is guessed here
    own = remembered_own(list_providers(args.port), args.id, args.base_url)
    if own is None:
        print("ACTION=none")
        return 0
    call(args.port, "DELETE", "/api/providers/%d" % own["id"])
    print("ACTION=deleted")
    print("PROVIDER_ID=%d" % own["id"])
    print("PROVIDER_NAME=%s" % own.get("name", ""))
    return 0


def main(argv):
    parser = argparse.ArgumentParser(prog="register-provider")
    sub = parser.add_subparsers(dest="action", required=True)
    for name in ("register", "test", "delete"):
        p = sub.add_parser(name)
        p.add_argument("--port", type=int, required=True)
        p.add_argument("--id", type=int, default=0)
        if name != "test":
            p.add_argument("--base-url", required=True)
        if name == "register":
            p.add_argument("--model", required=True)
            p.add_argument("--context", type=int, required=True)
            p.add_argument("--max-output", type=int, required=True)
            p.add_argument("--vision", type=int, choices=(0, 1), default=0)
            p.add_argument("--name", default=NAME)
    args = parser.parse_args(argv)
    try:
        return {"register": register, "test": test, "delete": delete}[args.action](args)
    except NeedsLogin:
        print("NEEDS_LOGIN=1")
        return 3


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
