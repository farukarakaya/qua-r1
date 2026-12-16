# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Model profiles: resolve built-in, YAML, and environment-overridden model targets."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from trading_r1.providers.builtins import builtin_profiles
from trading_r1.state import credentials
from trading_r1.state.config_file import config_from_env

ReasoningEffort = Literal["none", "minimal", "low", "medium", "high", "xhigh"]
_HEADER_NAME = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")


class Generation(BaseModel):
    """Sampling defaults for a profile."""

    model_config = ConfigDict(extra="forbid")

    temperature: float = 0.7
    top_p: float = 1.0
    presence_penalty: float = 0.0


class ModelProfile(BaseModel):
    """A single model target (backbone or page reader)."""

    model_config = ConfigDict(extra="forbid")

    name: str
    model: str
    base_url: str | None = None
    api_key_env: str | None = None
    api_key_literal: str | None = None
    timeout_s: float = 600.0
    output_limit: int | None = None
    context_window: int | None = None
    generation: Generation = Field(default_factory=Generation)
    reasoning_effort: ReasoningEffort | None = None
    extra_body: dict[str, Any] = Field(default_factory=dict)
    headers: dict[str, str] = Field(default_factory=dict)
    session_header: str | None = None
    adapter: str | None = None
    provider: Literal["chat", "openai-responses", "gemini", "anthropic"] = "chat"
    role: Literal["backbone", "reader"] = "backbone"
    reader_profile: str | None = None

    def capped(self, max_tokens: int) -> int:
        """Clamp ``max_tokens`` to this endpoint's per-request output limit if declared."""
        return min(max_tokens, self.output_limit) if self.output_limit else max_tokens

    def resolve_api_key(self, env: Mapping[str, str] | None = None) -> str:
        """Resolve credential: explicit literal wins, else env var, else empty string."""
        if self.api_key_literal is not None:
            return self.api_key_literal
        if self.api_key_env is None:
            return ""
        return (env if env is not None else credentials.overlay()).get(self.api_key_env, "")

    @field_validator("headers")
    @classmethod
    def _valid_headers(cls, headers: dict[str, str]) -> dict[str, str]:
        for name, value in headers.items():
            if not _HEADER_NAME.fullmatch(name):
                raise ValueError("contains an invalid HTTP header name")
            if value != value.strip(" \t") or any(
                char != "\t" and not " " <= char <= "~" for char in value
            ):
                raise ValueError(f"header {name!r} has an invalid value")
        return headers

    @field_validator("session_header")
    @classmethod
    def _valid_session_header(cls, name: str | None) -> str | None:
        if name is not None and not _HEADER_NAME.fullmatch(name):
            raise ValueError("is not a valid HTTP header name")
        return name


_BUILTIN_PROFILES = builtin_profiles()


class ProfileSelectionError(Exception):
    """Raised when a requested model profile is unknown or invalid."""


def _read_file(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError) as err:
        raise ProfileSelectionError(f"cannot read {path}: {err}") from err
    if not isinstance(data, dict):
        raise ProfileSelectionError(f"{path} must hold a JSON object")
    return data


def _layers(
    path: str | Path | None,
    env: Mapping[str, str] | None = None,
    document: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    source = credentials.overlay() if env is None else env
    if path is not None:
        return [_read_file(Path(path))] if Path(path).exists() else []
    layers: list[dict[str, Any]] = []
    if configured := source.get("TR1_PROVIDERS_CONFIG", "").strip():
        layers.append(_read_file(Path(configured).expanduser()))
    doc = document if document is not None else config_from_env(source)
    if doc and doc.get("profiles"):
        layers.append({"profiles": doc["profiles"]})
    return layers


def load_profiles(
    path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    *,
    document: Mapping[str, Any] | None = None,
) -> dict[str, ModelProfile]:
    """Load built-in profiles merged with YAML/JSON overrides and environment variables."""
    raw: dict[str, dict[str, Any]] = {k: dict(v) for k, v in _BUILTIN_PROFILES.items()}

    for layer in _layers(path, env, document):
        named = layer.get("profiles") or {}
        if not isinstance(named, dict):
            raise ProfileSelectionError('the providers file\'s "profiles" must be an object')
        for name, spec in named.items():
            if not isinstance(spec, dict):
                continue
            if not isinstance(spec.get("extends", ""), str):
                raise ProfileSelectionError(f'profile {name!r}: "extends" must name a profile')
            parent = raw.get(spec.get("extends", ""), {}) if "extends" in spec else {}
            own = {k: v for k, v in spec.items() if k not in ("extends", "display")}
            if "api_key_env" in own and "api_key_literal" not in own:
                parent = {k: v for k, v in parent.items() if k != "api_key_literal"}
            raw[name] = {**raw.get(name, {}), **parent, **own, "name": name}

    e = env if env is not None else credentials.overlay()
    profiles: dict[str, ModelProfile] = {}
    for name, spec in raw.items():
        env_key = name.upper().replace("-", "_")
        base_override = e.get(f"TR1_{env_key}_BASE_URL")
        model_override = e.get(f"TR1_{env_key}_MODEL")
        effort_override = (e.get(f"TR1_{env_key}_REASONING_EFFORT") or "").strip().lower() or None
        key_override = e.get(f"TR1_{env_key}_API_KEY")
        if name in ("gpt", "gpt-reader") and not spec.get("base_url"):
            base_override = base_override or e.get("OPENAI_BASE_URL")
        if name == "gpt":
            model_override = model_override or e.get("QUA_MODEL")
            effort_override = (
                effort_override or (e.get("QUA_REASONING_EFFORT") or "").strip().lower() or None
            )
        if base_override:
            spec = {**spec, "base_url": base_override}
        if model_override:
            spec = {**spec, "model": model_override}
        if key_override:
            spec = {**spec, "api_key_literal": key_override}
        if effort_override:
            spec = {**spec, "reasoning_effort": effort_override}
        if not spec.get("base_url") and not spec.get("api_key_env"):
            spec = {**spec, "api_key_env": "OPENAI_API_KEY"}
        try:
            profiles[name] = ModelProfile(**spec)
        except ValidationError as err:
            fields = [".".join(map(str, item["loc"])) for item in err.errors(include_input=False)]
            raise ProfileSelectionError(
                f"profile {name!r}: invalid field(s): {', '.join(fields)}"
            ) from None
    return profiles


def get_profile(
    name: str,
    *,
    path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    document: Mapping[str, Any] | None = None,
) -> ModelProfile:
    """Resolve a profile by explicit name."""
    profiles = load_profiles(path=path, env=env, document=document)
    try:
        return profiles[name]
    except KeyError:
        raise ProfileSelectionError(f"unknown profile {name!r}") from None
