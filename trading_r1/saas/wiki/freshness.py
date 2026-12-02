# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Coverage freshness policy for BIST source data."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

_ISTANBUL = ZoneInfo("Europe/Istanbul")
_OPEN = time(10)
_DISCLOSURE_CLOSE = time(18)
_SESSION_CLOSE = time(18, 15)
ERROR_RETRY_INTERVAL_S = 900


@dataclass(frozen=True)
class FreshnessDecision:
    fresh: bool
    reason: str
    stale_age_s: float | None = None


@dataclass(frozen=True)
class RefreshDecision:
    due: bool
    reason: str
    age_s: float | None = None


def _latest_close(local_now: datetime) -> datetime:
    day = local_now.date()
    if local_now.time() < _SESSION_CLOSE:
        day -= timedelta(days=1)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return datetime.combine(day, _SESSION_CLOSE, _ISTANBUL)


def is_coverage_fresh(
    data_family: str,
    last_checked_at: datetime | None,
    *,
    now: datetime,
    covered_through: datetime | None = None,
    invalidated_at: datetime | None = None,
    intraday: bool = False,
    status: str = "ok",
    force_refresh: bool = False,
) -> FreshnessDecision:
    """Evaluate a coverage row at an explicit timezone-aware time."""
    if last_checked_at is None:
        return FreshnessDecision(False, "unchecked")

    age_s = max(0.0, (now.astimezone(UTC) - last_checked_at.astimezone(UTC)).total_seconds())
    if force_refresh:
        return FreshnessDecision(False, "force_refresh", age_s)
    if invalidated_at is not None and invalidated_at >= last_checked_at:
        return FreshnessDecision(False, "invalidated", age_s)
    if status != "ok":
        return FreshnessDecision(False, status, age_s)

    local_now = now.astimezone(_ISTANBUL)
    match data_family:
        case "kap_disclosures":
            trading = local_now.weekday() < 5 and _OPEN <= local_now.time() < _DISCLOSURE_CLOSE
            fresh = age_s < (900 if trading else 3600)
        case "daily_prices" | "daily_ratios":
            if intraday:
                fresh = age_s < 900
            else:
                required_close = _latest_close(local_now)
                if last_checked_at < required_close:
                    return FreshnessDecision(False, "expired", age_s)
                if (
                    covered_through is None
                    or covered_through.astimezone(_ISTANBUL).date() < required_close.date()
                ):
                    return FreshnessDecision(False, "missing_latest_session", age_s)
                fresh = True
        case "financial_statements":
            fresh = age_s < 7 * 86_400
        case "istfin_ratios":
            fresh = age_s < 86_400
        case (
            "profile"
            | "isin"
            | "holders"
            | "analyst_targets"
            | "dividends"
            | "capital_changes"
            | "corporate_actions"
            | "income_statement"
            | "balance_sheet"
            | "cash_flow"
        ):
            fresh = age_s < 7 * 86_400
        case "istfin_disclosure":
            fresh = True
        case "index_roster":
            fresh = age_s < 86_400
        case "news_feed":
            fresh = age_s < 900
        case _:
            return FreshnessDecision(False, "unknown_data_family", age_s)
    return FreshnessDecision(True, "fresh") if fresh else FreshnessDecision(False, "expired", age_s)


def is_coverage_usable(
    data_family: str,
    row: Mapping[str, Any],
    *,
    now: datetime,
    intraday: bool = False,
    force_refresh: bool = False,
) -> FreshnessDecision:
    """Check whether stored coverage is fresh and ok for serving facts or rankings."""
    decision = is_coverage_fresh(
        data_family,
        row.get("last_checked_at"),
        now=now,
        covered_through=row.get("covered_through"),
        invalidated_at=row.get("invalidated_at"),
        intraday=intraday,
        status=row.get("status", "ok"),
        force_refresh=force_refresh,
    )
    if (
        not decision.fresh
        and not force_refresh
        and not intraday
        and data_family in ("daily_prices", "daily_ratios")
        and row.get("status") == "partial"
        and row.get("error_code") == "missing_latest_session"
        and row.get("last_checked_at") is not None
        and row.get("covered_through") is not None
    ):
        last_checked = row["last_checked_at"].astimezone(UTC)
        covered_day = row["covered_through"].astimezone(_ISTANBUL).date()
        required_day = _latest_close(now.astimezone(_ISTANBUL)).date()
        age_s = max(0.0, (now.astimezone(UTC) - last_checked).total_seconds())
        invalidated = row.get("invalidated_at")
        if (
            (invalidated is None or invalidated < row["last_checked_at"])
            and age_s < 6 * 3600
            and 0 <= (required_day - covered_day).days <= 3
        ):
            return FreshnessDecision(True, "holiday_grace", age_s)
    return decision


def is_refresh_due(
    data_family: str,
    row: Mapping[str, Any],
    *,
    now: datetime,
    intraday: bool = False,
    force_refresh: bool = False,
) -> RefreshDecision:
    """Check whether another provider fetch attempt is due, including error retry backoff."""
    last_checked_at = row.get("last_checked_at")
    if last_checked_at is None:
        return RefreshDecision(True, "unchecked")
    age_s = max(0.0, (now.astimezone(UTC) - last_checked_at.astimezone(UTC)).total_seconds())
    if force_refresh:
        return RefreshDecision(True, "force_refresh", age_s)
    invalidated_at = row.get("invalidated_at")
    if invalidated_at is not None and invalidated_at >= last_checked_at:
        return RefreshDecision(True, "invalidated", age_s)
    status = row.get("status", "ok")
    if status == "error":
        if age_s >= ERROR_RETRY_INTERVAL_S:
            return RefreshDecision(True, "error_retry_due", age_s)
        return RefreshDecision(False, "error_backoff", age_s)
    if status == "partial":
        cursor = row.get("cursor_state")
        if isinstance(cursor, Mapping) and cursor.get("next_cursor") is not None:
            return RefreshDecision(True, "partial_resume", age_s)
        if age_s >= ERROR_RETRY_INTERVAL_S:
            return RefreshDecision(True, "partial_retry_due", age_s)
        return RefreshDecision(False, "partial_backoff", age_s)
    usable = is_coverage_usable(data_family, row, now=now, intraday=intraday)
    return RefreshDecision(not usable.fresh, usable.reason, usable.stale_age_s)
