# SPDX-License-Identifier: Apache-2.0

import json
import unittest

from scripts.audit_kap import (
    compare,
    compare_detail,
    compare_members,
    read_detail,
    read_list,
)
from trading_r1.tools.data.market.istfin import DisclosureDetail, NewsOutput
from trading_r1.tools.data.market.kap import read_members


def page(*ids: int, change: dict[int, str] | None = None) -> str:
    rows = []
    for key in ids:
        basic = {
            "publishDate": "03.11.2026 00:05:00",
            "disclosureIndex": key,
            "attachmentCount": 0,
            "title": 'Özel "durum"',
            "disclosureClass": "ODA",
            "stockCode": "TEST, ABC",
            "relatedStocks": "$35",
        }
        if change and key in change:
            basic["isChanged"] = change[key]
        rows.append({"disclosureBasic": basic})
    data = json.dumps({"data": rows}, separators=(",", ":")) + "\n35:T8,ABC, XYZmore"
    return "".join(
        f"<script>self.__next_f.push([1,{json.dumps(chunk)}])</script>"
        for chunk in (data[:35], data[35:])
    )


def detail_page(
    *,
    key: int = 5,
    change: str | None = None,
    related_id: int | None = None,
    attachments: tuple[tuple[str, str], ...] = (),
) -> str:
    data = {
        "disclosure": {
            "disclosureBasic": {
                "disclosureIndex": key,
                "title": "Finansal Rapor",
                "stockCode": "TEST",
                "relatedStocks": None,
                "disclosureClass": "FR",
                "publishDate": "2025.05.03 00:10:00",
                "attachmentCount": len(attachments),
                "isChanged": change,
                "summary": "Summary",
            },
            "disclosureDetail": {"relatedDisclosureIndex": related_id},
        },
        "disclosureBody": ["<table><tr><td>A</td><td>2</td></tr></table>"],
        "attachments": [{"objId": obj, "fileName": name} for obj, name in attachments],
    }
    data = json.dumps(data, separators=(",", ":"))
    return "".join(
        f"<script>self.__next_f.push([1,{json.dumps(chunk)}])</script>"
        for chunk in (data[:42], data[42:])
    )


def item(key: int, **fields) -> dict:
    return {
        "id": key,
        "title": 'Özel "durum"',
        "type": "ODA",
        "symbols": ["XIST:TEST", "XYZ", "ABC"],
        "published_at": "2026-11-02T21:05:00Z",
        "is_update": False,
        "is_correction": False,
        **fields,
    }


