# SPDX-License-Identifier: Apache-2.0

"""BIST datasets whose native fields do not match the Tauric equity schemas."""

from __future__ import annotations

import datetime as dt
import json
import math
import re
import unicodedata
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat

from trading_r1.contract.spec import Output, Provenance, Result, ToolError, ToolSpec, hint
from trading_r1.tools.data import bist
from trading_r1.tools.data.common import Symbol
from trading_r1.tools.data.wiki_port import current_wiki_port

_STATEMENTS = {
    "balance_sheet": "get_balance_sheet",
    "income_statement": "get_income_stmt",
    "cash_flow": "get_cashflow",
}
NET_INCOME_LABELS = (
    "ana ortaklik paylari",
    "ana ortakliga ait net donem kari zarari",
    "net donem kari zarari",
    "donem net kari zarari",
    "net income",
)
OPERATING_CASH_FLOW_LABELS = (
    "isletme faaliyetlerinden kaynaklanan net nakit",
    "isletme faaliyetlerinden nakit akislari",
    "operating cash flow",
)
_CACHEABLE_DATASETS = frozenset(
    {
        "profile",
        "isin",
        "balance_sheet",
        "income_statement",
        "cash_flow",
        "dividends",
        "capital_changes",
        "corporate_actions",
        "holders",
    }
)
_IS = "İş Yatırım via borsapy"
_KAP = "KAP via borsapy"
_PROPERTIES = {
    "dividends": ("dividends", _IS),
    "capital_changes": ("splits", _IS),
    "holders": ("major_holders", _IS),
    "etf_holders": ("etf_holders", "TradingView via borsapy"),
    "filing_calendar": ("calendar", _KAP),
    "recommendation": ("recommendations", _IS),
    "recommendation_summary": ("recommendations_summary", "Hedef Fiyat via borsapy"),
    "isin": ("isin", "borsapy ISIN provider"),
}
_NOTES = {
    "dividends": "Provider-reported amounts in TRY per share; not adjusted here for later splits.",
    "capital_changes": "Native paid rights and bonus capital percentages, not split multipliers.",
    "corporate_actions": (
        "Latest dividends and capital changes by action date. Dividend amounts are in TRY per "
        "share and not adjusted here for later splits. BIST price returns exclude cash dividends. "
        "Verify with KAP for dates, approvals, installments and payment status. "
        "Unresolved amounts and dates are unknown, not zero."
    ),
    "filing_calendar": "Expected KAP filing windows, not confirmed earnings dates.",
    "disclosure": "Text from the KAP disclosure page; attachments are not included.",
    "screener": "Provider-native columns. Use data.market.bist_screen for typed USD screening.",
}


class BistDataRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dataset: Literal[
        "profile",
        "isin",
        "balance_sheet",
        "income_statement",
        "cash_flow",
        "dividends",
        "capital_changes",
        "corporate_actions",
        "holders",
        "etf_holders",
        "filing_calendar",
        "recommendation",
        "recommendation_summary",
        "disclosure",
        "companies",
        "indices",
        "index_components",
        "screener",
    ]
    symbol: Symbol | None = Field(None, description="Qualified BIST symbol, e.g. XIST:THYAO.")
    cadence: Literal["annual", "quarterly"] = "annual"
    financial_group: Literal["XI_29", "UFRS"] | None = None
    periods: int = Field(4, ge=1, le=20, description="Number of financial statement periods.")
    limit: int = Field(20, ge=1, le=250, description="Maximum rows for list datasets.")
    disclosure_id: int | None = Field(None, gt=0, description="Numeric ID from a KAP article URL.")
    sector: str | None = Field(None, max_length=80, description="Optional screener sector filter.")
    index: Symbol | None = Field(None, description="Screener index code, e.g. XIST:XU100.")
    pe_max: FiniteFloat | None = None
    dividend_yield_min: FiniteFloat | None = Field(
        None, description="Minimum screener yield, in percent."
    )


