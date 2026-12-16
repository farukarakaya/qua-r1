# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Instrument normalization for BIST equities, BIST indices, and TRY FX pairs."""

from __future__ import annotations

import re
from dataclasses import dataclass

_SHARE_CLASS = re.compile(r"^([A-Z]{1,5})-([A-Z])$")


@dataclass(frozen=True)
class Instrument:
    """Resolved market instrument metadata."""

    kind: str  # security | fx
    key: str
    label: str
    note: str | None = None


def canonical(name: str) -> str:
    """Normalize a symbol spelling: trimmed, upper-cased, without a ``security:`` prefix."""
    s = name.strip().upper().removeprefix("SECURITY:")
    mic, colon, ticker = s.rpartition(":")
    if m := _SHARE_CLASS.match(ticker):
        ticker = f"{m.group(1)}.{m.group(2)}"
    return f"{mic}{colon}{ticker}"
