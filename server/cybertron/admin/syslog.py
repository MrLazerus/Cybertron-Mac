"""Forwarding of flight recorder events to a log collector (SPEC section 13.2)."""

from __future__ import annotations

from typing import Any

from . import Feature


class Syslog(Feature):
    name = "syslog"
