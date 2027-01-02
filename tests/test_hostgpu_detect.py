"""Which graphics card is there, and what is said about it. The output of nvidia-smi here is made up in its documented form."""
from __future__ import annotations

import subprocess
from types import SimpleNamespace

import pytest

from cybertron_common import hostgpu
from cybertron_hostgpu import detect

CARD = "0, NVIDIA GeForce RTX 4090, 24564, 1210, 560.94\n"
RELEASED = {"released": True, "wanted_driver": "550.10", "wanted_wsl": "2.3.0", "wsl": "2.4.13"}


def test_the_answer_of_nvidia_smi():
    cards = detect.parse_nvidia_smi(CARD + "1, NVIDIA RTX A2000, 12282, [N/A], 560.94\nrubbish\n2, a, b, c, d\n3, x, 1\n")
    assert [(card.index, card.memory_gb, card.used_mb, card.driver) for card in cards] == [(0, 24, 1210, "560.94"), (1, 12, -1, "560.94")]
    assert detect.best(cards).name == "NVIDIA GeForce RTX 4090" and detect.best([]) is None


def test_a_broken_nvidia_smi_is_no_card(monkeypatch):
    monkeypatch.setattr(detect.os.path, "isfile", lambda path: True)
    for answer in (SimpleNamespace(returncode=9, stdout=CARD.encode()), SimpleNamespace(returncode=0, stdout=b"\xff\xfe")):
        assert detect.nvidia_cards(lambda *a, **k: answer) == []

    def late(*arguments, **more):
        raise subprocess.TimeoutExpired("x", 1)
    assert detect.nvidia_cards(late) == []
    good = SimpleNamespace(returncode=0, stdout=CARD.encode())
    assert detect.nvidia_cards(lambda *a, **k: good)[0].memory_gb == 24
    monkeypatch.setattr(detect.os.path, "isfile", lambda path: False)
    assert detect.nvidia_cards(lambda *a, **k: good) == []


@pytest.mark.parametrize("version, wanted, old", [
    ("560.94", "550.10", False), ("550.10", "550.10", False), ("550.9", "550.10", True), ("2.10.0", "2.9.9", False),
    ("550", "550.0", False), ("", "1", True), ("new", "1", True)])
def test_versions_are_numbers(version, wanted, old):
    assert detect.older(version, wanted) is old


@pytest.mark.parametrize("cards, others, more, situation, backend, text", [
    (CARD, (), RELEASED, "ready", "windows-cuda-wsl", "ready"),
    (CARD, (), {}, "not-yet", "windows-cuda-wsl", "not-yet"),
    (CARD, (), {**RELEASED, "wanted_driver": ""}, "not-yet", "windows-cuda-wsl", "not-yet"),        # a list without its pins
    (CARD, (), {**RELEASED, "wanted_driver": "999.1"}, "no-driver", "windows-cuda-wsl", "driver"),
    (CARD, (), {**RELEASED, "wsl": "1.9.0"}, "old-system", "windows-cuda-wsl", "system"),
    ("0, NVIDIA RTX A2000, 12282, 0, 560.94", (), RELEASED, "too-little-memory", "windows-cuda-wsl", "memory"),
    ("", ("NVIDIA GeForce RTX 4090",), RELEASED, "no-driver", "windows-cuda-wsl", "driver"),
    ("", ("AMD Radeon RX 7900 XTX",), RELEASED, "not-yet", "windows-rocm", "amd-preview"),
    ("", ("AMD Radeon RX 9070 XT",), RELEASED, "not-yet", "windows-rocm", "amd-preview"),
    ("", ("AMD Radeon RX 6800",), RELEASED, "wrong-gpu", "none", "cannot"),
    ("", ("AMD Radeon(TM) Graphics",), RELEASED, "wrong-gpu", "none", "cannot"),
    ("", ("Intel(R) Arc(TM) A770 Graphics",), RELEASED, "wrong-gpu", "none", "intel-experimental"),
    ("", ("Intel(R) UHD Graphics 770",), RELEASED, "wrong-gpu", "none", "cannot"),
    ("", ("Microsoft Basic Display Adapter",), RELEASED, "no-gpu", "none", "nothing"),
    ("", (), RELEASED, "no-gpu", "none", "nothing"),
])
def test_windows(cards, others, more, situation, backend, text):
    found = detect.judge(detect.parse_nvidia_smi(cards), others, **more)
    assert (found.situation, found.backend, found.text) == (situation, backend, detect.TEXTS[text])


def test_linux_and_docker_are_not_available_yet():
    cards = detect.parse_nvidia_smi(CARD)
    for system, given, backend in (("linux", (cards, ()), "linux-cuda"), ("linux", ([], ("AMD Radeon RX 7900",)), "linux-rocm"),
                                   ("docker", (cards, ()), "container-cuda"), ("linux", ([], ()), "none")):
        found = detect.judge(*given, system=system, **RELEASED)
        assert (found.situation, found.backend, found.text) == ("not-yet", backend, "Not available on this device yet.")


def test_every_answer_fits_an_offer():
    """hostgpu.check_offer() is the judge of the words."""
    import json
    for given in ((detect.parse_nvidia_smi(CARD), ()), ([], ("AMD Radeon RX 7900 XTX",)), ([], ("Intel Arc",)), ([], ())):
        for system in ("windows", "linux", "docker"):
            found = detect.judge(*given, system=system)
            raw = json.dumps({"format": 1, "host_version": "", "verbs": ["off"], "backend": found.backend, "released": False,
                              "device": {"name": "", "memory_gb": 0, "gpu_cores": 0}, "install": [], "converter": [], "models": [],
                              "installed": False, "converter_installed": False, "situation": found.situation}).encode()
            assert hostgpu.check_offer(raw)[0]["situation"] == found.situation
