"""Certificates made at test time, and a log collector on 127.0.0.1 that speaks RFC 5425 (no test cases here)."""

from __future__ import annotations

import asyncio
import contextlib
import shutil
import ssl
import subprocess
import tempfile
from pathlib import Path

OPENSSL = shutil.which("openssl")


class Authority:
    """A certificate authority in a temporary folder."""

    def __init__(self):
        self.folder = Path(tempfile.mkdtemp(prefix="ct-ca-"))
        self._run("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "ca.key", "-out", "ca.pem", "-days", "2", "-subj", "/CN=Test authority")
        self.pem = (self.folder / "ca.pem").read_text()

    def _run(self, *args: str) -> None:
        subprocess.run([OPENSSL, *args], cwd=self.folder, check=True, capture_output=True, timeout=60)

    def issue(self, name: str, alt: str = "") -> tuple[Path, Path]:
        """(certificate, key) for a name."""
        self._run("req", "-newkey", "rsa:2048", "-nodes", "-keyout", name + ".key", "-out", name + ".csr", "-subj", "/CN=" + name)
        (self.folder / "ext").write_text("subjectAltName=%s\n" % (alt or "DNS:" + name))
        self._run("x509", "-req", "-in", name + ".csr", "-CA", "ca.pem", "-CAkey", "ca.key", "-CAcreateserial", "-days", "2", "-out", name + ".pem",
                  "-extfile", "ext")
        return self.folder / (name + ".pem"), self.folder / (name + ".key")

    def close(self) -> None:
        shutil.rmtree(self.folder, ignore_errors=True)


class Collector:
    """Takes octet-counted messages over TLS and keeps them in ``lines``."""

    def __init__(self, cert: Path, key: Path, client_ca: Path | None = None, newest: ssl.TLSVersion | None = None):
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.load_cert_chain(cert, key)
        if newest is not None:
            self.context.maximum_version = newest
        if client_ca is not None:
            self.context.load_verify_locations(client_ca)
            self.context.verify_mode = ssl.CERT_REQUIRED
        self.lines: list[bytes] = []
        self.versions: list[str] = []
        self.port = 0
        self._server: asyncio.Server | None = None
        self._writers: set = set()
        self.bad: list[str] = []

    async def start(self, port: int = 0) -> "Collector":
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", port or self.port, ssl=self.context)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def _serve(self, reader, writer) -> None:
        self._writers.add(writer)
        self.versions.append(writer.get_extra_info("ssl_object").version())
        try:
            while True:
                count = await reader.readuntil(b" ")
                if not count[:-1].isdigit():
                    self.bad.append(repr(count))
                    return
                self.lines.append(await reader.readexactly(int(count)))
        except (asyncio.IncompleteReadError, ConnectionError, ssl.SSLError):
            pass
        finally:
            self._writers.discard(writer)
            with contextlib.suppress(Exception):
                writer.close()

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            for writer in list(self._writers):
                writer.transport.abort()
            await asyncio.sleep(0.05)
            self._server = None


async def until(check, seconds: float = 8.0) -> None:
    end = asyncio.get_running_loop().time() + seconds
    while not check():
        if asyncio.get_running_loop().time() > end:
            raise AssertionError("it did not happen in time")
        await asyncio.sleep(0.02)
