"""Pairing of other machines and phones, and the encrypted listener they use (SPEC section 13.7)."""

from __future__ import annotations

from typing import Any

from . import Feature


class Devices(Feature):
    name = "devices"
