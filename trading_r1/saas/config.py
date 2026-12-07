# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Configuration for the hosted multi-tenant Qua SaaS API and DBOS worker."""

from __future__ import annotations

import os
import secrets
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from trading_r1.providers.profiles import load_profiles
from trading_r1.state import credentials
from trading_r1.state.config_file import CONFIG_ENV, config_from_env, validation_error
from trading_r1.state.runtime_config import load_runtime_config

DEFAULT_PILOT_TOOLS: tuple[str, ...] = (
    "web.search",
    "web.visit",
    "web.compose_citations",
    "core.update_plan",
    "core.calc",
    "data.market.prices",
    "data.market.quotes",
    "data.market.news",
    "data.market.foreks_news",
    "data.market.aligned_prices",
    "data.market.bist",
    "data.market.bist_screen",
    "data.market.bist_sectors",
    "data.market.istfin_news",
    "data.market.istfin_disclosure",
    "data.market.istfin_filing_passage",
    "data.market.istfin_ratios",
    "data.market.bist_dossier",
    "data.market.news_radar",
    "data.macro.turkey",
    "compute.valuation.wacc",
    "compute.valuation.dcf",
    "compute.valuation.dcf_sensitivity",
    "compute.valuation.comps",
    "compute.valuation.lbo",
    "compute.modeling.three_statement",
    "compute.risk.correlation",
    "compute.risk.var",
    "compute.risk.beta",
    "compute.risk.volatility",
    "compute.risk.drawdown",
    "compute.risk.stress",
    "compute.statistics.descriptive",
    "compute.statistics.regression",
    "compute.derivatives.binomial",
    "compute.derivatives.black_scholes",
    "compute.derivatives.implied_vol",
    "compute.derivatives.position_greeks",
    "compute.fixed_income.bond",
    "compute.fixed_income.credit_ratios",
    "compute.fixed_income.credit_spread",
    "compute.fixed_income.horizon_return",
    "compute.fixed_income.yield_curve",
    "compute.portfolio.compare",
    "compute.portfolio.decomposition",
    "compute.portfolio.optimization",
    "compute.portfolio.performance",
    "compute.portfolio.rebalance",
    "compute.portfolio.review",
    "compute.technical.bollinger",
    "compute.technical.macd",
    "compute.technical.momentum",
    "compute.technical.moving_average",
    "compute.technical.rsi",
    "data.equity.comps",
    "data.equity.corporate_actions",
    "data.equity.digest",
    "data.equity.earnings",
    "data.equity.estimates",
    "data.equity.filings",
    "data.equity.fundamentals",
    "data.equity.ownership",
    "data.equity.ratios",
    "data.equity.reference",
    "data.macro.series",
    "data.macro.snapshot",
    "data.market.digest",
    "data.market.movers",
    "data.market.positioning",
    "data.market.rates",
    "data.market.sectors",
    "data.market.symbol_search",
    "data.market.vol_term_structure",
)

DEFAULT_WIKI_NEWS_FEEDS: tuple[str, ...] = (
    "https://www.foreks.com/rss",
    "https://www.foreks.com/sitemap-news.xml",
    "https://www.bloomberght.com/rss",
    "https://www.aa.com.tr/tr/rss/default?cat=ekonomi",
    "https://oilprice.com/rss/main",
    "https://www.cnbce.com/rss",
)

_CREDENTIAL_KEYS = (
    "OPENAI_API_KEY",
    "OPENAI_BASE_URL",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "TAURIC_API_KEY",
    "ISTFIN_API_KEY",
    "EVDS_API_KEY",
    "QUA_MODEL",
    "QUA_REASONING_EFFORT",
)


