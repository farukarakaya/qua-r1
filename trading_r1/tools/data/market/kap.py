# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""KAP member search results and disclosure details."""

import hashlib
import json
from datetime import date, datetime, timedelta

import httpx

from trading_r1.contract.spec import ToolError
from trading_r1.tools.data import bist
from trading_r1.tools.data.bist import istanbul
from trading_r1.tools.data.market.bist_ratios import calculate
from trading_r1.tools.data.market.bist_schemas import RatiosRequest, ReportsRequest, ticker, window
from trading_r1.tools.data.market.snapshots import (
    Daily,
    Detail,
    Filing,
    News,
    Ratios,
    Search,
    kap_flags,
    reports_spec,
    snapshot_specs,
)
from trading_r1.tools.data.wiki_port import current_wiki_port


def read_members(data: str) -> list[dict]:
    """Decode the Turkish member search response, including related tickers."""
    records = json.loads(data)
    if not isinstance(records, list):
        raise ValueError("Expected a KAP member results array.")
    rows = []
    seen = set()
    for record in records:
        key = record["disclosureIndex"]
        if type(key) is not int or key <= 0 or key in seen:
            raise ValueError("Invalid or duplicate KAP member ID.")
        seen.add(key)
        stamp = datetime.strptime(record["publishDate"], "%d.%m.%Y %H:%M:%S")
        symbols = {
            code.strip()
            for field in ("stockCodes", "relatedStocks")
            for code in (record[field] or "").split(",")
            if code.strip()
        }
        if not all(
            isinstance(record[k], str) and record[k].strip()
            for k in ("subject", "disclosureType", "disclosureClass")
        ):
            raise ValueError(f"Missing KAP classification for {key}.")
        rows.append(
            {
                "id": key,
                "title": record["subject"],
                "published_at": stamp.replace(tzinfo=istanbul()).isoformat(),
                "type": record["disclosureType"],
                "disclosure_class": record["disclosureClass"],
                "symbols": sorted(symbols),
                "change": record["modifyStatus"],
                "summary": record["summary"],
                "attachment_count": record["attachmentCount"],
            }
        )
    return rows


def _fold(text: str) -> str:
    return " ".join(text.replace("İ", "i").replace("I", "ı").lower().split())


async def fetch_members(symbols: list[str], start: date, end: date) -> list[dict]:
    oids = []
    if symbols:

        def resolve(bp):
            from borsapy._providers.kap import get_kap_provider

            provider = get_kap_provider()
            return [provider.get_member_oid(code) for code in symbols]

        oids = await bist.run("KAP", "company identifiers", resolve)
        if not all(oids):
            raise ToolError("KAP could not resolve every requested company.")
    body = dict(
        fromDate=start.isoformat(),
        toDate=end.isoformat(),
        memberType="IGS" if symbols else "",
        mkkMemberOidList=oids,
        inactiveMkkMemberOidList=[],
        disclosureClass="",
        subjectList=[],
        isLate="",
        mainSector="",
        sector="",
        subSector="",
        marketOid="",
        index="",
        bdkReview="",
        bdkMemberOidList=[],
        year="",
        term="",
        ruleType="",
        period="",
        fromSrc=False,
        srcCategory="",
        disclosureIndexList=[],
    )
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.post(
                "https://www.kap.org.tr/tr/api/disclosure/members/byCriteria",
                json=body,
                headers={"Accept-Language": "tr"},
            )
            if response.status_code == 429:
                raise ToolError("KAP rate limit reached.", code="kap_rate_limit", retry="later")
            response.raise_for_status()
            rows = read_members(response.text)
        if any(not start <= date.fromisoformat(row["published_at"][:10]) <= end for row in rows):
            raise ValueError
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        raise ToolError("KAP member search failed or returned invalid data.") from None
    return [row for row in rows if not symbols or set(symbols).intersection(row["symbols"])]


def _filing(row: dict) -> Filing:
    update, correction = kap_flags(row)
    item = dict(row)
    if native := item.get("disclosure_type"):
        item["disclosure_class"] = item["type"]
        item["type"] = native
    item.update(
        symbols=["XIST:" + s for s in row["symbols"]],
        summary=row.get("summary") or "",
        url=f"https://www.kap.org.tr/tr/Bildirim/{row['id']}",
        event_type=item["type"],
        is_update=update,
        is_correction=correction,
        revision_tag=hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest(),
    )
    try:
        return Detail(**item) if "content" in row else Filing(**item)
    except ValueError:
        raise ToolError("Invalid KAP disclosure metadata.") from None


