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

    @property
    def due(self) -> bool:
        return not self.fresh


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
            required_close = _latest_close(local_now)
            if last_checked_at < required_close:
                return FreshnessDecision(False, "expired", age_s)
            if (
                covered_through is None
                or covered_through.astimezone(_ISTANBUL).date() < required_close.date()
            ):
                return FreshnessDecision(False, "missing_latest_session", age_s)
            fresh = True
        case (
            "financial_statements"
            | "profile"
            | "isin"
            | "holders"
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
        case "index_components":
            fresh = age_s < 86_400
        case _:
            return FreshnessDecision(False, "unknown_data_family", age_s)
    return FreshnessDecision(True, "fresh") if fresh else FreshnessDecision(False, "expired", age_s)


def is_coverage_usable(
    data_family: str,
    row: Mapping[str, Any],
    *,
    now: datetime,
    force_refresh: bool = False,
) -> FreshnessDecision:
    """Check whether stored coverage is fresh and ok for serving facts."""
    decision = is_coverage_fresh(
        data_family,
        row.get("last_checked_at"),
        now=now,
        covered_through=row.get("covered_through"),
        invalidated_at=row.get("invalidated_at"),
        status=row.get("status", "ok"),
        force_refresh=force_refresh,
    )
    if (
        not decision.fresh
        and not force_refresh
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
    force_refresh: bool = False,
) -> FreshnessDecision:
    """Check whether another provider fetch attempt is due, including error retry backoff."""
    last_checked_at = row.get("last_checked_at")
    if last_checked_at is None:
        return FreshnessDecision(False, "unchecked")
    age_s = max(0.0, (now.astimezone(UTC) - last_checked_at.astimezone(UTC)).total_seconds())
    if force_refresh:
        return FreshnessDecision(False, "force_refresh", age_s)
    invalidated_at = row.get("invalidated_at")
    if invalidated_at is not None and invalidated_at >= last_checked_at:
        return FreshnessDecision(False, "invalidated", age_s)
    status = row.get("status", "ok")
    if status == "error":
        return FreshnessDecision(
            age_s < ERROR_RETRY_INTERVAL_S,
            "error_backoff" if age_s < ERROR_RETRY_INTERVAL_S else "error_retry_due",
            age_s,
        )
    if status == "partial":
        cursor = row.get("cursor_state")
        if isinstance(cursor, Mapping) and cursor.get("next_cursor") is not None:
            return FreshnessDecision(False, "partial_resume", age_s)
        return FreshnessDecision(
            age_s < ERROR_RETRY_INTERVAL_S,
            "partial_backoff" if age_s < ERROR_RETRY_INTERVAL_S else "partial_retry_due",
            age_s,
        )
    return is_coverage_usable(data_family, row, now=now)
