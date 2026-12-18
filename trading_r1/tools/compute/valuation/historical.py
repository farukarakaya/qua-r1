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


def _ttm(
    visible: dict[date, Filing], anchor: Filing, end: date
) -> tuple[dict[str, float | None] | None, list[Filing]]:
    """Trailing values for a period end from calendar-year cumulative statements."""
    current = visible.get(end)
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
    annual = visible.get(date(end.year - 1, 12, 31))
    prior = visible.get(_year_before(end))
    if annual is None or prior is None:
        return None, []
    used = (annual, prior, current)
    if any(
        (f.scope, f.basis, f.sector) != (anchor.scope, anchor.basis, anchor.sector) for f in used
    ):
        return None, []
    values = {}
    for name in _INCOME:
        av, pv, yv = (getattr(f, name) for f in used)
        values[name] = av + yv - pv if None not in (av, pv, yv) else None
    return values, [prior, annual, current]


def multiples(
    price: Close | MarketValue, filings: list[Filing], capital: list[ShareCount | CapitalChange]
) -> dict:
    at = price.at.astimezone(_ISTANBUL)
    day = at.date()
    visible = {}
    for filing in sorted(filings, key=lambda f: f.published_at):
        if filing.published_at <= at and filing.period <= day:
            visible[filing.period] = filing
    shares = max(
        (s for s in capital if s.published_at <= at and s.effective <= day),
        key=lambda s: (s.effective, s.published_at),
        default=None,
    )
    current = visible[max(visible)] if visible else None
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
        trailing, components = _ttm(visible, current, current.period)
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
        prior_ttm, prior_components = _ttm(visible, current, _year_before(current.period))
        previous = prior_ttm["eps"] if prior_ttm is not None else None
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