# An open record with provider-native column names; the renderer can still budget rows.
_Row = Annotated[dict[str, Any], Field(json_schema_extra={"additionalProperties": {}})]


class BistDataOutput(Output):
    dataset: str
    symbol: str | None = None
    rows: Annotated[list[_Row], hint(rows=24)]
    notes: list[str] = []


def normalize_statement_label(value: str) -> str:
    ascii_text = (
        unicodedata.normalize("NFKD", value.casefold().replace("ı", "i"))
        .encode("ascii", "ignore")
        .decode()
    )
    return " ".join(re.findall(r"[a-z0-9]+", ascii_text))


def _rows(data: Any, limit: int | None = None) -> list[dict[str, Any]]:
    if data is None:
        return []
    if isinstance(data, dict):
        return [data] if any(v is not None for v in data.values()) else []
    if isinstance(data, list):
        return data[:limit]
    # Pandas handles missing values, timestamp conversion and numpy scalars in the optional extra.
    if data.index.name is not None:
        data = data.reset_index()
    if limit is not None:
        data = data.head(limit)
    return json.loads(data.to_json(orient="records", date_format="iso"))


def _parse_actions(
    body: Any, ticker: str, *, precise: bool = False
) -> tuple[list[dict[str, Any]], list[str]]:
    error = f"{_IS} returned invalid corporate actions for XIST:{ticker}."
    records = body.get("d") if isinstance(body, dict) else None
    try:
        if isinstance(records, str):
            records = json.loads(records)
        if not isinstance(records, list):
            raise ValueError
    except (ValueError, RecursionError):
        raise ToolError(error) from None

    def number(row: dict, field: str) -> float | None:
        raw = row.get(field)
        if raw is None or raw == "":
            return None
        value = float(raw)
        if isinstance(raw, bool) or not math.isfinite(value) or value < 0:
            raise ValueError
        return value

    def rounded(value: float | None) -> float | None:
        return value if value is None or precise else round(value, 2)

    zone = bist.istanbul()
    events = []
    issues = set()
    for row in records:
        code = row.get("SHT_KODU") if isinstance(row, dict) else None
        if not isinstance(code, str) or not re.fullmatch(r"[0-9]{2}", code):
            raise ToolError(error)
        if code not in {"01", "02", "03", "04", "09"}:
            continue  # administrative record, not a cash payout or capital increase
        try:
            if row.get("SHHE_TARIH") in (-62135596800000, "-62135596800000"):
                issues.add(f"Type {code}: action date unknown; excluded from dated results.")
                continue
            stamp = number(row, "SHHE_TARIH")
            if not stamp:
                raise ValueError
            date = (
                dt.datetime.fromtimestamp(stamp / 1000, zone)
                .replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)
                .isoformat(timespec="milliseconds")
            )
            if code == "04":
                gross = number(row, "SHHE_NAKIT_TM_ORAN")
                if gross == 0 and (
                    number(row, "SHHE_BDSZ_IK_ORAN") or number(row, "SHHE_BDSZ_TM_ORAN")
                ):
                    issues.add(
                        "Conflicting type 04 cash and bonus fields; event and payout unknown."
                    )
                    continue
                if not gross:
                    raise ValueError
                event = {
                    "action": "dividend",
                    "Amount": gross / 100 if precise else round(gross / 100, 4),
                    "GrossRate": rounded(gross),
                    "NetRate": rounded(number(row, "SHHE_NAKIT_TM_ORAN_NET")),
                    "TotalDividend": number(row, "SHHE_NAKIT_TM_TUTAR"),
                }
            else:
                rights = number(row, "SHHE_BDLI_ORAN")
                bonus_capital = number(row, "SHHE_BDSZ_IK_ORAN")
                bonus_dividend = number(row, "SHHE_BDSZ_TM_ORAN")
                if (code in {"01", "03"} and not rights) or (
                    code in {"02", "03", "09"} and not (bonus_capital or bonus_dividend)
                ):
                    raise ValueError
                capital = row.get("HSP_BOLUNME_SONRASI_SERMAYE")
                if (
                    capital not in (None, "")
                    and math.isfinite(float(capital))
                    and float(capital) < 0
                ):
                    issues.add("Negative provider capital; post-action capital amount unknown.")
                    capital = None
                else:
                    capital = number(row, "HSP_BOLUNME_SONRASI_SERMAYE")
                event = {
                    "action": "capital_change",
                    "Capital": capital,
                    "RightsIssue": rounded(rights),
                    "BonusFromCapital": rounded(bonus_capital),
                    "BonusFromDividend": rounded(bonus_dividend),
                }
            events.append({"Date": date, **event})
        except (ValueError, TypeError, OverflowError, OSError):
            raise ToolError(f"{error} Could not parse event type {code}.") from None
    return sorted(events, key=lambda row: (row["Date"], row["action"]), reverse=True), sorted(
        issues
    )


