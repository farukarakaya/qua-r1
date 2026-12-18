# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Import saved BIST sources and exercise the replacement tools in wiki_validation."""

import argparse
import asyncio
import json
import os
from pathlib import Path

from borsapy.kap import parse_company, parse_disclosure

from trading_r1.saas.db import create_hosted_async_engine
from trading_r1.saas.wiki.snapshots import SnapshotWiki, ValuationSnapshot
from trading_r1.tools.data.market.kap import read_members
from trading_r1.tools.data.market.kap_financials import (
    comparative_filing_from_kap,
    filing_from_kap,
)
from trading_r1.tools.data.market.snapshots import snapshot_specs


async def run(args):
    if args.command == "filing":
        detail = parse_disclosure(args.page.read_text(), args.id)
        extract = comparative_filing_from_kap if args.comparative else filing_from_kap
        return extract(detail, basis=args.basis, sector=args.sector).model_dump(mode="json")
    url = os.environ.get("QUA_VALIDATION_DATABASE_URL")
    if not url:
        raise ValueError("Set QUA_VALIDATION_DATABASE_URL to a test database.")
    engine = create_hosted_async_engine(url)
    try:
        wiki = SnapshotWiki(engine)
        await wiki.initialize()
        match args.command:
            case "companies" | "members":
                parse = read_members if args.command == "members" else parse_company
                rows = [row for page in args.pages for row in parse(page.read_text())]
                await wiki.import_kap(rows)
                return {"unique_ids": len({row["id"] for row in rows})}
            case "detail":
                await wiki.import_kap([parse_disclosure(args.page.read_text(), args.id)])
                return {"id": args.id}
            case "calculate":
                inputs = ValuationSnapshot.model_validate_json(args.snapshot.read_bytes())
                await wiki.import_ratios(inputs)
                return {"days": len(inputs.closes)}
            case "query":
                specs = {spec.display_name: spec for spec in snapshot_specs(wiki)}
                spec = specs[args.tool]
                result = await spec.handler(spec.request_schema.model_validate_json(args.arguments))
                return result.payload
    finally:
        await engine.dispose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("members").add_argument("pages", nargs="+", type=Path)
    commands.add_parser("companies").add_argument("pages", nargs="+", type=Path)
    filing = commands.add_parser("filing")
    filing.add_argument("--basis", required=True)
    filing.add_argument("--sector", required=True, choices=["industrial", "financial"])
    filing.add_argument(
        "--comparative",
        action="store_true",
        help="Extract the prior-period income column of the statement.",
    )
    for cmd in (commands.add_parser("detail"), filing):
        cmd.add_argument("id", type=int)
        cmd.add_argument("page", type=Path)
    commands.add_parser("calculate").add_argument("snapshot", type=Path)
    query = commands.add_parser("query")
    query.add_argument(
        "tool",
        choices=["data.market.kap_news", "data.market.kap_disclosure", "data.market.bist_ratios"],
    )
    query.add_argument("arguments")
    print(json.dumps(asyncio.run(run(parser.parse_args())), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
