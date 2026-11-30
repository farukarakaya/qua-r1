# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Reader-facing source labels and compatibility with previously saved hosted reports."""

import re
from collections.abc import Iterable, Mapping
from typing import Any

from trading_r1.report.snapshot import DATA_EARLIER, DISCLAIMER, split_references

_DATA_TABLE = re.compile(
    r"\n\n## Data\n\n\| Record \| Call \| Source \| As of \|\n\|---\|---\|---\|---\|"
    r"(?:\n\| [^\n]* \|)+\Z"
)


def reader_markdown(markdown: str, *, inline: bool, disclaimer: bool = True) -> str:
    """The stored body as a reader sees it: without the data table, and without the trailing
    disclaimer when the reader renders its own localized one."""
    suffix = "\n\n" + DISCLAIMER
    text = markdown.rstrip()
    if not text.endswith(suffix):
        return markdown
    body = text.removesuffix(suffix)
    body = _DATA_TABLE.sub("", body.removesuffix("\n\n## Data\n\n" + DATA_EARLIER))
    if inline:
        body, _ = split_references(body)
    return body.rstrip() + (suffix if disclaimer else "") + "\n"


# Older evidence identifies the transport alongside the publisher.
_PUBLISHERS = {
    "borsapy (TradingView BIST)": (
        "TradingView BIST prices",
        "https://tr.tradingview.com/markets/stocks-turkey/",
    ),
    "borsapy (FX)": ("Canlı Döviz exchange rates", "https://canlidoviz.com/"),
    "İş Yatırım stock screener": (
        "İş Yatırım stock screener",
        "https://www.isyatirim.com.tr/tr-tr/analiz/Sayfalar/default.aspx",
    ),
    "borsapy BIST index components": (
        "Borsa İstanbul index constituents",
        "https://www.borsaistanbul.com/datum/hisse_endeks_ds.csv",
    ),
    "borsapy BIST index catalog": ("BIST index catalog", ""),
    "borsapy ISIN provider": ("ISIN Türkiye", "https://www.isinturkiye.com.tr/"),
    "borsapy BIST profile": ("BIST company profile", ""),
    "TÜİK CPI (via CBRT)": (
        "TÜİK consumer price index via CBRT",
        "https://herkesicin.tcmb.gov.tr/",
    ),
    "Ziraat Bank": (
        "Ziraat Bank Eurobond quotes",
        "https://www.ziraatbank.com.tr/tr/bireysel/yatirim/eurobond",
    ),
    "CBRT EVDS": ("CBRT EVDS economic series", "https://evds3.tcmb.gov.tr/"),
    "Borsa İstanbul": ("Borsa İstanbul", "https://www.borsaistanbul.com/"),
    "Hedef Fiyat": ("Hedef Fiyat", "https://www.hedeffiyat.com.tr/"),
}


def market_publications(provenances: Iterable[Mapping[str, Any]]) -> list[dict[str, str]]:
    publications: dict[tuple[str, str], None] = {}
    for provenance in provenances:
        subject = provenance.get("subject") or ""
        for part in re.split(r" \+ |, ", provenance.get("source") or ""):
            publisher = re.sub(r" \(?via (?:borsapy|IstFin)\)?$", "", part)
            if publisher in {"", "Stock wiki", "Workspace wiki notes", "Tauric news"}:
                continue
            if publisher == "KAP":
                if match := re.fullmatch(r"KAP (\d+)", subject):
                    number = match[1]
                    publications[
                        f"KAP disclosure {number}", f"https://www.kap.org.tr/tr/Bildirim/{number}"
                    ] = None
                # News tools already register the individual disclosures.
                elif provenance.get("view") or not subject:
                    publications["KAP", "https://www.kap.org.tr/"] = None
                continue
            if publisher == "İş Yatırım" and (match := re.fullmatch(r"XIST:([A-Z0-9]+)", subject)):
                ticker = match[1]
                url = "https://www.isyatirim.com.tr/tr-tr/analiz/hisse/Sayfalar/sirket-karti.aspx"
                publications[f"İş Yatırım | {ticker}", f"{url}?hisse={ticker}"] = None
            else:
                publications[_PUBLISHERS.get(publisher, (publisher, ""))] = None
    return [{"title": title, "url": url} for title, url in publications]
