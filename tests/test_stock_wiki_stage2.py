# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import unittest
from datetime import date

from trading_r1.contract.spec import ToolError
from trading_r1.saas.wiki import adapters


class WikiStage2UnitTests(unittest.IsolatedAsyncioTestCase):
    def test_normalize_bist_index_roster_preserves_and_closes_memberships(self) -> None:
        first, second = date(2026, 7, 1), date(2026, 10, 1)
        batch = adapters.normalize_bist_index_roster(
            " xu100.is ",
            [{"symbol": "thyao.is", "name": " Turkish Airlines "}, {"symbol": "xist:sise"}],
            as_of_date=second,
            existing_members={"XIST:THYAO": first, "XIST:AKBNK": first},
        )
        self.assertEqual(
            [(e.canonical_key, e.entity_kind, e.name) for e in batch.entities],
            [
                ("XIST:XU100", "index", "BIST 100"),
                ("XIST:SISE", "company", "SISE"),
                ("XIST:THYAO", "company", "Turkish Airlines"),
            ],
        )
        self.assertEqual(
            {
                (row.universe_key, row.member_key): (row.effective_from, row.effective_to)
                for row in batch.universe_memberships
            },
            {
                ("XIST:XU100", "XIST:AKBNK"): (first, second),
                ("XIST:XU100", "XIST:SISE"): (second, None),
                ("XIST:XU100", "XIST:THYAO"): (first, None),
            },
        )

    def test_normalize_bist_index_roster_rejects_empty_roster(self) -> None:
        with self.assertRaisesRegex(ToolError, "no index constituents for XIST:XU100"):
            adapters.normalize_bist_index_roster("XU100", [])
