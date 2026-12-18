# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Audit saved KAP member results, company pages or disclosures against IstFin references."""

import argparse
import json
import re
from datetime import date, datetime
from pathlib import Path

from borsapy.exceptions import DataNotAvailableError
from borsapy.kap import parse_company, parse_disclosure

from trading_r1.tools.data.bist import istanbul
from trading_r1.tools.data.market.istfin import DisclosureDetail, NewsOutput
from trading_r1.tools.data.market.snapshots import kap_flags


def read_list(html: str) -> dict[int, dict]:
    try:
        rows = parse_company(html)
    except DataNotAvailableError:
        raise ValueError("No valid KAP company rows found. Coverage is unknown.") from None
    return index_rows(rows)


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
        if not record["disclosureType"] or not record["disclosureClass"]:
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


def index_rows(rows: list[dict]) -> dict[int, dict]:
    filings = {}
    for item in rows:
        key = item["id"]
        if key in filings:
            raise ValueError(f"Duplicate KAP ID {key} on company page.")
        filings[key] = {
            "published_at": datetime.fromisoformat(item["published_at"]),
            "title": item["title"],
            "type": item["type"],
            "symbols": set(item["symbols"]),
            "change": item.get("change"),
        }
    return filings


def read_detail(html: str, disclosure_id: int) -> dict:
    try:
        return parse_disclosure(html, disclosure_id)
    except DataNotAvailableError:
        raise ValueError("No valid KAP disclosure detail found.") from None


def _symbols(codes) -> set[str]:
    return {code.removeprefix("XIST:") for code in codes}


def _stamp(value: str) -> datetime:
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        raise ValueError("IstFin timestamp requires a UTC offset.")
    return stamp


def compare(filings: dict[int, dict], reference: NewsOutput) -> dict:
    coverage = reference.coverage
    if not coverage.queried_from or not coverage.queried_to:
        raise ValueError("Use a reference with an explicit date range.")
    start = date.fromisoformat(coverage.queried_from)
    end = date.fromisoformat(coverage.queried_to)
    observed = {k for k, row in filings.items() if start <= row["published_at"].date() <= end}
    expected = {row.id for row in reference.items}
    differences = {}
    flags = {}
    for row in reference.items:
        if row.id not in observed:
            continue
        fields = {
            "published_at": _stamp(row.published_at),
            "title": row.title,
            "type": row.type,
            "symbols": _symbols(row.symbols),
        }
        if mismatch := [name for name, value in fields.items() if filings[row.id][name] != value]:
            differences[row.id] = mismatch
        change = filings[row.id]["change"]
        update, correction = kap_flags(filings[row.id])
        if (bool(update), bool(correction)) != (
            row.is_update,
            row.is_correction,
        ) or row.updated_at is not None:
            flags[row.id] = {
                "kap_change": change,
                "istfin_is_update": row.is_update,
                "istfin_is_correction": row.is_correction,
                "istfin_updated_at": row.updated_at,
            }
    return {
        "coverage": coverage.model_dump(),
        "reference_has_more": reference.next_cursor is not None,
        "reference_only": sorted(expected - observed),
        "kap_only": None if reference.next_cursor else sorted(observed - expected),
        "field_differences": differences,
        "flag_differences": flags,
    }


def compare_members(rows: list[dict], pages: list[NewsOutput]) -> dict:
    coverage = pages[0].coverage
    if coverage.narrowed or not coverage.queried_from or not coverage.queried_to:
        raise ValueError("Use an explicit, unnarrowed IstFin window.")
    items = []
    for i, page in enumerate(pages):
        if page.coverage != coverage or (page.next_cursor is None) != (i == len(pages) - 1):
            raise ValueError("Inconsistent or incomplete IstFin pages.")
        if page.next_cursor is not None and (
            not page.items or page.next_cursor != page.items[-1].id
        ):
            raise ValueError("Unexpected IstFin cursor.")
        items.extend(page.items)
    ids = [item.id for item in items]
    if ids != sorted(set(ids), reverse=True):
        raise ValueError("Duplicate or unordered IstFin IDs.")
    filings = index_rows(rows)
    dates = {r["published_at"].date() for r in filings.values()}
    dates.update(_stamp(item.published_at).astimezone(istanbul()).date() for item in items)
    if any(not coverage.queried_from <= d.isoformat() <= coverage.queried_to for d in dates):
        raise ValueError("Records outside the reference window.")
    return compare(filings, NewsOutput(items=items, coverage=coverage))


