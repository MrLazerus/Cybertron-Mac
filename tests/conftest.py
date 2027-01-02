"""Shared pytest setup for CYBERTRON.

* puts ``common/``, ``server/``, ``programd/``, ``hostgpu/`` and ``scripts/`` on ``sys.path``;
* points every CYBERTRON_* directory override at a throw-away session directory and turns on
  ``CYBERTRON_FAKE=1`` *before* any test module imports ``cybertron_common.paths`` (which reads
  the environment at import time), so no test can touch /etc, /run or /var/lib;
* fixtures:
    ``data_dir`` / ``tmp_data_dir``  a fresh empty data directory (pathlib.Path) per test
    ``free_port``                    callable returning an unused localhost TCP port
    ``mock_llm``                     a running scripts/mock_llm.py for the test. The value is a
                                     ``str`` (the base URL, ``http://127.0.0.1:<port>/v1``) with
                                     extras: ``.url``/``.base_url``, ``.root``, ``.host``,
                                     ``.port``, ``.model``, ``.requests`` (chat request bodies
                                     received so far) and ``.reset()``.
    ``mock_llm_url``                 just the base URL string
"""
from __future__ import annotations

import asyncio
import atexit
import os
import shutil
import socket
import sys
import tempfile
import threading
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

for _sub in ("scripts", "hostgpu", "programd", "server", "common"):
    _path = str(REPO_ROOT / _sub)
    if _path not in sys.path:
        sys.path.insert(0, _path)

_SESSION_DIR = Path(tempfile.mkdtemp(prefix="cybertron-tests-"))
atexit.register(shutil.rmtree, str(_SESSION_DIR), True)

for _name, _value in (
    ("CYBERTRON_FAKE", "1"),
    ("CYBERTRON_ROOT", str(REPO_ROOT)),
    ("CYBERTRON_ETC", str(_SESSION_DIR / "etc")),
    ("CYBERTRON_RUN", str(_SESSION_DIR / "run")),
    ("CYBERTRON_DATA", str(_SESSION_DIR / "data")),
    ("CYBERTRON_UPDATE", str(_SESSION_DIR / "update")),
):
    os.environ.setdefault(_name, _value)
for _name in ("CYBERTRON_ETC", "CYBERTRON_RUN", "CYBERTRON_DATA"):
    try:
        Path(os.environ[_name]).mkdir(parents=True, exist_ok=True)
    except OSError:
        pass        # an externally supplied override we may not create; tests will say so


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def free_port():
    """Callable returning a currently unused TCP port on 127.0.0.1."""
    return _free_port


@pytest.fixture
def data_dir(tmp_path):
    """A fresh, empty CYBERTRON data directory for one test."""
    path = tmp_path / "cybertron-data"
    path.mkdir()
    return path


@pytest.fixture
def tmp_data_dir(data_dir):
    return data_dir


class MockLLM(str):
    """Handle on a mock_llm server running in a background thread.

    It *is* the base URL string, so it can be passed straight to anything expecting one.
    """

    host: str
    port: int
    root: str
    model: str

    @property
    def url(self) -> str:
        return str(self)

    @property
    def base_url(self) -> str:
        return str(self)

    @property
    def requests(self) -> list:
        """Bodies of the chat-completions / messages requests received so far, oldest first."""
        return [entry["body"] for entry in list(self._records)]

    @property
    def records(self) -> list:
        """Full request records: ``{"at","path","body","authorization"}`` (Anthropic
        ``/messages`` requests also carry ``"x_api_key"`` and ``"anthropic_version"``)."""
        return list(self._records)

    def reset(self) -> None:
        """Forget recorded requests and ``!error`` counters."""
        self._loop.call_soon_threadsafe(self._records.clear)
        self._loop.call_soon_threadsafe(self._errors.clear)


def start_mock_llm(api_key: str = "", **options):
    """Start mock_llm on a free port in a daemon thread. Returns ``(MockLLM, stop)``.
    ``options`` go to ``mock_llm.create_app`` (``reject_max_tokens``, ``reject_temperature``)."""
    import mock_llm as mock_module
    from aiohttp import web

    loop = asyncio.new_event_loop()
    started = threading.Event()
    box: dict = {}

    async def _boot() -> None:
        app = mock_module.create_app(api_key, **options)
        runner = web.AppRunner(app)
        await runner.setup()
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", 0))
        site = web.SockSite(runner, sock)
        await site.start()
        box.update(app=app, runner=runner, port=sock.getsockname()[1])

    def _serve() -> None:
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(_boot())
        except BaseException as exc:        # surfaced in the starting thread below
            box["error"] = exc
            started.set()
            return
        started.set()
        loop.run_forever()
        loop.run_until_complete(box["runner"].cleanup())
        loop.close()

    thread = threading.Thread(target=_serve, name="mock-llm", daemon=True)
    thread.start()
    if not started.wait(15):
        raise RuntimeError("mock_llm did not start within 15 s")
    if "error" in box:
        raise RuntimeError("mock_llm failed to start: %r" % (box["error"],))

    handle = MockLLM("http://127.0.0.1:%d/v1" % box["port"])
    handle.host = "127.0.0.1"
    handle.port = box["port"]
    handle.root = "http://127.0.0.1:%d" % box["port"]
    handle.model = mock_module.MODEL_ID
    handle._loop = loop
    handle._records = box["app"][mock_module.K_REQUESTS]
    handle._errors = box["app"][mock_module.K_ERRORS]

    def stop() -> None:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(10)

    return handle, stop


@pytest.fixture
def mock_llm():
    """A running mock LLM (fresh state per test). See the module docstring."""
    handle, stop = start_mock_llm()
    try:
        yield handle
    finally:
        stop()


@pytest.fixture
def mock_llm_url(mock_llm):
    return str(mock_llm)
