"""Which graphics card is there, and what can be done with it, in the words of an offer.

On Windows the helper (windows/Cybertron-Gpu.ps1) decides before anything is installed, so it has the same rules in
PowerShell; tests/test_windows_gpu.py compares the texts. Here they are for the service, which looks again from inside
its own distribution, and for Linux and Docker, where nothing can be turned on yet.

NOT YET RUN WITH A REAL CARD: the output of nvidia-smi is read as its documentation describes it.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from dataclasses import dataclass

from cybertron_common import hostgpu

# Inside WSL the driver of Windows is shown here; elsewhere it is in the usual place.
NVIDIA_SMI = ("/usr/lib/wsl/lib/nvidia-smi", "/usr/bin/nvidia-smi")
QUERY = ("--query-gpu=index,name,memory.total,memory.used,driver_version", "--format=csv,noheader,nounits")

TEXTS = {
    "ready": "",
    "nothing": "Not available on this device.",
    "linux": "Not available on this device yet.",
    "amd-preview": "Preview: Cybertron sees this AMD card, but it cannot train on it yet.",
    "intel-experimental": "Experimental: Cybertron sees this Intel card, but it cannot train on it yet.",
    "cannot": "Can't train on this GPU.",
    "memory": "This card has too little memory to train models.",
    "driver": "The NVIDIA driver is missing or too old. Install the newest one, then look here again.",
    "system": "The Linux part of Windows (WSL) is too old for this. Update it, then look here again.",
    "not-yet": "Use GPU is not in this version yet.",
}


@dataclass(frozen=True)
class Card:
    index: int
    name: str
    memory_gb: int                  # rounded: a card with 24 GB reports a little less
    used_mb: int
    driver: str


@dataclass(frozen=True)
class Verdict:
    situation: str                  # a word of the offer
    backend: str
    text: str                       # for people


def parse_nvidia_smi(text: str) -> list:
    """[Card] of the answer to QUERY. A line in another form is left out."""
    found = []
    for line in text.splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) != 5 or not parts[0].isdecimal() or not parts[2].isdecimal():
            continue
        found.append(Card(int(parts[0]), hostgpu.clean_text(parts[1], 80), round(int(parts[2]) / 1024),
                          int(parts[3]) if parts[3].isdecimal() else -1,
                          parts[4] if re.fullmatch(r"\d+(\.\d+){1,3}", parts[4]) else ""))
    return found


def nvidia_cards(run=subprocess.run) -> list:
    for path in NVIDIA_SMI:
        if os.path.isfile(path):
            try:
                done = run([path, *QUERY], stdin=subprocess.DEVNULL, capture_output=True, timeout=20)
            except (OSError, subprocess.SubprocessError):
                return []
            return parse_nvidia_smi(done.stdout.decode("utf-8", "replace")) if done.returncode == 0 else []
    return []


def best(cards: list) -> Card | None:
    return max(cards, key=lambda card: (card.memory_gb, -card.index), default=None)


def older(version: str, wanted: str) -> bool:
    """Is ``version`` below ``wanted``? A version nobody can read counts as too old."""
    try:
        have, need = ([int(part) for part in one.split(".")] for one in (version, wanted))
    except ValueError:
        return True
    size = max(len(have), len(need))
    return have + [0] * (size - len(have)) < need + [0] * (size - len(need))


def judge(cards: list, others: tuple = (), *, system: str = "windows", released: bool = False, driver: str = "",
          wsl: str = "", wanted_driver: str = "", wanted_wsl: str = "") -> Verdict:
    """``cards``: what nvidia-smi says. ``others``: the names of all display adapters. ``wanted_*`` come from the
    shipped list; without them a released list is not complete, and nothing can be turned on."""
    names = " / ".join(others)
    nvidia = bool(cards) or bool(re.search(r"nvidia|geforce|quadro|\brtx\b", names, re.I))
    amd = bool(re.search(r"\bamd\b|radeon", names, re.I))
    if system != "windows":
        kind = "container" if system == "docker" else "linux"
        return Verdict("not-yet", "%s-%s" % (kind, "cuda" if nvidia else "rocm") if nvidia or amd else "none",
                       TEXTS["linux"])
    if nvidia:
        backend, card = "windows-cuda-wsl", best(cards)
        if card is None:
            return Verdict("no-driver", backend, TEXTS["driver"])
        if card.memory_gb < hostgpu.MIN_MEMORY_GB:
            return Verdict("too-little-memory", backend, TEXTS["memory"])
        if not released or not wanted_driver or not wanted_wsl:
            return Verdict("not-yet", backend, TEXTS["not-yet"])
        if older(driver or card.driver, wanted_driver):
            return Verdict("no-driver", backend, TEXTS["driver"])
        if older(wsl, wanted_wsl):
            return Verdict("old-system", backend, TEXTS["system"])
        return Verdict("ready", backend, TEXTS["ready"])
    if re.search(r"radeon\s+rx\s+[79]\d{3}\b", names, re.I):
        return Verdict("not-yet", "windows-rocm", TEXTS["amd-preview"])
    if re.search(r"intel.*\barc\b", names, re.I):
        return Verdict("wrong-gpu", "none", TEXTS["intel-experimental"])
    if amd or re.search(r"\bintel\b", names, re.I):
        return Verdict("wrong-gpu", "none", TEXTS["cannot"])
    return Verdict("no-gpu", "none", TEXTS["nothing"])


def system() -> str:
    """"windows" inside WSL, "docker", "linux", or "mac"."""
    if sys.platform == "darwin":
        return "mac"
    if os.path.exists("/.dockerenv") or os.path.exists("/run/.containerenv"):
        return "docker"
    try:
        with open("/proc/sys/kernel/osrelease", encoding="ascii", errors="replace") as file:
            return "windows" if "microsoft" in file.read().lower() else "linux"
    except OSError:
        return "linux"