def _fetch_actions(ticker: str, *, precise: bool = False) -> tuple[list[dict[str, Any]], list[str]]:
    from borsapy._providers.isyatirim import get_isyatirim_provider

    # Use the combined endpoint directly; the property getters can turn outages into empty lists.
    return _parse_actions(
        get_isyatirim_provider()._fetch_sermaye_data(ticker), ticker, precise=precise
    )


async def fetch_corporate_actions(
    ticker: str, *, precise: bool = False
) -> tuple[list[dict[str, Any]], list[str]]:
    return await bist.run(
        f"XIST:{ticker}", "corporate_actions", lambda _: _fetch_actions(ticker, precise=precise)
    )


def _dataset_notes(dataset: str, notes: list[str] | None = None) -> list[str]:
    notes = list(notes or [])
    if dataset in _STATEMENTS:
        notes.append("Native İş Yatırım line items and reporting periods; not normalized SEC data.")
    if note := _NOTES.get(dataset):
        notes.append(note)
    return notes


def _source_label(dataset: str) -> str:
    if dataset == "profile":
        return "borsapy BIST profile"
    if dataset in _STATEMENTS or dataset == "corporate_actions":
        return _IS
    return _PROPERTIES.get(dataset, (None, _IS))[1]


_KAP_SHELL_MARKERS = (
    "Bildirim İçeriklerinde ve Eklerinde Ara",
    "detaylı sorgulama",
)
_NEXT_RSC_CHUNK_RE = re.compile(r'self\.__next_f\.push\(\[1,"((?:[^"\\]|\\.)*)"\]\)', re.S)
_NEXT_RSC_TEXT_RE = re.compile(r"(?:^|\n)([0-9a-f]+):T([0-9a-f]+),")
_NEXT_DISCLOSURE_BODY_RE = re.compile(r'"disclosureBody":(\[[^\]]*\])')
_NEXT_ATTACHMENTS_RE = re.compile(r'"attachments":(\[[^\]]*\])')


def _is_kap_shell_only(text: str) -> bool:
    return all(marker in text for marker in _KAP_SHELL_MARKERS)


