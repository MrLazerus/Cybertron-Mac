# CYBERTRON developer targets. Nothing here is needed on the VM; the product has no build step.
#
#   make test        unit tests (no VM needed)
#   make lint        byte-compile all Python, syntax-check all shell scripts
#   make run-fake    mock LLM + control server with CYBERTRON_FAKE=1 on http://127.0.0.1:7717
#   make smoke-fake  same stack, then scripts/e2e_smoke.py --lenient against it, then stop
#   make test-mac-live  opt-in: a real throw-away grid VM on this Mac (Apple silicon, limactl):
#                    install, status, isolation checks, stop, start, uninstall (about 3-10 min)
#
# The fake grid has no login, like a real install (CYBERTRON_AUTH=none). To exercise the
# opt-in password login instead:  make run-fake AUTH=password   /   make smoke-fake AUTH=password
#
# Run from the repository root. All paths are relative on purpose: make cannot cope with
# spaces in absolute paths.

SHELL := /bin/bash
.SHELLFLAGS := -eu -o pipefail -c

# Local virtualenv if there is one (macOS dev box), the system interpreter otherwise (Ubuntu).
PY ?= $(if $(wildcard .venv/bin/python),.venv/bin/python,python3)
PORT ?= 7717
MOCK_PORT ?= 8099
AUTH ?= none
FAKE_PASSWORD ?= cybertron-dev

PY_DIRS := common server programd hostgpu scripts tests
SH_DIRS := vm scripts windows mac

.PHONY: test test-mac-live lint run-fake smoke-fake clean

test:
	PYTHONPATH="$$PWD/common:$$PWD/server:$$PWD/programd:$$PWD/hostgpu:$$PWD/scripts" $(PY) -m pytest

test-mac-live:
	CYBERTRON_LIVE_MAC=1 PYTHONPATH="$$PWD/common:$$PWD/server:$$PWD/programd:$$PWD/hostgpu:$$PWD/scripts" $(PY) -m pytest -o addopts="-q -p no:cacheprovider" -s tests/test_mac_live.py

lint:
	@dirs=""; for d in $(PY_DIRS); do if [ -d "$$d" ]; then dirs="$$dirs $$d"; fi; done; \
	echo "compileall:$$dirs"; \
	$(PY) -m compileall -q $$dirs
	@status=0; count=0; \
	while IFS= read -r -d '' f; do \
		first="$$(head -n 1 "$$f" 2>/dev/null | LC_ALL=C tr -d '\000' || true)"; \
		case "$$f" in *.sh) kind=sh ;; *.py|*.ps1|*.md|*.service|*.nft|*.conf|*.desktop|*.xml|*.png|*.svg|*.pyc) kind=skip ;; *) kind=sniff ;; esac; \
		if [ "$$kind" = sniff ]; then \
			case "$$first" in \
				'#!'*python*) kind=py ;; \
				'#!'*bash*|'#!'*/sh|'#!'*/sh\ *|'#!'*env\ sh*) kind=sh ;; \
				*) kind=skip ;; \
			esac; \
		fi; \
		if [ "$$kind" = sh ]; then \
			count=$$((count + 1)); \
			if ! bash -n "$$f"; then echo "bash -n FAILED: $$f"; status=1; fi; \
		elif [ "$$kind" = py ]; then \
			count=$$((count + 1)); \
			if ! $(PY) -c 'import ast, sys; ast.parse(open(sys.argv[1], encoding="utf-8").read(), sys.argv[1])' "$$f"; then \
				echo "python syntax FAILED: $$f"; status=1; \
			fi; \
		fi; \
	done < <(for d in $(SH_DIRS); do if [ -d "$$d" ]; then find "$$d" -type f -not -path '*/__pycache__/*' -print0; fi; done); \
	echo "script syntax: $$count file(s) checked"; \
	exit $$status

