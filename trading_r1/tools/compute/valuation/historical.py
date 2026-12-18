# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Point-in-time multiples from calendar-year, cumulative TRY statements and raw closes."""

from datetime import date
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

_ISTANBUL = ZoneInfo("Europe/Istanbul")
_INCOME = ("earnings", "sales", "ebitda", "eps")


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, str_strip_whitespace=True)
    source: str = Field(min_length=1)


class Filing(Evidence):
    period: date
    published_at: AwareDatetime
    basis: str = Field(min_length=1)
    scope: Literal["consolidated", "standalone"]
    sector: Literal["industrial", "financial"]
    equity: float | None = None
    earnings: float | None = None
    sales: float | None = None
    ebitda: float | None = None
    net_debt: float | None = None
    # Cumulative year-to-date basic earnings per share from continuing operations.
    eps: float | None = None
    # Prior fiscal year-end attributable equity disclosed inside this filing (point-in-time).
    prior_year_end_equity: float | None = None

    @field_validator("period")
    @classmethod
    def quarter_end(cls, day: date) -> date:
        if (day.month, day.day) not in {(3, 31), (6, 30), (9, 30), (12, 31)}:
            raise ValueError("Expected a calendar quarter end.")
        return day


class ShareCount(Evidence):
    effective: date
    published_at: AwareDatetime
    shares: float = Field(gt=0)


class CapitalChange(Evidence):
    """Post-action paid-in capital, with independently verified share terms."""

    effective: date = Field(alias="Date")
    published_at: AwareDatetime
    paid_in: float = Field(alias="Capital", gt=0)
    nominal_try: float = Field(gt=0)
    treasury_shares: float = Field(ge=0)

    @property
    def shares(self) -> float | None:
        issued = self.paid_in / self.nominal_try
        if not issued.is_integer() or issued <= self.treasury_shares:
            return None
        return issued - self.treasury_shares


class MarketValue(Evidence):
    at: AwareDatetime
    market_cap_try: float = Field(gt=0)


class Close(Evidence):
    at: AwareDatetime
    unadjusted_try: float = Field(gt=0)


def _year_before(day: date) -> date:
    return day.replace(year=day.year - 1)


def _is_comparative(filing: Filing) -> bool:
    return filing.source.endswith("#comparative")


def _select_scope(visible_all: list[Filing]) -> str | None:
    if not visible_all:
        return None
    primaries = [f for f in visible_all if not _is_comparative(f)]
    pool = primaries or visible_all
    if any(f.scope == "consolidated" for f in pool):
        return "consolidated"
    return pool[-1].scope


def _ttm(
    primary: dict[date, Filing],
    latest: dict[date, Filing],
    by_basis: dict[tuple[str, date], Filing],
    anchor: Filing,
    end: date,
) -> tuple[dict[str, float | None] | None, list[Filing]]:
    """Trailing values for a period end from calendar-year cumulative statements."""
    current = by_basis.get((anchor.basis, end)) or latest.get(end)
    if current is None:
        return None, []
    if end.month == 12:
        if (current.scope, current.basis, current.sector) != (
            anchor.scope,
            anchor.basis,
            anchor.sector,
        ):
            return None, []
        return {name: getattr(current, name) for name in _INCOME}, [current]

    annual_end = date(end.year - 1, 12, 31)
    prior_end = _year_before(end)
    annual = (
        by_basis.get((anchor.basis, annual_end))
        or primary.get(annual_end)
        or latest.get(annual_end)
    )
    prior = by_basis.get((anchor.basis, prior_end)) or latest.get(prior_end)
    if annual is None or prior is None:
        return None, []
    if any(
        (f.scope, f.basis, f.sector) != (anchor.scope, anchor.basis, anchor.sector)
        for f in (prior, current)
    ):
        return None, []

    if (annual.scope, annual.basis, annual.sector) == (
        anchor.scope,
        anchor.basis,
        anchor.sector,
    ):
        factor = 1.0
    elif (
        (annual.scope, annual.sector) == (anchor.scope, anchor.sector)
        and current.prior_year_end_equity is not None
        and current.prior_year_end_equity > 0
        and annual.equity is not None
        and annual.equity > 0
    ):
        # Strictly point-in-time restatement ratio disclosed in current's balance sheet.
        factor = current.prior_year_end_equity / annual.equity
    else:
        return None, []

    values = {}
    for name in _INCOME:
        av, pv, yv = (getattr(f, name) for f in (annual, prior, current))
        values[name] = factor * av + yv - pv if None not in (av, pv, yv) else None
    return values, [prior, annual, current]


