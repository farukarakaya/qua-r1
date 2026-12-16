# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Runtime configuration for generation budgets, run limits, recovery, reader, fetch, and data.

Precedence (low to high): built-in defaults < YAML (`TR1_CONFIG`) < overrides < environment.
"""

from __future__ import annotations

import contextlib
import copy
import os
from collections.abc import Callable, Iterator, Mapping
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from trading_r1.state.config_file import ConfigurationError, config_from_env, validation_error


class _Section(BaseModel):
    model_config = ConfigDict(extra="ignore")


class GenerationConfig(_Section):
    """Main model generation token budget and truncation escalation settings."""

    max_tokens: int = 16384
    max_tokens_ceiling: int = 65536
    max_tokens_escalation_factor: int = 2


class LimitsConfig(_Section):
    """Run, call, round, and retry caps that prevent runaway execution."""

    per_call_timeout_s: float = 600
    run_timeout_s: int = 2700
    max_rounds: int = 100
    max_tool_calls: int | None = Field(None, ge=1)
    tool_concurrency: int = Field(8, ge=1)
    max_transient_retries: int = 10
    max_truncation_escalations: int = 3
    max_regenerate_retries: int = 3
    wrap_up_reserve_s: int = Field(240, ge=0)


class BackoffConfig(_Section):
    """Transient-error backoff parameters."""

    base_delay_s: float = 1.0
    max_delay_s: float = 30.0
    jitter: bool = True


class RecoveryConfig(_Section):
    """Context-window and compaction controls used by model-call recovery."""

    auto_compact: bool = True
    compaction_threshold: float = 0.8
    compaction_keep_recent_tool_results: int = 12
    context_window: int = 262144


class ReaderConfig(_Section):
    """Generation budget and limits for the page-reader extraction call."""

    max_tokens: int = 8192
    max_concurrency: int = 5
    char_budget: int = 24000
    pdf_max_pages_per_read: int = Field(12, ge=1)
    pdf_max_verbatim_chars: int = Field(40_000, ge=1_000)


class VerifyConfig(_Section):
    """Optional post-draft numerical verification pass (enabled for structural deep dives)."""

    enabled: bool = False
    max_rounds: int = 4


class FetchConfig(_Section):
    """Web retrieval timeouts, retries, and concurrency."""

    timeout_s: float = 30.0
    quick_timeout_s: float = 8.0
    attempts: int = Field(3, ge=1)
    backoff_s: float = 1.5
    query_concurrency: int = Field(5, ge=1)
    validate_concurrency: int = Field(8, ge=1)
    max_body_bytes: int = Field(10 * 1024 * 1024, ge=100_000)
    max_pdf_bytes: int = Field(35 * 1024 * 1024, ge=100_000)
    parse_timeout_s: float = Field(25.0, gt=0)
    pdf_parse_timeout_s: float = Field(60.0, gt=0)


class DataConfig(_Section):
    """HTTP timeouts and retry limits for market data providers."""

    connect_timeout_s: float = 10.0
    read_timeout_s: float = 60.0
    attempts: int = Field(4, ge=1)


class RuntimeConfig(_Section):
    """All runtime configuration sections after defaults/YAML/env merging."""

    generation: GenerationConfig = GenerationConfig()
    limits: LimitsConfig = LimitsConfig()
    backoff: BackoffConfig = BackoffConfig()
    recovery: RecoveryConfig = RecoveryConfig()
    reader: ReaderConfig = ReaderConfig()
    verify: VerifyConfig = VerifyConfig()
    fetch: FetchConfig = FetchConfig()
    data: DataConfig = DataConfig()


_RETIRED_SECTIONS = frozenset({"grounding", "probe", "jobs", "service", "delivery"})

_ENV_OVERRIDES: dict[str, tuple[str, str, Callable[[str], Any]]] = {
    "TR1_MAX_TOKENS": ("generation", "max_tokens", int),
    "TR1_PER_CALL_TIMEOUT_S": ("limits", "per_call_timeout_s", int),
    "TR1_RUN_TIMEOUT_S": ("limits", "run_timeout_s", int),
    "TR1_MAX_LLM_CALL_PER_RUN": ("limits", "max_rounds", int),
    "TR1_WRAP_UP_RESERVE_S": ("limits", "wrap_up_reserve_s", int),
    "TR1_CONTEXT_WINDOW": ("recovery", "context_window", int),
    "TR1_VERIFY": ("verify", "enabled", lambda v: v.strip().lower() in ("1", "true", "yes", "on")),
}


def _deep_merge(base: dict[str, Any], over: Mapping[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in over.items():
        if isinstance(v, Mapping) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _unknown_keys(
    given: Mapping[str, Any], known: Mapping[str, Any], prefix: str = ""
) -> list[str]:
    out: list[str] = []
    for k, v in given.items():
        if not prefix and k in _RETIRED_SECTIONS:
            continue
        if k not in known:
            out.append(f"{prefix}{k}")
        elif isinstance(v, Mapping) and isinstance(known[k], Mapping):
            out += _unknown_keys(v, known[k], f"{prefix}{k}.")
    return out


def load_runtime_config(
    *,
    env: Mapping[str, str] | None = None,
    overrides: Mapping[str, Any] | None = None,
    document: Mapping[str, Any] | None = None,
) -> RuntimeConfig:
    """Load runtime config applying defaults < YAML < overrides < environment variables."""
    if (
        env is None
        and overrides is None
        and document is None
        and (scoped_cfg := _scoped_config.get()) is not None
    ):
        return scoped_cfg
    env = os.environ if env is None else env
    merged = RuntimeConfig().model_dump()

    doc = document if document is not None else config_from_env(env)
    if doc and (yaml_runtime := doc.get("runtime")):
        if unknown := _unknown_keys(yaml_runtime, merged):
            raise ConfigurationError(f"Unknown runtime configuration fields: {', '.join(unknown)}.")
        filtered = {k: v for k, v in yaml_runtime.items() if k not in _RETIRED_SECTIONS}
        merged = _deep_merge(merged, filtered)
        try:
            RuntimeConfig.model_validate(merged)
        except ValidationError as error:
            raise validation_error(error, "runtime") from None

    if overrides:
        merged = _deep_merge(merged, overrides)

    for env_name, (section, key, cast) in _ENV_OVERRIDES.items():
        raw = env.get(env_name)
        if not raw:
            continue
        with contextlib.suppress(ValueError, TypeError):
            merged[section][key] = cast(raw)

    return RuntimeConfig(**merged)


_settled: tuple[tuple[Any, ...], RuntimeConfig] | None = None
_scoped_config: ContextVar[RuntimeConfig | None] = ContextVar("tr1_scoped_config", default=None)


@contextlib.contextmanager
def scoped(config: RuntimeConfig) -> Iterator[None]:
    """Bind an explicit runtime config for the current async/thread context."""
    token = _scoped_config.set(config)
    try:
        yield
    finally:
        _scoped_config.reset(token)


def runtime_config() -> RuntimeConfig:
    """Return the active scoped or cached runtime configuration."""
    if (scoped_cfg := _scoped_config.get()) is not None:
        return scoped_cfg
    global _settled
    key: tuple[Any, ...] = tuple(os.environ.get(name) for name in _ENV_OVERRIDES)
    if config_path := os.environ.get("TR1_CONFIG"):
        yaml_path = Path(config_path).expanduser()
        try:
            yaml_stamp = yaml_path.stat().st_mtime_ns
        except OSError:
            yaml_stamp = None
        key = (*key, yaml_path, yaml_stamp, tuple(sorted(os.environ.items())))
    if _settled is None or _settled[0] != key:
        _settled = (key, load_runtime_config())
    return _settled[1]
