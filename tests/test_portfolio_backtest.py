# SPDX-License-Identifier: Apache-2.0

import datetime as dt
import unittest
from unittest.mock import patch

from trading_r1.assembly import catalog_tool_registry
from trading_r1.contract.spec import ToolError
from trading_r1.runtime.dispatch import dispatch
from trading_r1.runtime.tool_registry import ToolSessionState
from trading_r1.tools.compute.portfolio import backtest
from trading_r1.tools.data.market import aligned_prices, bist_corporate_actions, prices
from trading_r1.tools.data.pricing import Bars
from trading_r1.tools.data.symbols import Instrument, canonical


def _stamp(day: str) -> int:
    return int(dt.datetime.fromisoformat(day + "T00:00:00+03:00").timestamp() * 1000)


def _dividend(day: str, gross: float) -> dict:
    return {
        "SHT_KODU": "04",
        "SHHE_TARIH": _stamp(day),
        "SHHE_NAKIT_TM_ORAN": gross,
    }


def _bonus(day: str, pct: float) -> dict:
    return {
        "SHT_KODU": "02",
        "SHHE_TARIH": _stamp(day),
        "SHHE_BDSZ_IK_ORAN": pct,
    }


def _window(start: str, end: str) -> dict:
    return {"start": start, "end": end}


def _args(dates: list[str], closes: dict[str, list[float]]) -> dict:
    return {
        "dates": dates,
        "prices": closes,
        "price_metadata": {name: {"price_basis": "split_adjusted"} for name in closes},
        "calendar_dates": dates,
        "windows": [_window(dates[0], dates[-1])],
        "weights": {name: 1 / len(closes) for name in closes},
        "cash_weight": 0,
        "rebalance": "buy_and_hold",
        "periods_per_year": 252,
        "price_currency": "TRY",
        "reporting_currency": "TRY",
    }