def _extract_kap_disclosure(html: str) -> tuple[str, list[str]]:
    """Extract disclosure body text and attachment names from KAP HTML or Next.js RSC payload."""
    from bs4 import BeautifulSoup

    attachments: list[str] = []
    rsc_chunks = _NEXT_RSC_CHUNK_RE.findall(html)
    if rsc_chunks:
        decoded_parts: list[str] = []
        for raw in rsc_chunks:
            try:
                decoded_parts.append(json.loads(f'"{raw}"'))
            except json.JSONDecodeError:
                continue
        decoded = "".join(decoded_parts)
        for match in _NEXT_ATTACHMENTS_RE.finditer(decoded):
            try:
                items = json.loads(match.group(1))
            except json.JSONDecodeError:
                continue
            if isinstance(items, list):
                for item in items:
                    name = item.get("fileName") if isinstance(item, dict) else None
                    if isinstance(name, str) and name.strip() and name.strip() not in attachments:
                        attachments.append(name.strip())
        text_chunks: dict[str, str] = {}
        for match in _NEXT_RSC_TEXT_RE.finditer(decoded):
            byte_len = int(match.group(2), 16)
            chunk_bytes = decoded[match.end() :].encode("utf-8")[:byte_len]
            text_chunks[match.group(1)] = chunk_bytes.decode("utf-8", errors="replace")
        body_parts: list[str] = []
        for match in _NEXT_DISCLOSURE_BODY_RE.finditer(decoded):
            try:
                refs = json.loads(match.group(1))
            except json.JSONDecodeError:
                continue
            if not isinstance(refs, list):
                continue
            for ref in refs:
                if not isinstance(ref, str):
                    continue
                chunk_text = text_chunks.get(ref[1:], "") if ref.startswith("$") else ref
                if not chunk_text:
                    continue
                soup = BeautifulSoup(chunk_text, "html.parser")
                for hidden in soup.select(
                    '.content-en, [style*="display: none"], [style*="display:none"]'
                ):
                    hidden.decompose()
                extracted = soup.get_text(" ", strip=True)
                if extracted:
                    body_parts.append(extracted)
        if body_parts:
            return "\n".join(body_parts), attachments

    page = BeautifulSoup(html, "html.parser")
    text = (page.find("main") or page).get_text(" ", strip=True)
    if not text or _is_kap_shell_only(text):
        return "", attachments
    return text, attachments


def _fetch(bp: Any, req: BistDataRequest, ticker: str | None) -> tuple[list[dict[str, Any]], str]:
    dataset = req.dataset
    if dataset == "companies":
        return _rows(bp.companies(), req.limit), _KAP
    if dataset == "indices":
        return _rows(bp.all_indices(), req.limit), "borsapy BIST index catalog"
    if dataset == "screener":
        index = (bist.bist_ticker(req.index) or req.index) if req.index else None
        members = None
        if index:
            members = set(bp.Index(index).component_symbols)
            if not members:
                raise ToolError(f"No BIST index constituents for {index}; screening was not run.")
        frame = bp.screen_stocks(
            sector=req.sector, pe_max=req.pe_max, dividend_yield_min=req.dividend_yield_min
        )
        if members is not None and not frame.empty:
            frame = frame[frame["symbol"].isin(members)]
        # These İş Yatırım columns carry target price, target change and implied upside.
        frame = frame.drop(columns=["criteria_51", "criteria_60", "criteria_61"], errors="ignore")
        return _rows(frame, req.limit), _IS
    if dataset == "index_components":
        return _rows(bp.Index(ticker).components, req.limit), "borsapy BIST index components"
    if dataset == "profile":
        if ticker in bist.index_symbols(bp):
            return _rows(bp.Index(ticker).info), bist.SOURCE
        return _rows(bp.Ticker(ticker).info.todict()), "borsapy BIST profile"

    if dataset == "disclosure":
        from borsapy._providers.kap import get_kap_provider

        # KAP disclosures are keyed by ID, not by company ticker.
        html = get_kap_provider().get_disclosure_content(req.disclosure_id)
        if not html:
            return [], _KAP
        text, attachments = _extract_kap_disclosure(html)
        if not text:
            raise ToolError(
                f"KAP page for disclosure {req.disclosure_id} contained no disclosure body; "
                "use data.market.istfin_disclosure when available."
            )
        row: dict[str, Any] = {
            "id": req.disclosure_id,
            "url": f"https://www.kap.org.tr/tr/Bildirim/{req.disclosure_id}",
            "text": text[:12000],
            "truncated": len(text) > 12000,
        }
        if attachments:
            row["attachments"] = attachments
        return [row], _KAP
    stock = bp.Ticker(ticker)
    if dataset in _STATEMENTS:
        method = getattr(stock, _STATEMENTS[dataset])
        return _rows(
            method(
                quarterly=req.cadence == "quarterly",
                financial_group=req.financial_group,
                last_n=req.periods,
            )
        ), _IS
    prop, source = _PROPERTIES[dataset]
    data = getattr(stock, prop)
    if dataset == "recommendation":
        data = {"recommendation": data.get("recommendation")} if data else None
    return _rows({"isin": data} if dataset == "isin" else data, req.limit), source


