# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Macro data tools: Turkish macro indicators and Eurobond yields."""

from trading_r1.tools.data.macro import turkey

MACRO_DATA_SPECS = [turkey.SPEC]

__all__ = ["MACRO_DATA_SPECS", "turkey"]
