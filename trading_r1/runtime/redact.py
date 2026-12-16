# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Credential and address redaction for error strings and emitted events."""

from __future__ import annotations

import os
import re

from trading_r1.state import credentials

_KEY_SHAPES = re.compile(r"\b(?:sk-[A-Za-z0-9_-]{16,}|AIza[0-9A-Za-z_-]{30,})")
# What travels with an address or header: user:password@, ?key=..., api_key: ..., Bearer ...
_CARRIED = re.compile(
    r"(://)[^/\s:@]+:[^/\s@]+(?=@)"
    r"|((?:[?&](?:api[_-]?)?(?:key|token|secret|password)|\b(?:api[_-]?)?(?:token|secret|password))=)[^&\s]+"
    r"|(\bapi[_-]?key\s*[=:]\s*)[^&\s]+"
    r"|(\bBearer\s+)\S+",
    re.IGNORECASE,
)
_REDACTED = "[redacted]"
_ADDRESS = re.compile(
    r"\b(?:https?|wss?)://[^\s'\"<>)]+"
    r"|\b(?:\d{1,3}(?:\.\d{1,3}){3}|[\w.-]*[A-Za-z][\w.-]*):\d{2,5}(?![\d:])"
    r"|\b\d{1,3}(?:\.\d{1,3}){3}\b"
)


def secrets() -> set[str]:
    """Configured credential values from scoped overlay or process environment."""
    source = credentials.overlay() if credentials.is_scoped() else os.environ
    return {
        v
        for k, v in source.items()
        if v and len(v) >= 8 and (k.endswith(("_API_KEY", "_TOKEN")) or "SECRET" in k)
    }


def redact(text: str) -> str:
    """Strip configured secrets, key-shaped tokens, carried credentials, and network addresses."""
    for secret in sorted(secrets(), key=len, reverse=True):
        text = text.replace(secret, _REDACTED)
    text = _ADDRESS.sub("[address]", _KEY_SHAPES.sub(_REDACTED, text))
    return _CARRIED.sub(lambda m: f"{next(g for g in m.groups() if g)}{_REDACTED}", text)


def redact_url(url: str) -> str:
    """Strip configured secrets and carried credentials from a URL without removing its host."""
    out = url
    for secret in sorted(secrets(), key=len, reverse=True):
        out = out.replace(secret, _REDACTED)
    out = _KEY_SHAPES.sub(_REDACTED, out)
    return _CARRIED.sub(lambda m: f"{next(g for g in m.groups() if g)}{_REDACTED}", out)


def failure_text(err: BaseException) -> str:
    """Format an exception as one short redacted line safe to show or store."""
    text = f"{type(err).__name__}: {err}" if str(err) else type(err).__name__
    return redact(text)[:300]
