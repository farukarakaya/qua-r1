# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Map supported KAP financial tables to cumulative, attributable TRY inputs."""

import calendar
from datetime import date
from typing import Literal

from trading_r1.tools.compute.valuation.historical import Filing

_SCOPES = {"Konsolide": "consolidated", "Konsolide Olmayan": "standalone"}
_BALANCE_ROLES = ("general_role_210015", "general_role_310000", "general_role_520003")
_INCOME_ROLES = ("general_role_310000", "general_role_520003")


def _scope(detail: dict) -> str:
    headers = {r["label"]: r["value"] for r in detail["content"] if r["type"] == "row"}
    scope = _SCOPES.get(headers.get("Finansal Tablo Niteliği"))
    if headers.get("Sunum Para Birimi") != "TL" or scope is None:
        raise ValueError("Unsupported KAP currency, scale or consolidation scope.")
    return scope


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


def _filing(
    detail: dict,
    *,
    basis: str,
    sector: Literal["industrial", "financial"],
    column: Literal["value", "previous"],
    roles: tuple[str, ...],
    period: date,
    scope: str,
) -> Filing:
    facts: dict[str, set[str]] = {}
    for block in detail["content"]:
        if block["type"] != "fact" or block["role"] not in roles:
            continue
        value = block.get(column)
        if value is not None:
            facts.setdefault(block["label"], set()).add(value)
    if column == "previous" and not facts:
        raise ValueError("KAP statement has no prior-period values.")

    def total(*names: str) -> float | None:
        if not all(name in facts for name in names):
            return None
        if any(len(facts[name]) != 1 for name in names):
            raise ValueError("Ambiguous KAP value.")
        return sum(float(next(iter(facts[name]))) for name in names)

    consolidated = scope == "consolidated"
    balance = roles == _BALANCE_ROLES
    debt = cash = None
    if balance:
        debt = total(
            "kap-fr_CurrentBorowings",
            "kap-fr_CurrentPortionOfNoncurrentBorrowings",
            "ifrs-full_LongtermBorrowings",
        )
        cash = total("ifrs-full_CashAndCashEquivalents")
    return Filing(
        source=detail["url"] if balance else f"{detail['url']}#comparative",
        period=period,
        published_at=detail["published_at"],
        basis=basis,
        sector=sector,
        scope=scope,
        equity=(
            total(
                "ifrs-full_EquityAttributableToOwnersOfParent"
                if consolidated
                else "ifrs-full_Equity"
            )
            if balance
            else None
        ),
        earnings=total(
            "ifrs-full_ProfitLossAttributableToOwnersOfParent"
            if consolidated
            else "ifrs-full_ProfitLoss"
        ),
        sales=total("ifrs-full_Revenue"),
        ebitda=total(
            "ifrs-full_ProfitLossFromOperatingActivities",
            "ifrs-full_AdjustmentsForDepreciationAndAmortisationExpense",
        ),
        net_debt=debt - cash if debt is not None and cash is not None else None,
        eps=total("ifrs-full_BasicEarningsLossPerShareFromContinuingOperations"),
    )


def filing_from_kap(
    detail: dict, *, basis: str, sector: Literal["industrial", "financial"]
) -> Filing:
    return _filing(
        detail,
        basis=basis,
        sector=sector,
        column="value",
        roles=_BALANCE_ROLES,
        period=_period(detail, False),
        scope=_scope(detail),
    )


def comparative_filing_from_kap(
    detail: dict, *, basis: str, sector: Literal["industrial", "financial"]
) -> Filing:
    """Prior-period income column, published as part of the current KAP filing."""
    return _filing(
        detail,
        basis=basis,
        sector=sector,
        column="previous",
        roles=_INCOME_ROLES,
        period=_period(detail, True),
        scope=_scope(detail),
    )