class PublicBistReader:
    async def search(self, req: Search) -> News:
        codes = list(dict.fromkeys(ticker(s) for s in req.symbols))
        start, end = window(req.start, req.end, 30 if codes else 2, 92 if codes else 2)
        rows = await fetch_members(codes, start, end)
        query = _fold(req.query or "")
        matches = sorted(
            (
                row
                for row in rows
                if (not req.cursor or row["id"] < req.cursor)
                and (not req.types or row["type"] in req.types)
                and query in _fold(f"{row['title']} {row.get('summary') or ''}")
            ),
            key=lambda row: row["id"],
            reverse=True,
        )
        items = [_filing(row) for row in matches[: req.limit]]
        if items and (port := current_wiki_port()):
            await port.record_tool_fetch(
                "data.market.kap_news", req.model_dump(mode="json"), {"items": matches[: req.limit]}
            )
        return News(
            items=items,
            next_cursor=items[-1].id if len(matches) > req.limit else None,
            coverage="bounded",
            queried_from=start.isoformat(),
            queried_to=end.isoformat(),
        )

    async def _read_disclosure_raw(self, key: int) -> dict:
        port = current_wiki_port()
        if port is not None:
            cached = await port.read_cached_fetch(
                "data.market.kap_disclosure", {"disclosure_id": key}
            )
            if cached is not None and cached.get("id") == key and cached.get("content"):
                return cached
        row = await bist.run(str(key), "KAP disclosure", lambda bp: bp.kap_disclosure(key))
        if row.get("id") != key or not row.get("content"):
            raise ToolError("KAP did not return the requested disclosure body.")
        if port is not None:
            detail = _filing(row)
            await port.record_tool_fetch(
                "data.market.kap_disclosure",
                {"disclosure_id": key},
                {"disclosure": detail.model_dump(exclude_none=True)},
            )
        return row

    async def disclosure(self, key: int) -> Detail:
        return _filing(await self._read_disclosure_raw(key))

    async def reports(self, req: ReportsRequest) -> News:
        code = ticker(req.symbol)
        if req.report_type == "financial":
            end = req.end or datetime.now(istanbul()).date()
            start = req.start or (end - timedelta(days=365 * req.years))
            if not 0 <= (end - start).days < 3653:
                raise ToolError("Use a date range of 1 to 10 years for financial reports.")
            rows = await bist.run(
                code,
                "KAP financial reports",
                lambda bp: bp.kap_financial_reports(code, start=start, end=end, years=req.years),
            )
            queried_from, queried_to = start.isoformat(), end.isoformat()
        else:
            rows = await bist.run(
                code,
                f"KAP {req.report_type} reports",
                lambda bp: bp.kap_company_reports(code, req.report_type),
            )
            queried_from = req.start.isoformat() if req.start else None
            queried_to = req.end.isoformat() if req.end else None
            if req.start or req.end:
                rows = [
                    row
                    for row in rows
                    if (not req.start or date.fromisoformat(row["published_at"][:10]) >= req.start)
                    and (not req.end or date.fromisoformat(row["published_at"][:10]) <= req.end)
                ]
        matches = sorted(
            (row for row in rows if not req.cursor or row["id"] < req.cursor),
            key=lambda row: row["id"],
            reverse=True,
        )
        page = matches[: req.limit]
        items = [_filing(row) for row in page]
        if items and (port := current_wiki_port()):
            await port.record_tool_fetch(
                "data.market.kap_reports", req.model_dump(mode="json"), {"items": page}
            )
        return News(
            items=items,
            next_cursor=items[-1].id if len(matches) > req.limit else None,
            coverage="bounded",
            queried_from=queried_from,
            queried_to=queried_to,
        )

    async def ratios(self, req: RatiosRequest) -> Ratios:
        symbol = "XIST:" + ticker(req.symbol)
        rows = await calculate(req, fetch_detail=self._read_disclosure_raw)
        if rows and (port := current_wiki_port()):
            await port.record_tool_fetch(
                "data.market.bist_ratios",
                req.model_dump(mode="json"),
                {"symbol": symbol, "rows": rows},
            )
        return Ratios(
            symbol=symbol,
            coverage="bounded",
            rows=[
                Daily(
                    day=row["day"],
                    as_of_quarter=row["as_of_quarter"],
                    as_of_source=row["as_of_source"],
                    sources=[v["source"] for v in row["inputs"]],
                    values={key: row["values"][key] for key in req.metrics},
                )
                for row in rows
            ],
        )


_READER = PublicBistReader()
KAP_SPECS = (*snapshot_specs(_READER, live=True), reports_spec(_READER))