def _raw_env_map(
    env_file: Path | str | None = None, *, config_file: Path | str | None = None
) -> dict[str, str]:
    dotenv_vals: dict[str, str | None] = {}
    if env_file is not None:
        with Path(env_file).expanduser().open(encoding="utf-8-sig") as stream:
            dotenv_vals = dotenv_values(stream=stream)
    else:
        default_path = Path(".env")
        if default_path.is_file():
            with default_path.open(encoding="utf-8-sig") as stream:
                dotenv_vals = dotenv_values(stream=stream)
    merged = {k: v for k, v in dotenv_vals.items() if v is not None}
    merged.update(os.environ)
    if config_file is not None:
        merged[CONFIG_ENV] = str(Path(config_file).expanduser().resolve())
    return merged


def load_env_map(
    env_file: Path | str | None = None, *, config_file: Path | str | None = None
) -> dict[str, str]:
    """Load values from ``env_file`` (or ``.env`` in CWD), overlaid by ``os.environ``."""
    merged = _raw_env_map(env_file, config_file=config_file)
    return {**config_from_env(merged).get("env", {}), **merged}


def _default_static_dir() -> Path | None:
    candidate = Path(__file__).resolve().parents[2] / "web" / "dist"
    return candidate if candidate.is_dir() else None


class HostedConfig(BaseModel):
    """Explicit runtime configuration for hosted FastAPI and DBOS worker processes."""

    model_config = ConfigDict(extra="forbid")

    database_url: str = Field("", repr=False)
    migrator_database_url: str | None = Field(None, repr=False)
    worker_database_url: str | None = Field(None, repr=False)
    api_host: str = "127.0.0.1"
    api_port: int = Field(8080, ge=1, le=65535)

    session_secret: str = Field("", repr=False)
    cookie_name: str = "qua_session"
    cookie_secure: bool = True
    session_ttl_s: int = Field(86_400, ge=60)
    app_origin: str = "http://127.0.0.1:8080"

    firebase_project_id: str = ""
    firebase_api_key: str = ""
    firebase_auth_domain: str = ""
    dev_auth_enabled: bool = False

    engine_mode: Literal["research", "stub"] = "research"
    model_profile: str = "gpt"
    reader_profile: str | None = None
    council_reviewers: tuple[str, ...] = ()
    council_chairman: str | None = None
    enable_istfin: bool = False
    allowed_tools: tuple[str, ...] = DEFAULT_PILOT_TOOLS

    default_workspace_budget: int = Field(2_000_000, ge=0)
    per_run_token_limit: int | None = Field(None, ge=1)
    per_run_tool_limit: int = Field(30, ge=1)
    per_run_timeout_s: int = Field(600, ge=5)
    conservative_cancel_cost: int = Field(1_000, ge=0)

    queue_name: str = "qua_research"
    queue_concurrency: int = Field(8, ge=1)
    workspace_concurrency: int = Field(2, ge=1)
    wiki_refresh_queue: str = "qua_wiki_refresh"
    wiki_crawl_queue: str = "qua_wiki_crawl"
    wiki_refresh_concurrency: int = Field(4, ge=1)
    wiki_crawl_concurrency: int = Field(1, ge=1)
    wiki_crawl_enabled: bool = False
    wiki_news_feeds: tuple[str, ...] = DEFAULT_WIKI_NEWS_FEEDS
    wiki_news_poll_cron: str = "*/15 * * * *"
    wiki_periodic_fetch_cron: str = "30 18 * * 1-5"
    wiki_radar_cron: str = "30 9,18 * * 1-5"
    wiki_model_profile: str = "gpt"
    wiki_radar_model_profile: str | None = None
    executor_id: str = "qua-worker-1"
    cancel_poll_s: float = Field(0.5, gt=0.05)

    sse_poll_s: float = Field(0.25, gt=0.02)
    sse_max_stream_s: float = Field(300.0, gt=1.0)
    sse_heartbeat_s: float = Field(10.0, gt=0.5)
    sse_membership_check_s: float = Field(15.0, gt=0.5)

    static_dir: Path | None = Field(default_factory=_default_static_dir)
    provider_credentials: dict[str, str] = Field(default_factory=dict, repr=False)

    def effective_migrator_url(self) -> str:
        return self.migrator_database_url or self.database_url

    def effective_worker_url(self) -> str:
        return self.worker_database_url or self.database_url

    def effective_session_secret(self) -> str:
        if self.session_secret:
            return self.session_secret
        if self.dev_auth_enabled:
            return secrets.token_hex(32)
        raise ValueError("QUA_SAAS_SESSION_SECRET must be set when dev_auth_enabled is false")

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        *,
        env_file: Path | str | None = None,
        config_file: Path | str | None = None,
    ) -> HostedConfig:
        src = _raw_env_map(env_file, config_file=config_file) if env is None else dict(env)
        if config_file is not None:
            src[CONFIG_ENV] = str(Path(config_file).expanduser().resolve())
        references: set[str] = set()
        document = config_from_env(src, references=references)
        src = {**document.get("env", {}), **src}
        if src.get(CONFIG_ENV):
            load_runtime_config(env=src)
        values = dict(document.get("saas", {}))
        # Accept existing YAML files after removing full-article fetching and LLM briefs.
        for retired in (
            "wiki_news_fetch_bodies",
            "wiki_article_model_profile",
            "wiki_briefs_queue",
            "wiki_briefs_concurrency",
            "wiki_brief_model_profile",
            "wiki_cluster_model_profile",
            "wiki_news_tier2_enabled",
            "wiki_platform_daily_token_budget",
        ):
            values.pop(retired, None)
        aliases = {
            "dev_auth_enabled": "QUA_SAAS_DEV_AUTH",
            "default_workspace_budget": "QUA_SAAS_DEFAULT_BUDGET",
            "queue_name": "QUA_SAAS_QUEUE",
        }
        for name in cls.model_fields:
            # This legacy field does not set the hosted per-run workspace quota reservation.
            if name in {"provider_credentials", "per_run_token_limit"}:
                continue
            env_name = aliases.get(name, f"QUA_SAAS_{name.upper()}")
            if (raw := src.get(env_name)) is None or not raw.strip():
                continue
            if name in {"allowed_tools", "wiki_news_feeds", "council_reviewers"}:
                values[name] = [part.strip() for part in raw.split(",") if part.strip()]
            elif name == "static_dir":
                values[name] = Path(raw.strip()).expanduser()
            else:
                values[name] = raw.strip().lower() if name == "engine_mode" else raw.strip()
        creds = {
            k: v for k, v in src.items() if v and (k in _CREDENTIAL_KEYS or k.startswith("TR1_"))
        }
        # Background scopes re-read YAML and need its non-SaaS referenced environment values.
        creds.update(
            {
                name: src[name]
                for name in references
                if src.get(name) and not name.startswith("QUA_SAAS_")
            }
        )
        if creds.get("TR1_PROVIDERS_CONFIG", "").strip() or creds.get(CONFIG_ENV):
            with credentials.scoped(creds):
                profiles = load_profiles(env=src)
            for profile in profiles.values():
                if profile.api_key_env and (key := src.get(profile.api_key_env)):
                    creds[profile.api_key_env] = key
        try:
            configured = cls.model_validate(values)
        except ValidationError as error:
            raise validation_error(error, "SaaS") from None
        if configured.council_reviewers or configured.council_chairman:
            with credentials.scoped(creds):
                available_profiles = load_profiles(env=src)
            missing = [
                name
                for name in (
                    *configured.council_reviewers,
                    *((configured.council_chairman,) if configured.council_chairman else ()),
                )
                if name not in available_profiles
            ]
            if missing:
                raise ValueError(
                    f"Unknown council profile(s) in SaaS configuration: {', '.join(missing)}."
                )
        merged_creds = {
            **configured.provider_credentials,
            **{k: v for k, v in creds.items() if v},
        }
        return configured.model_copy(update={"provider_credentials": merged_creds})