class KapAuditTests(unittest.TestCase):
    def test_member_search_native_types_and_page_coverage(self):
        record = {
            "disclosureIndex": 2,
            "subject": item(2)["title"],
            "publishDate": "03.11.2026 00:05:00",
            "stockCodes": "TEST, ABC",
            "relatedStocks": "ABC, XYZ",
            "disclosureClass": "DKB",
            "disclosureType": "DUY",
            "modifyStatus": "DUZENLENEN",
            "summary": None,
            "attachmentCount": 0,
        }
        rows = read_members(json.dumps([record]))
        self.assertEqual(rows[0]["disclosure_class"], "DKB")
        coverage = {"queried_from": "2026-11-03", "queried_to": "2026-11-03", "narrowed": False}
        first = NewsOutput(
            coverage=coverage, items=[item(2, type="DUY", is_correction=True)], next_cursor=2
        )
        last = NewsOutput(coverage=coverage, items=[item(1)])
        audit = compare_members(rows, [first, last])
        self.assertEqual(audit["field_differences"], {})
        self.assertEqual(audit["flag_differences"], {})
        self.assertEqual(audit["reference_only"], [1])
        for pages in ([first], [last, first], [first, first, last]):
            with self.assertRaises(ValueError):
                compare_members(rows, pages)
        with self.assertRaises(ValueError):
            read_members(json.dumps([record, record]))
        with self.assertRaises(ValueError):
            compare_members(
                read_members(json.dumps([{**record, "publishDate": "02.11.2026 23:59:59"}])), [last]
            )

    def test_midnight_and_incomplete_reference(self):
        filings = read_list(page(1, 2))
        reference = NewsOutput.model_validate(
            {
                "coverage": {
                    "queried_from": "2026-11-03",
                    "queried_to": "2026-11-03",
                    "narrowed": True,
                },
                "items": [
                    item(1, type="DG"),
                    item(3, is_correction=True),
                ],
                "next_cursor": 42,
            }
        )
        result = compare(filings, reference)
        self.assertEqual(result["field_differences"], {1: ["type"]})
        self.assertEqual(result["reference_only"], [3])
        self.assertIsNone(result["kap_only"])
        reference.next_cursor = None
        self.assertEqual(compare(filings, reference)["kap_only"], [2])

    def test_update_and_correction_flag_differences(self):
        filings = read_list(page(1, 2, change={2: "DUZENLENEN"}))
        reference = NewsOutput.model_validate(
            {
                "coverage": {
                    "queried_from": "2026-11-03",
                    "queried_to": "2026-11-03",
                    "narrowed": False,
                },
                "items": [item(1, is_update=True), item(2)],
            }
        )
        result = compare(filings, reference)
        self.assertEqual(result["field_differences"], {})
        self.assertEqual(
            result["flag_differences"],
            {
                1: {
                    "kap_change": None,
                    "istfin_is_update": True,
                    "istfin_is_correction": False,
                    "istfin_updated_at": None,
                },
                2: {
                    "kap_change": "DUZENLENEN",
                    "istfin_is_update": False,
                    "istfin_is_correction": False,
                    "istfin_updated_at": None,
                },
            },
        )

    def test_detail_fields_attachments_and_flags(self):
        detail = read_detail(
            detail_page(
                key=5,
                change="DUZENLENEN",
                related_id=4,
                attachments=(("af12", "filing.pdf"),),
            ),
            5,
        )
        reference = DisclosureDetail.model_validate(
            {
                "id": 5,
                "title": "Finansal Rapor",
                "type": "FR",
                "symbols": ["TEST"],
                "published_at": "2025-05-02T21:10:00Z",
                "is_update": True,
                "is_correction": False,
                "content": [{"type": "field", "label": "A", "value": "2"}],
                "attachments": [
                    {
                        "name": "filing.pdf",
                        "url": "https://www.kap.org.tr/tr/api/file/download/af12",
                    },
                    {
                        "name": "other.pdf",
                        "url": "https://www.kap.org.tr/tr/api/file/download/zz",
                    },
                ],
            }
        )
        result = compare_detail(detail, reference)
        self.assertEqual(result["field_differences"], [])
        self.assertEqual(
            result["attachment_counts"], {"kap_declared": 1, "kap_parsed": 1, "istfin": 2}
        )
        self.assertEqual(
            result["attachment_reference_only"],
            [("other.pdf", "https://www.kap.org.tr/tr/api/file/download/zz")],
        )
        self.assertEqual(result["attachment_kap_only"], [])
        self.assertEqual(
            result["flags"],
            {
                "kap_change": "DUZENLENEN",
                "kap_related_id": 4,
                "kap_is_update": None,
                "kap_is_correction": True,
                "istfin_is_update": True,
                "istfin_is_correction": False,
                "istfin_updated_at": None,
            },
        )
        reference.title = "Other"
        reference.id = 6
        self.assertEqual(compare_detail(detail, reference)["field_differences"], ["id", "title"])

    def test_unknown_coverage_and_duplicates(self):
        with self.assertRaisesRegex(ValueError, "unknown"):
            read_list("<html></html>")
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            read_list(page(42, 42))
        with self.assertRaisesRegex(ValueError, "detail"):
            read_detail("<html></html>", 5)
