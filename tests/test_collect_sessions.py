import datetime as dt
import json
import pathlib
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import patch

import pandas as pd

from scripts import collect as collector

UTC = dt.timezone.utc
SINCE = "2026-10-01"


def stamp(s):
    return dt.datetime.fromisoformat(s).replace(tzinfo=UTC)


def sessions(s):
    return collector.completed_us_equity_sessions(SINCE, stamp(s))


def fake_prices(today_price):
    dates = sorted(sessions("2026-12-11T15:57:07"))[-35:]
    dates += ["2026-12-11"]
    idx = pd.DatetimeIndex(dates, tz="America/New_York")
    return pd.DataFrame(
        {"Close": [52.21] * (len(idx) - 1) + [today_price],
         "Adj Close": [51.00] * (len(idx) - 1) + [today_price],
         "Dividends": [0.0] * (len(idx) - 1) + [1.0]},
        index=idx,
    )


class SessionTests(unittest.TestCase):
    def test_dec_11_intraday_regression(self):
        with patch.object(collector.yf, "Ticker") as ticker:
            ticker.return_value.history.return_value = fake_prices(52.7199)
            prices, dividends, _, excluded = collector.fetch_history(
                "JEPQ", SINCE, sessions("2026-12-11T15:57:07"))
        self.assertEqual(prices[-1][:2], ["2026-12-10", 52.21])
        self.assertEqual(excluded, ["2026-12-11"])
        self.assertEqual(dividends[-1], ("2026-12-11", 1.0))

    def test_late_feed_keeps_prior_close(self):
        with patch.object(collector.yf, "Ticker") as ticker:
            ticker.return_value.history.return_value = fake_prices(52.86).iloc[:-1]
            prices, _, _, _ = collector.fetch_history("JEPQ", SINCE, sessions("2026-12-12T12:08"))
        self.assertEqual(prices[-1][:2], ["2026-12-10", 52.21])

    def test_freshness_rejects_interior_gap_and_ignores_holidays(self):
        eligible = sessions("2026-12-28T15:00")
        rows = [["2026-12-22", 10, 10], ["2026-12-24", 12, 12]]
        state = collector.price_freshness(rows, eligible)
        self.assertEqual(state["expectedAsOf"], "2026-12-24")
        self.assertEqual(state["asOf"], "2026-12-24")
        self.assertEqual(state["missingSessions"], ["2026-12-23"])
        self.assertFalse(state["fresh"])
        self.assertTrue(collector.price_freshness(
            rows + [["2026-12-23", 11, 11]], eligible)["fresh"])
        self.assertFalse(collector.price_freshness([], eligible)["fresh"])

    def test_retry_backfills_gap_without_splicing_or_duplicate_rows(self):
        completed = sessions("2026-12-15T12:00")
        days = sorted(completed)[-35:]
        full = pd.DataFrame({"Close": [52.0] * len(days), "Adj Close": [51.0] * len(days)},
                            index=pd.DatetimeIndex(days, tz="America/New_York"))
        initial = full.drop(full.index[-2])
        diag = {}
        with (patch.object(collector.yf, "Ticker") as ticker,
              patch.object(collector, "fetch_info", return_value={"name": "JEPQ"}),
              patch.object(collector, "fetch_nasdaq_dividends", return_value=([], None, {})),
              patch.object(collector, "fetch_calendar", return_value={})):
            ticker.return_value.history.side_effect = [initial, full]
            result, _ = collector.collect("JEPQ", SINCE, {}, "2026-12-15", completed, diagnostics=diag)
        self.assertEqual([r[0] for r in result["prices"]], days)
        self.assertEqual(len(set(r[0] for r in result["prices"])), len(days))
        self.assertEqual(diag["priceAttempts"][0]["missingSessions"], [days[-2]])
        self.assertTrue(diag["priceAttempts"][1]["selected"])
        self.assertTrue(diag["priceAttempts"][1]["fresh"])

    def test_nonregression_rejects_lost_middle_price(self):
        eligible = sessions("2026-12-15T12:00")
        old = [["2026-12-10", 10, 10], ["2026-12-11", 11, 11]]
        new = [old[0], ["2026-12-14", 12, 12]]
        with self.assertRaisesRegex(RuntimeError, "기존 마감 가격 누락"):
            collector.check_price_regression(old, new, eligible)

    def test_invalid_adjusted_price_cannot_reach_return_chart(self):
        feed = fake_prices(52.86)
        feed.iloc[-1, 1] = float("nan")
        with patch.object(collector.yf, "Ticker") as ticker:
            ticker.return_value.history.return_value = feed
            with self.assertRaisesRegex(RuntimeError, "수정주가"):
                collector.fetch_history("JEPQ", SINCE, sessions("2026-12-12T12:08"))

    def test_provider_returns_latest_date_with_nan_close(self):
        feed = fake_prices(float("nan"))
        diag = {}
        with patch.object(collector.yf, "Ticker") as ticker:
            ticker.return_value.history.return_value = feed
            eligible = sessions("2026-12-12T12:08")
            prices, _, _, _ = collector.fetch_history("JEPQ", SINCE, eligible, diagnostics=diag)
        self.assertEqual(diag["providerLastDate"], "2026-12-11")
        self.assertEqual(diag["invalidCloseDates"], ["2026-12-11"])
        self.assertEqual(collector.price_freshness(prices, eligible)["missingSessions"], ["2026-12-11"])

    def test_dec_24_early_close_and_dec_25_holiday(self):
        self.assertNotIn("2026-12-24", sessions("2026-12-24T17:59"))
        self.assertNotIn("2026-12-24", sessions("2026-12-24T18:14:59"))
        self.assertIn("2026-12-24", sessions("2026-12-24T18:15"))
        self.assertNotIn("2026-12-25", sessions("2026-12-28T15:00"))

    def test_daylight_saving_regular_close(self):
        def completed(s):
            return collector.completed_us_equity_sessions("2026-06-01", stamp(s))
        self.assertNotIn("2026-06-12", completed("2026-06-12T20:14:59"))
        self.assertIn("2026-06-12", completed("2026-06-12T20:15"))

    def test_exact_ex_date_and_independent_fx(self):
        day = "2026-12-11"
        dividends = [{"ex": day, "pay": day}]
        historical = [["2026-12-10", 52.21, 52.21]]
        fx = {day: 1400}
        row = collector.attach_close_fx(dividends, historical, fx, "2026-12-12")[0]
        self.assertIsNone(row["close"])
        self.assertEqual(row["fx"], 1400)
        self.assertEqual(collector.attach_close_fx(
            dividends, historical + [[day, 52.86, 52.86]], fx, "2026-12-12")[0]["close"], 52.86)

    def test_pending_row_can_be_rejected_but_confirmed_data_cannot_regress(self):
        old = [["2026-12-10", 52.21, 52.21], ["2026-12-11", 52.7199, 52.7199]]
        new = [old[0]]
        collector.check_price_regression(old, new, sessions("2026-12-11T16:00"))
        with self.assertRaises(RuntimeError):
            collector.check_price_regression(old, new, sessions("2026-12-12T12:08"))

    def test_entry_point_preserves_fx_and_reconciles_same_date(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            data = root / "data"
            tdir = data / "t"
            (root / "tickers.json").write_text(
                json.dumps({"tickers": ["JEPQ"], "benchmarks": [], "since": SINCE}))
            fx_frame = pd.DataFrame({"Close": [1400]}, index=pd.DatetimeIndex(["2026-12-11"]))
            equity = [fake_prices(52.7199)]

            def ticker(symbol):
                class Ticker:
                    def history(self, **_):
                        return fx_frame if symbol == "KRW=X" else equity[0]

                return Ticker()

            cls = dt.datetime

            class Clock(cls):
                instant = stamp("2026-12-11T15:57:07")

                @classmethod
                def now(cls, tz=None):
                    return cls.instant.astimezone(tz)

            with (patch.object(collector, "ROOT", root),
                  patch.object(collector, "DATA", data),
                  patch.object(collector, "TDIR", tdir),
                  patch.object(collector.dt, "datetime", Clock),
                  patch.object(collector.yf, "Ticker", side_effect=ticker),
                  patch.object(collector, "fetch_info", return_value={"name": "JEPQ"}),
                  patch.object(collector, "fetch_nasdaq_dividends", return_value=([], None, {})),
                  patch.object(collector, "fetch_calendar", return_value={}),
                  patch.object(collector.time, "sleep"),
                  redirect_stdout(StringIO())):
                self.assertEqual(collector.main(), 0)
                out = tdir / "JEPQ.json"
                record = json.loads(out.read_text())
                self.assertEqual(record["asOf"], "2026-12-10")
                self.assertIsNone(record["dividends"][-1]["close"])
                Clock.instant = stamp("2026-12-11T21:14:59")
                self.assertEqual(collector.main(), 0)
                self.assertEqual(json.loads(out.read_text())["asOf"], "2026-12-10")
                Clock.instant = stamp("2026-12-12T12:07:55")
                equity[0] = fake_prices(52.85).iloc[:-1]
                self.assertEqual(collector.main(), 1)
                stale = json.loads((data / "index.json").read_text())
                self.assertEqual(stale["expectedAsOf"], "2026-12-11")
                self.assertEqual(stale["log"]["JEPQ"]["priceStatus"], "stale")
                self.assertTrue(stale["log"]["JEPQ"]["ok"])
                self.assertFalse(stale["log"]["JEPQ"]["fresh"])
                self.assertEqual(stale["log"]["JEPQ"]["missingSessions"], ["2026-12-11"])
                self.assertEqual(len(stale["log"]["JEPQ"]["priceAttempts"]), 2)
                self.assertEqual(json.loads(out.read_text())["asOf"], "2026-12-10")
                equity[0] = fake_prices(52.85)
                self.assertEqual(collector.main(), 0)
                fresh = json.loads((data / "index.json").read_text())
                self.assertEqual(fresh["log"]["JEPQ"]["priceStatus"], "fresh")
                self.assertEqual(fresh["log"]["JEPQ"]["missingSessions"], [])
                equity[0] = fake_prices(52.86)
                equity[0].iloc[-2, 1] = 51.01
                self.assertEqual(collector.main(), 0)
                corrected = json.loads(out.read_text())
                self.assertEqual(corrected["prices"][-2], ["2026-12-10", 52.21, 51.01])
                self.assertEqual(corrected["prices"][-1][:2], ["2026-12-11", 52.86])
                self.assertEqual(sum(r[0] == "2026-12-11" for r in corrected["prices"]), 1)
                self.assertEqual(corrected["dividends"][-1]["close"], 52.86)
                self.assertEqual(corrected["dividends"][-1]["fx"], 1400)
                before = out.read_bytes()
                self.assertEqual(collector.main(), 0)
                self.assertEqual(before, out.read_bytes())