def compare_detail(detail: dict, reference: DisclosureDetail) -> dict:
    fields = {
        "id": reference.id,
        "title": reference.title,
        "type": reference.type,
        "published_at": _stamp(reference.published_at),
        "symbols": _symbols(reference.symbols),
    }
    observed = {
        "id": detail["id"],
        "title": detail["title"],
        "type": detail["type"],
        "published_at": datetime.fromisoformat(detail["published_at"]),
        "symbols": set(detail["symbols"]),
    }
    update, correction = kap_flags(detail)
    kap_attachments = {(a["name"] or "", a["url"] or "") for a in detail["attachments"]}
    istfin_attachments = {(a.name or "", a.url or "") for a in reference.attachments}
    return {
        "field_differences": [name for name, value in fields.items() if observed[name] != value],
        "attachment_counts": {
            "kap_declared": detail.get("attachment_count"),
            "kap_parsed": len(detail["attachments"]),
            "istfin": len(reference.attachments),
        },
        "attachment_reference_only": sorted(istfin_attachments - kap_attachments),
        "attachment_kap_only": sorted(kap_attachments - istfin_attachments),
        "flags": {
            "kap_change": detail.get("change"),
            "kap_related_id": detail.get("related_id"),
            "kap_is_update": update,
            "kap_is_correction": correction,
            "istfin_is_update": reference.is_update,
            "istfin_is_correction": reference.is_correction,
            "istfin_updated_at": reference.updated_at,
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("page", type=Path, help="Saved Turkish results or disclosure HTML")
    parser.add_argument(
        "--members",
        nargs="+",
        type=Path,
        help="Ordered market NewsOutput pages for a KAP member JSON file",
    )
    parser.add_argument("--istfin", type=Path, help="Unfiltered single-symbol NewsOutput JSON")
    parser.add_argument("--report", type=Path, help="Markdown report citing KAP filings")
    parser.add_argument(
        "--detail-id", type=int, help="Disclosure ID when the page is one disclosure detail"
    )
    parser.add_argument("--istfin-detail", type=Path, help="DisclosureDetail JSON for --detail-id")
    args = parser.parse_args()
    html = args.page.read_text(encoding="utf-8")
    if args.members:
        if args.detail_id or args.istfin_detail or args.istfin or args.report:
            parser.error("Use --members alone.")
        rows = read_members(html)
        pages = [NewsOutput.model_validate_json(p.read_bytes()) for p in args.members]
        result = {
            "rows": len(rows),
            "reference_rows": sum(len(p.items) for p in pages),
            "comparison": compare_members(rows, pages),
        }
    elif args.detail_id is not None:
        if args.istfin_detail is None or args.istfin or args.report:
            parser.error("--detail-id compares one disclosure and requires --istfin-detail only.")
        result = {
            "id": args.detail_id,
            "comparison": compare_detail(
                read_detail(html, args.detail_id),
                DisclosureDetail.model_validate_json(args.istfin_detail.read_bytes()),
            ),
        }
    else:
        filings = read_list(html)
        dates = [row["published_at"].date() for row in filings.values()]
        result = {"rows": len(filings), "oldest": min(dates), "newest": max(dates)}
        if args.report:
            ids = set(
                map(
                    int,
                    re.findall(
                        r"kap\.org\.tr/tr/Bildirim/(\d+)", args.report.read_text(encoding="utf-8")
                    ),
                )
            )
            result["cited_ids"] = len(ids)
            result["citations_absent_from_page"] = sorted(ids - filings.keys())
        if args.istfin:
            result["comparison"] = compare(
                filings, NewsOutput.model_validate_json(args.istfin.read_bytes())
            )
    print(json.dumps(result, default=str, indent=2))


if __name__ == "__main__":
    main()
