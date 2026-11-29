# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Hosted SSE event allowlist, payload sanitization, and SSE wire framing."""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from trading_r1.runtime.session.recorder import _CARRIED, _KEY_SHAPES, _REDACTED, redact, secrets

HOSTED_EVENT_ALLOWLIST: frozenset[str] = frozenset(
    {
        "run_start",
        "phase",
        "plan",
        "source",
        "record",
        "tool_call",
        "tool_progress",
        "tool_result",
        "compaction",
        "error",
        "done",
    }
)

_MAX_TEXT = 240
_MAX_ARGS = 6
PROVIDER_FAILURE_MESSAGE = "The research provider could not complete the run."


def _safe_text(value: Any, limit: int = _MAX_TEXT) -> str:
    text = redact(str(value or "")).strip()
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def sanitize_questions(questions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "id": question["id"],
            "question": _safe_text(question["question"], 500),
            "header": _safe_text(question["header"], 16),
            "options": [
                {
                    "label": _safe_text(option["label"], 120),
                    "description": _safe_text(option["description"]),
                }
                for option in question["options"]
            ],
        }
        for question in questions
    ]


def _safe_url(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError:
        return ""
    scheme = parts.scheme.lower()
    host = parts.hostname
    if scheme not in {"http", "https"} or not host:
        return ""
    netloc = f"[{host}]" if ":" in host else host
    if port is not None:
        netloc = f"{netloc}:{port}"
    sanitized = urlunsplit((scheme, netloc, parts.path, parts.query, parts.fragment))
    for secret in sorted(secrets(), key=len, reverse=True):
        sanitized = sanitized.replace(secret, _REDACTED)
    sanitized = _KEY_SHAPES.sub(_REDACTED, sanitized)
    return _CARRIED.sub(lambda m: f"{next(g for g in m.groups() if g)}{_REDACTED}", sanitized)


def _safe_args(args: Any) -> dict[str, Any]:
    if not isinstance(args, dict):
        return {}
    out: dict[str, Any] = {}
    for key in list(args)[:_MAX_ARGS]:
        val = args[key]
        if isinstance(val, bool | int | float):
            out[key] = val
        elif isinstance(val, str):
            out[key] = _safe_text(val, 120)
        elif isinstance(val, list):
            out[key] = [_safe_text(item, 60) for item in val[:5]]
    return out


def sanitize_event(kind: str, data: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """Filter and sanitize one engine event for ``qua.run_events``.

    Returns ``None`` for internal, sensitive, or noisy events (``reasoning``, ``ask_user``,
    ``usage``, ``token``, ``last_message``, ``round_start``).
    """
    if kind not in HOSTED_EVENT_ALLOWLIST:
        return None
    if kind == "run_start":
        return kind, {
            "version": str(data.get("version") or "0.1"),
            "question": _safe_text(data.get("question"), 600),
            "mode": str(data.get("mode") or "auto"),
        }
    if kind == "phase":
        return kind, {"label": _safe_text(data.get("label"), 64)}
    if kind == "plan":
        items = [
            {
                "step": _safe_text(item.get("step"), 180),
                "status": str(item.get("status") or "pending"),
            }
            for item in (data.get("items") or [])[:24]
            if isinstance(item, dict)
        ]
        return kind, {"items": items}
    if kind == "source":
        return kind, {
            "index": int(data.get("index") or 0),
            "url": _safe_url(data.get("url")),
            "title": _safe_text(data.get("title"), 180),
            "headline": _safe_text(data.get("headline"), 180),
            **({"as_of": _safe_text(data.get("as_of"), 40)} if data.get("as_of") else {}),
        }
    if kind == "record":
        return kind, {
            "id": str(data.get("id") or ""),
            "tool": str(data.get("tool") or ""),
            "subject": _safe_text(data.get("subject"), 80) if data.get("subject") else None,
            "view": _safe_text(data.get("view"), 80) if data.get("view") else None,
            "as_of": _safe_text(data.get("as_of"), 40) if data.get("as_of") else None,
            "source": _safe_text(data.get("source"), 80) if data.get("source") else None,
        }
    if kind == "tool_call":
        name = str(data.get("name") or "")
        return kind, {
            "name": name,
            "call_id": str(data.get("call_id") or ""),
            "args": (
                {}
                if name in {"ask_user", "core.ask_user", "core_ask_user"}
                else _safe_args(data.get("args"))
            ),
            "round": int(data.get("round") or 0),
        }
    if kind == "tool_progress":
        return kind, {
            "name": str(data.get("name") or "") or None,
            "call_id": str(data.get("call_id") or "") or None,
            "detail": _safe_text(data.get("detail"), 160),
        }
    if kind == "tool_result":
        return kind, {
            "name": str(data.get("name") or ""),
            "call_id": str(data.get("call_id") or ""),
            "ok": bool(data.get("ok")),
            "elapsed_s": float(data.get("elapsed_s") or 0.0),
            "round": int(data.get("round") or 0),
        }
    if kind == "compaction":
        return kind, {
            "stage": str(data.get("stage") or ""),
            "how": str(data.get("how") or ""),
            "tokens_before": int(data.get("tokens_before") or 0),
            "tokens_after": (
                int(data["tokens_after"]) if data.get("tokens_after") is not None else None
            ),
        }
    if kind == "error":
        return kind, {
            "code": str(data.get("code") or "provider_unavailable"),
            "message": _safe_text(data.get("message") or data.get("error"), 300),
        }
    if kind == "done":
        return kind, {
            "status": str(data.get("status") or ""),
            "report_available": bool(data.get("report_available", False)),
            "error_code": str(data["error_code"]) if data.get("error_code") else None,
        }
    return None


def format_sse(seq: int, kind: str, data: dict[str, Any]) -> str:
    """Format one committed run event as an SSE frame with sequence ``id``."""
    if kind == "error" and data.get("code") == "provider_unavailable":
        data = {**data, "message": PROVIDER_FAILURE_MESSAGE}
    payload = json.dumps(data, ensure_ascii=False)
    return f"id: {seq}\nevent: {kind}\ndata: {payload}\n\n"
