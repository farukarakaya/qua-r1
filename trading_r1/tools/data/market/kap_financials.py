# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Map supported KAP financial tables to cumulative, attributable TRY inputs."""

import calendar
from dataclasses import dataclass
from datetime import date
from typing import Literal

from trading_r1.tools.compute.valuation.historical import Filing

_SCOPES = {"Konsolide": "consolidated", "Konsolide Olmayan": "standalone"}
_SCALES = {"TL": 1.0, "1.000 TL": 1_000.0, "1.000.000 TL": 1_000_000.0}


@dataclass(frozen=True)
class _Taxonomy:
    balance_role: str
    income_role: str
    cashflow_role: str | None
    sector: Literal["industrial", "financial"]

    @property
    def all_roles(self) -> tuple[str, ...]:
        roles = [self.balance_role, self.income_role]
        if self.cashflow_role:
            roles.append(self.cashflow_role)
        return tuple(roles)

    @property
    def income_roles(self) -> tuple[str, ...]:
        return (self.income_role, self.cashflow_role) if self.cashflow_role else (self.income_role,)


# Ordered from most specific (brokerage/holding/bank/finance/insurance) to general corporate.
_TAXONOMIES = (
    _Taxonomy("general_role_210015", "general_role_310003", "general_role_520003", "financial"),
    _Taxonomy("general_role_210015", "general_role_310000", "general_role_520003", "industrial"),
    _Taxonomy("holding_role_210015", "holding_role_310004", "holding_role_520003", "financial"),
    _Taxonomy("banks_role_210011", "banks_role_310017", None, "financial"),
    _Taxonomy("finance_role_210014", "finance_role_310020", None, "financial"),
    _Taxonomy("insurance_role_210004", "insurance_role_310010", None, "financial"),
)


def detect_taxonomy(detail: dict) -> _Taxonomy:
    roles = {
        block.get("role") for block in detail.get("content") or () if block.get("type") == "fact"
    }
    for spec in _TAXONOMIES:
        if spec.balance_role in roles and spec.income_role in roles:
            return spec
    for spec in _TAXONOMIES:
        if spec.balance_role in roles or spec.income_role in roles:
            return spec
    raise ValueError("Unsupported KAP financial statement taxonomy.")


def _headers(detail: dict) -> tuple[str, float]:
    headers = {r["label"]: r["value"] for r in detail["content"] if r["type"] == "row"}
    scope = _SCOPES.get(headers.get("Finansal Tablo Niteliği"))
    scale = _SCALES.get(headers.get("Sunum Para Birimi"))
    if scale is None or scope is None:
        raise ValueError("Unsupported KAP currency, scale or consolidation scope.")
    return scope, scale


def _period(detail: dict, previous: bool) -> date:
    if detail["type"] != "FR" or detail["quarter"] not in (1, 2, 3, 4):
        raise ValueError("Expected a KAP financial statement with a reporting period.")
    year = detail["year"] - previous
    month = detail["quarter"] * 3
    period = date(year, month, calendar.monthrange(year, month)[1])
    label = "Önceki Dönem" if previous else "Cari Dönem"
    if not any(
        f"{label} 01.01.{year} - {period:%d.%m.%Y}" in r["value"]
        for r in detail["content"]
        if r["type"] == "row"
    ):
        raise ValueError("Unverified calendar-year income period.")
    return period


def _has_prior_year_end_balance(detail: dict) -> bool:
    year = detail["year"] - 1
    marker = f"Önceki Dönem 31.12.{year}"
    return any(marker in r["value"] for r in detail["content"] if r["type"] == "row")


def _collect(
    detail: dict, roles: tuple[str, ...], column: Literal["value", "previous"]
) -> dict[str, set[str]]:
    facts: dict[str, set[str]] = {}
    for block in detail["content"]:
        if block["type"] != "fact" or block.get("role") not in roles:
            continue
        value = block.get(column)
        if value is not None:
            facts.setdefault(block["label"], set()).add(value)
    return facts


def _total(facts: dict[str, set[str]], *names: str) -> float | None:
    if not all(name in facts for name in names):
        return None
    if any(len(facts[name]) != 1 for name in names):
        raise ValueError("Ambiguous KAP value.")
    return sum(float(next(iter(facts[name]))) for name in names)