def _prior_ttm_eps(
    primary: dict[date, Filing],
    latest: dict[date, Filing],
    by_basis: dict[tuple[str, date], Filing],
    current: Filing,
) -> tuple[float | None, list[Filing]]:
    prior_end = _year_before(current.period)
    direct, components = _ttm(primary, latest, by_basis, current, prior_end)
    if direct is not None and direct["eps"] is not None:
        return direct["eps"], components
    if current.period.month == 12:
        return None, []
    prev_anchor = primary.get(prior_end)
    prior_comp = by_basis.get((current.basis, prior_end))
    if prev_anchor is None or prior_comp is None:
        return None, []
    prev_ttm, prev_components = _ttm(primary, latest, by_basis, prev_anchor, prior_end)
    if prev_ttm is None or prev_ttm["eps"] is None:
        return None, []
    if (
        prev_anchor.eps is None
        or prior_comp.eps is None
        or prev_anchor.eps <= 0
        or prior_comp.eps <= 0
    ):
        return None, []
    # Rebase prior-year TTM EPS to current's basis and share count via current's comparative.
    rebase = prior_comp.eps / prev_anchor.eps
    return prev_ttm["eps"] * rebase, prev_components


def multiples(
    price: Close | MarketValue, filings: list[Filing], capital: list[ShareCount | CapitalChange]
) -> dict:
    at = price.at.astimezone(_ISTANBUL)
    day = at.date()
    visible_all = [
        filing
        for filing in sorted(filings, key=lambda f: f.published_at)
        if filing.published_at <= at and filing.period <= day
    ]
    scope = _select_scope(visible_all)
    scoped = [f for f in visible_all if f.scope == scope] if scope else []

    latest: dict[date, Filing] = {}
    primary: dict[date, Filing] = {}
    by_basis: dict[tuple[str, date], Filing] = {}
    for filing in scoped:
        latest[filing.period] = filing
        by_basis[(filing.basis, filing.period)] = filing
        if not _is_comparative(filing):
            primary[filing.period] = filing

    shares = max(
        (s for s in capital if s.published_at <= at and s.effective <= day),
        key=lambda s: (s.effective, s.published_at),
        default=None,
    )
    anchor_pool = primary or latest
    current = anchor_pool[max(anchor_pool)] if anchor_pool else None
    inputs = [price]
    if isinstance(price, Close) and shares:
        inputs.append(shares)
    if current:
        inputs.append(current)
    values = dict.fromkeys(("pe", "pb", "evSales", "evEbitda", "peg"))
    cap = (
        price.market_cap_try
        if isinstance(price, MarketValue)
        else (price.unadjusted_try * shares.shares if shares and shares.shares else None)
    )
    if cap and current:
        trailing, components = _ttm(primary, latest, by_basis, current, current.period)
        if current.period.month != 12 and components:
            inputs.extend([components[1], components[0]])

        def ttm(field: str) -> float | None:
            return trailing[field] if trailing is not None else None

        def ratio(top: float, bottom: float | None) -> float | None:
            return top / bottom if top > 0 and bottom and bottom > 0 else None

        values["pe"] = ratio(cap, ttm("earnings"))
        values["pb"] = ratio(cap, current.equity)
        if current.sector == "industrial" and current.net_debt is not None:
            ev = cap + current.net_debt
            values["evSales"] = ratio(ev, ttm("sales"))
            values["evEbitda"] = ratio(ev, ttm("ebitda"))
        eps = ttm("eps")
        previous, prior_components = _prior_ttm_eps(primary, latest, by_basis, current)
        if values["pe"] and eps and previous and eps > previous > 0:
            values["peg"] = ratio(values["pe"], 100 * (eps / previous - 1))
            inputs.extend(prior_components)

    return {
        "day": day.isoformat(),
        "values": values,
        "as_of_quarter": current.period.strftime("%Y-%m") if current else None,
        "as_of_source": current.source if current else None,
        "inputs": [record.model_dump(mode="json", by_alias=True) for record in inputs],
    }