class BacktestTests(unittest.IsolatedAsyncioTestCase):
    async def calculate(self, args):
        result = await backtest.SPEC.handler(backtest.BacktestRequest(**args))
        return result.payload["windows"]

    async def test_rebalancing_and_dated_drawdown(self):
        dates = ["2024-01-30", "2024-01-31", "2024-02-01", "2024-02-02"]
        args = _args(dates, {"AAA": [100, 200, 200, 100], "BBB": [100, 100, 200, 200]})
        for rule, wealth in (
            ("each_session", 1.6875),
            ("month_end", 1.875),
            ("buy_and_hold", 1.5),
        ):
            with self.subTest(rule=rule):
                (window,) = await self.calculate(args | {"rebalance": rule})
                portfolio = window["results"][0]
                self.assertAlmostEqual(portfolio["cumulative_return"], wealth - 1)
                self.assertAlmostEqual(
                    portfolio["max_drawdown"],
                    wealth / 2.25 - 1 if rule != "buy_and_hold" else -0.25,
                )
                self.assertEqual(portfolio["peak_date"], dates[2])
                self.assertEqual(portfolio["trough_date"], dates[3])
                self.assertIsNone(portfolio["cagr"])

    async def test_dividends_fx_elapsed_cash_and_matched_benchmarks(self):
        dates = ["2024-01-02", "2024-06-03", "2025-01-02"]
        args = _args(
            dates,
            {"AAA": [100, 90, 90], "FX": [10, 9, 9], "PX": [100, 90, 90], "TR": [100, 100, 112]},
        )
        args.update(
            weights={"AAA": 0.5},
            cash_weight=0.5,
            cash_rate_annual=0.10,
            fx_symbol="FX",
            reporting_currency="USD",
            price_benchmark="PX",
            total_return_benchmark="TR",
            dividends={
                "AAA": args["windows"][0]
                | {
                    "status": "verified",
                    "payments": [
                        {"ex_date": dates[0], "amount": 999},  # before the opening position
                        {"ex_date": dates[1], "amount": 10},
                    ],
                }
            },
        )
        args["price_metadata"]["PX"]["price_basis"] = "quoted"
        args["price_metadata"]["TR"]["price_basis"] = "total_return"
        (window,) = await self.calculate(args)
        price, total = window["results"][:2]
        cash_growth = 1.10 ** (366 / 365.25)
        expected_total = 0.5 * (10 / 9) + 0.5 * cash_growth
        self.assertAlmostEqual(price["cumulative_return"], 0.5 * (cash_growth - 1))
        self.assertAlmostEqual(total["cumulative_return"], expected_total - 1)
        self.assertAlmostEqual(total["cagr"], expected_total ** (365.25 / 366) - 1)
        self.assertAlmostEqual(price["excess_return"], price["cumulative_return"])
        self.assertAlmostEqual(total["excess_return"], expected_total - 112 / 90)
        (without_total_benchmark,) = await self.calculate(args | {"total_return_benchmark": None})
        self.assertIsNone(without_total_benchmark["results"][1]["excess_return"])
        args["price_metadata"]["AAA"]["price_basis"] = "split_dividend_adjusted"
        with self.assertRaisesRegex(ValueError, "requested return basis"):
            await self.calculate(args)

    async def test_missing_sessions_withhold_only_affected_results(self):
        dates = ["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05", "2024-01-08"]
        args = _args([dates[0], *dates[2:]], {"AAA": [100, 108, 103, 110]})
        first, second, third = await self.calculate(
            args
            | {
                "calendar_dates": dates,
                "windows": [
                    _window(dates[0], dates[-1]),
                    _window(dates[2], dates[-1]),
                    _window(dates[1], dates[-1]),
                ],
            }
        )
        self.assertEqual(first["missing_dates"], [dates[1]])
        (holding,) = first["results"]
        self.assertAlmostEqual(holding["cumulative_return"], 0.10)
        self.assertIsNone(holding["annualized_volatility"])
        self.assertIsNone(holding["max_drawdown"])
        self.assertEqual(second["results"][0]["kind"], "portfolio")
        self.assertEqual(second["results"][0]["trough_date"], dates[3])
        self.assertEqual(third["results"], [])

    async def test_dividend_coverage_and_opt_in(self):
        dates = ["2024-01-02", "2024-01-03", "2024-01-04"]
        args = _args(dates, {"AAA": [100, 95, 95]})
        args["dividends"] = {
            "AAA": args["windows"][0]
            | {
                "status": "provisional",
                "payments": [{"ex_date": dates[1], "amount": 5}],
            }
        }
        (blocked,) = await self.calculate(args)
        self.assertNotIn("total", blocked["paths"]["portfolio"])
        (estimated,) = await self.calculate(args | {"accept_provisional_dividends": True})
        self.assertEqual(estimated["results"][1]["basis"], "provisional_total")
        self.assertAlmostEqual(estimated["results"][1]["cumulative_return"], 0)
        args["dividends"]["AAA"]["payments"] = []
        args["dividends"]["AAA"]["status"] = "no_events_reported"
        (unknown,) = await self.calculate(args | {"accept_provisional_dividends": True})
        self.assertNotIn("total", unknown["paths"]["portfolio"])
        args["dividends"]["AAA"]["status"] = "verified"
        (zero,) = await self.calculate(args)
        self.assertEqual(zero["paths"]["portfolio"]["price"], zero["paths"]["portfolio"]["total"])
        args["dividends"]["AAA"]["payments"] = [{"ex_date": dates[1], "amount": None}]
        (unresolved,) = await self.calculate(args)
        self.assertNotIn("total", unresolved["paths"]["portfolio"])


class BistBacktestIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_action_batch_distinguishes_empty_unresolved_and_unavailable(self):
        def vendor(ticker):
            if ticker == "OUTAGE":
                raise RuntimeError("provider detail that should be hidden")
            return {
                "d": {
                    "AAA": [_dividend("2024-06-03", 125), _bonus("2025-04-01", 150)],
                    "EMPTY": [],
                    "AMBIG": [_dividend("2024-06-03", 125), _bonus("2024-06-03", 100)],
                    "UNDATED": [_dividend("2024-06-03", 100) | {"SHHE_TARIH": -62135596800000}],
                    "RIGHTS": [
                        _dividend("2024-06-03", 100),
                        {
                            "SHT_KODU": "01",
                            "SHHE_TARIH": _stamp("2024-07-01"),
                            "SHHE_BDLI_ORAN": 50,
                        },
                    ],
                    "MALFORMED": [_dividend("2024-06-03", "NaN")],
                }[ticker]
            }

        req = bist_corporate_actions.CorporateActionsRequest(
            symbols=[
                "XIST:AAA",
                "EMPTY.IS",
                "XIST:AMBIG",
                "XIST:UNDATED",
                "XIST:RIGHTS",
                "XIST:OUTAGE",
                "XIST:MALFORMED",
            ],
            start="2024-01-01",
            end="2024-12-31",
        )
        with patch(
            "borsapy._providers.isyatirim.IsYatirimProvider._fetch_sermaye_data", side_effect=vendor
        ):
            result = await bist_corporate_actions.SPEC.handler(req)
            with self.assertRaisesRegex(ToolError, "distinct qualified BIST"):
                await bist_corporate_actions.SPEC.handler(
                    req.model_copy(update={"symbols": ["XIST:AAA", "AAA.IS"]})
                )
        data = result.payload
        self.assertEqual(
            data["dividends"]["XIST:AAA"]["payments"],
            [{"ex_date": "2024-06-03", "reported_amount": 1.25, "amount": 0.5}],
        )
        self.assertEqual(data["capital_actions"]["XIST:AAA"][0]["date"], "2025-04-01")
        for ticker, status in (
            ("AAA", "provisional"),
            ("EMPTY", "no_events_reported"),
            ("AMBIG", "unresolved"),
            ("UNDATED", "unresolved"),
            ("RIGHTS", "unresolved"),
            ("OUTAGE", "unavailable"),
            ("MALFORMED", "unavailable"),
        ):
            self.assertEqual(data["coverage"][f"XIST:{ticker}"]["status"], status)
        self.assertIsNone(data["dividends"]["XIST:AMBIG"]["payments"][0]["amount"])
        self.assertNotIn("provider detail", result.text)

    async def test_six_holding_backtest_chains_evidence_for_two_windows(self):
        registry = catalog_tool_registry()
        state = ToolSessionState()
        holdings = [
            "XIST:CCOLA",
            "XIST:TUPRS",
            "XIST:TCELL",
            "XIST:BIMAS",
            "XIST:MAVI",
            "XIST:FROTO",
        ]
        dates = ["2024-01-02", "2024-06-03", "2025-01-02", "2025-06-02", "2026-01-02"]
        symbols = [*holdings, "USDTRY=X", "XIST:XU100"]

        async def fetch(symbol, *_, **__):
            levels = [10, 11, 12, 13, 14] if symbol == "USDTRY=X" else [100, 96, 110, 108, 120]
            kind = (
                "fx" if symbol == "USDTRY=X" else "index" if symbol == "XIST:XU100" else "security"
            )
            return Bars(
                rows=[
                    dict(date=date, open=level, high=level, low=level, close=level, volume=100)
                    for date, level in zip(dates, levels, strict=True)
                ],
                instrument=Instrument(kind, f"{kind}:{symbol}", canonical(symbol)),
                currency=None if symbol == "XIST:XU100" else "TRY",
                price_basis="split_adjusted" if symbol in holdings else "quoted",
            )

        async def call(name, args):
            result = await dispatch(name, args, registry=registry, session_state=state)
            self.assertTrue(result.ok, result.text)
            return result

        with (
            patch.object(aligned_prices, "fetch_bars", fetch),
            patch.object(prices, "fetch_bars", fetch),
            patch(
                "borsapy._providers.isyatirim.IsYatirimProvider._fetch_sermaye_data",
                return_value={"d": [_dividend(dates[1], 100), _dividend(dates[3], 100)]},
            ),
        ):
            price_window = {"interval": "1d", **_window(dates[0], dates[-1])}
            aligned = await call("data_market_aligned_prices", {"symbols": symbols, **price_window})
            calendar = await call("data_market_prices", {"symbol": "XIST:XU100", **price_window})
            actions = await call(
                "data_market_bist_corporate_actions",
                {"symbols": holdings, **_window(dates[0], dates[-1])},
            )
        basket_ref = f"prev:{aligned.evidence_id}"
        result = await call(
            "compute_portfolio_backtest",
            {
                "dates": f"{basket_ref}.dates",
                "prices": f"{basket_ref}.series",
                "price_metadata": f"{basket_ref}.per_symbol",
                "periods_per_year": f"{basket_ref}.periods_per_year",
                "calendar_dates": f"prev:{calendar.evidence_id}.dates",
                "dividends": f"prev:{actions.evidence_id}.dividends",
                "windows": [_window(dates[0], dates[-1]), _window(dates[2], dates[-1])],
                "weights": dict(zip(holdings, (0.20, 0.18, 0.15, 0.12, 0.12, 0.08), strict=True)),
                "cash_weight": 0.15,
                "cash_rate_annual": 0.04,
                "price_currency": "TRY",
                "reporting_currency": "USD",
                "fx_symbol": "USDTRY=X",
                "price_benchmark": "XIST:XU100",
                "rebalance": "month_end",
                "accept_provisional_dividends": True,
            },
        )
        self.assertEqual(len(result.payload["windows"]), 2)
        for window in result.payload["windows"]:
            price, total = window["results"][:2]
            self.assertEqual(len(window["results"]), 15)
            self.assertEqual((price["basis"], total["basis"]), ("price", "provisional_total"))
            self.assertGreater(total["cumulative_return"], price["cumulative_return"])
            self.assertIsNone(total["excess_return"])
        self.assertLess(len(result.text), 5000)