async def fetch_bist_data(req: BistDataRequest, *, ticker: str | None, subject: str) -> Result:
    """Fetch a resolved BIST request from its provider."""
    dataset = req.dataset
    notes = []
    if dataset == "corporate_actions":
        rows, notes = await fetch_corporate_actions(ticker)
        rows, source = rows[: req.limit], _IS
    else:
        rows, source = await bist.run(subject, dataset, lambda bp: _fetch(bp, req, ticker))
    if not rows and not notes:
        raise ToolError(f"No {dataset} available from {source} for {subject}.")
    return Result(
        BistDataOutput(
            dataset=dataset,
            symbol=subject if ticker else None,
            rows=rows,
            notes=_dataset_notes(dataset, notes),
        ),
        Provenance(source=source, subject=subject, view=dataset),
    )


async def _handler(req: BistDataRequest) -> Result:
    dataset = req.dataset
    allowed = {"dataset"}
    needs_symbol = dataset not in {"companies", "indices", "screener", "disclosure"}
    if needs_symbol:
        allowed.add("symbol")
    if dataset in _STATEMENTS:
        allowed.update(("cadence", "financial_group", "periods"))
    elif dataset == "disclosure":
        allowed.add("disclosure_id")
    elif dataset not in {"profile", "isin"}:
        allowed.add("limit")
    if dataset == "screener":
        allowed.update(("sector", "index", "pe_max", "dividend_yield_min"))
    if unused := sorted(req.model_fields_set - allowed):
        raise ToolError(f"{dataset} does not support: {', '.join(unused)}.")

    ticker = bist.bist_ticker(req.symbol) if req.symbol else None
    if needs_symbol and not ticker:
        raise ToolError("Use a qualified BIST symbol such as XIST:THYAO or THYAO.IS.")
    if dataset == "disclosure" and req.disclosure_id is None:
        raise ToolError("Provide a numeric KAP disclosure_id from data.market.news.")
    if dataset == "cash_flow" and req.financial_group == "UFRS":
        raise ToolError("The İş Yatırım bank format does not provide cash flow via borsapy.")
    subject = f"XIST:{ticker}" if ticker else "BIST"
    if dataset == "disclosure":
        subject = f"KAP {req.disclosure_id}"
    port = current_wiki_port()
    if port is not None and dataset in _CACHEABLE_DATASETS and req.symbol:
        cached = await port.read_cached_fetch("data.market.bist", req.model_dump(mode="json"))
        if cached is not None:
            return Result(
                BistDataOutput.model_validate(cached),
                Provenance(source=_source_label(dataset), subject=subject, view=dataset),
            )
    result = await fetch_bist_data(req, ticker=ticker, subject=subject)
    if port is not None:
        await port.record_tool_fetch(
            "data.market.bist", req.model_dump(mode="json"), result.payload
        )
    return result


SPEC = ToolSpec(
    name="data_market_bist",
    display_name="data.market.bist",
    result_kind="data",
    tier="deferred",
    description=(
        "BIST financial statements, corporate actions, profile, ownership, "
        "KAP filing calendar, disclosure text and index members via borsapy. "
        "Use data.market.bist_screen for full-universe screening. "
        "Use XIST:THYAO or THYAO.IS for a company and XIST:XU100 for an index. "
        "For disclosure text, pass disclosure_id without a symbol. "
        "Use data.market.news for recent KAP disclosures and data.market.prices for OHLCV. "
        "Statements preserve native line items; use financial_group=UFRS for banks. "
        "Use corporate_actions for recent dividends and capital changes. "
        "No U.S. SEC concepts, analyst EPS forecasts, or confirmed earnings dates are inferred."
    ),
    request_schema=BistDataRequest,
    handler=_handler,
    output=BistDataOutput,
    tags=("BIST", "fundamentals", "disclosures", "actions", "screening", "ownership", "data"),
)