# Shared by run-fake and smoke-fake: boots mock_llm and the control server against a
# throw-away directory tree, waits until the server answers, prints how to get in (nothing to
# type with AUTH=none; the setup token with AUTH=password).
# The shell variables $tmp, $token, $mock and $server stay available to the calling recipe;
# everything is stopped and the directory tree removed when the recipe's shell exits.
define FAKE_STACK
tmp="$$(mktemp -d "$${TMPDIR:-/tmp}/cybertron-fake.XXXXXX")"; \
mkdir -p "$$tmp/etc/programs" "$$tmp/run" "$$tmp/data"; \
token="$$($(PY) -c 'import secrets; print(secrets.token_urlsafe(18))')"; \
( umask 077; printf '%s\n' "$$token" > "$$tmp/etc/setup-token" ); \
mock=""; server=""; \
cleanup() { \
	trap - EXIT INT TERM; \
	if [ -n "$$server" ]; then kill "$$server" 2>/dev/null || true; fi; \
	if [ -n "$$mock" ]; then kill "$$mock" 2>/dev/null || true; fi; \
	wait 2>/dev/null || true; \
	case "$$tmp" in */cybertron-fake.*) if [ -d "$$tmp" ]; then rm -rf "$$tmp"; fi ;; esac; \
}; \
trap 'cleanup; exit 130' INT TERM; \
trap cleanup EXIT; \
export PYTHONPATH="$$PWD/common:$$PWD/server:$$PWD/programd"; \
$(PY) scripts/mock_llm.py --port $(MOCK_PORT) & mock=$$!; \
CYBERTRON_FAKE=1 CYBERTRON_FAKE_MCP=1 CYBERTRON_ROOT="$$PWD" CYBERTRON_ETC="$$tmp/etc" CYBERTRON_RUN="$$tmp/run" \
CYBERTRON_DATA="$$tmp/data" CYBERTRON_UPDATE="$$tmp/update" CYBERTRON_BIND=127.0.0.1 CYBERTRON_PORT=$(PORT) CYBERTRON_AUTH=$(AUTH) \
	$(PY) -m cybertron & server=$$!; \
up=0; \
for _ in $$(seq 1 150); do \
	if ! kill -0 "$$server" 2>/dev/null; then \
		echo "the control server exited during start-up (see the error above)" >&2; exit 1; \
	fi; \
	if $(PY) -c 'import sys, urllib.request; urllib.request.urlopen(sys.argv[1], timeout=2).read()' \
		"http://127.0.0.1:$(PORT)/api/auth" 2>/dev/null; then up=1; break; fi; \
	sleep 0.2; \
done; \
if [ "$$up" != 1 ]; then \
	echo "the control server did not answer on port $(PORT) in time" >&2; exit 1; \
fi; \
sleep 0.3; \
if ! kill -0 "$$server" 2>/dev/null; then \
	echo "the control server exited; something else is answering on port $(PORT)" >&2; exit 1; \
fi; \
token="$$(tr -d '[:space:]' < "$$tmp/etc/setup-token")"; \
echo; \
echo "  CYBERTRON (fake grid)  http://127.0.0.1:$(PORT)"; \
if [ "$(AUTH)" = password ]; then echo "  setup token           $$token"; \
else echo "  login                 none (AUTH=none): just open the URL"; fi; \
echo "  mock LLM              http://127.0.0.1:$(MOCK_PORT)/v1   model mock-1"; \
echo "  data dir              $$tmp   (removed on exit)"; \
echo
endef

run-fake:
	@$(FAKE_STACK); \
	echo "  Ctrl-C stops both processes."; echo; \
	wait "$$server"

smoke-fake:
	@$(FAKE_STACK); \
	if [ "$(AUTH)" = password ]; then creds=(--password "$(FAKE_PASSWORD)" --setup-token "$$token"); else creds=(); fi; \
	$(PY) scripts/e2e_smoke.py --base "http://127.0.0.1:$(PORT)" $${creds[@]+"$${creds[@]}"} \
		--llm "http://127.0.0.1:$(MOCK_PORT)/v1" --lenient

clean:
	find . -name __pycache__ -type d -not -path './.venv/*' -prune -exec rm -rf {} +
	rm -rf .pytest_cache