def _attributable_equity(
    facts: dict[str, set[str]], *, consolidated: bool, scale: float
) -> float | None:
    if consolidated:
        direct = _total(facts, "ifrs-full_EquityAttributableToOwnersOfParent")
        if direct is not None:
            return direct * scale
        total_eq = _total(facts, "ifrs-full_Equity")
        nci = _total(facts, "ifrs-full_NoncontrollingInterests")
        if total_eq is not None and nci is not None:
            return (total_eq - nci) * scale
        return None
    standalone_eq = _total(facts, "ifrs-full_Equity")
    return standalone_eq * scale if standalone_eq is not None else None


def _scaled(value: float | None, scale: float) -> float | None:
    return value * scale if value is not None else None


def _filing(
    detail: dict,
    *,
    basis: str,
    sector: Literal["industrial", "financial"] | None,
    column: Literal["value", "previous"],
    balance: bool,
    period: date,
) -> Filing:
    taxonomy = detect_taxonomy(detail)
    resolved_sector = sector or taxonomy.sector
    scope, scale = _headers(detail)
    roles = taxonomy.all_roles if balance else taxonomy.income_roles
    facts = _collect(detail, roles, column)
    if column == "previous" and not facts:
        raise ValueError("KAP statement has no prior-period values.")

    consolidated = scope == "consolidated"
    debt = cash = None
    if balance and resolved_sector == "industrial":
        debt = _total(
            facts,
            "kap-fr_CurrentBorowings",
            "kap-fr_CurrentPortionOfNoncurrentBorrowings",
            "ifrs-full_LongtermBorrowings",
        )
        cash = _total(facts, "ifrs-full_CashAndCashEquivalents")

    prior_year_end_equity = None
    if balance and period.month != 12 and _has_prior_year_end_balance(detail):
        prev_bs = _collect(detail, (taxonomy.balance_role,), "previous")
        prior_year_end_equity = _attributable_equity(
            prev_bs, consolidated=consolidated, scale=scale
        )

    earnings = _total(
        facts,
        "ifrs-full_ProfitLossAttributableToOwnersOfParent"
        if consolidated
        else "ifrs-full_ProfitLoss",
    )
    if earnings is None and not consolidated:
        earnings = _total(facts, "ifrs-full_ProfitLossAttributableToOwnersOfParent")

    eps = _total(facts, "ifrs-full_BasicEarningsLossPerShareFromContinuingOperations")
    if eps is None:
        eps = _total(facts, "ifrs-full_BasicEarningsLossPerShare")

    return Filing(
        source=detail["url"] if balance else f"{detail['url']}#comparative",
        period=period,
        published_at=detail["published_at"],
        basis=basis,
        sector=resolved_sector,
        scope=scope,
        equity=(
            _attributable_equity(
                _collect(detail, (taxonomy.balance_role,), "value"),
                consolidated=consolidated,
                scale=scale,
            )
            if balance
            else None
        ),
        prior_year_end_equity=prior_year_end_equity,
        earnings=_scaled(earnings, scale),
        sales=_scaled(_total(facts, "ifrs-full_Revenue"), scale),
        ebitda=_scaled(
            _total(
                facts,
                "ifrs-full_ProfitLossFromOperatingActivities",
                "ifrs-full_AdjustmentsForDepreciationAndAmortisationExpense",
            ),
            scale,
        ),
        net_debt=_scaled(debt - cash, scale) if debt is not None and cash is not None else None,
        eps=eps,
    )


def filing_from_kap(
    detail: dict, *, basis: str, sector: Literal["industrial", "financial"] | None = None
) -> Filing:
    return _filing(
        detail,
        basis=basis,
        sector=sector,
        column="value",
        balance=True,
        period=_period(detail, False),
    )


def comparative_filing_from_kap(
    detail: dict, *, basis: str, sector: Literal["industrial", "financial"] | None = None
) -> Filing:
    """Prior-period income column, published as part of the current KAP filing."""
    return _filing(
        detail,
        basis=basis,
        sector=sector,
        column="previous",
        balance=False,
        period=_period(detail, True),
    )
