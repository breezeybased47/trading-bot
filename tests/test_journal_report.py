"""
Tests for Module 8 analysis (journal_report). Trades injected directly — no DB.
Run:  ./venv/bin/python -m unittest tests.test_journal_report -v
"""

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from modules import journal_report as jr             # noqa: E402


def _trades():
    rows = []
    # CHOPPY @ power_hour: consistent losers (varied so std>0 for a real t-stat)
    for i in range(10):
        rows.append({"regime": "CHOPPY", "time_bucket": "power_hour",
                     "strategy": "momentum", "sizing_model": "fixed",
                     "pnl": -4.0 if i % 2 else -6.0})
    # TRENDING_UP @ morning: consistent winners
    for i in range(10):
        rows.append({"regime": "TRENDING_UP", "time_bucket": "morning",
                     "strategy": "momentum", "sizing_model": "fixed",
                     "pnl": 9.0 if i % 2 else 11.0})
    return rows


class TestAnalyze(unittest.TestCase):
    def setUp(self):
        self.a = jr.analyze(_trades(), min_sample=8)

    def test_overall(self):
        self.assertEqual(self.a["n"], 20)
        self.assertAlmostEqual(self.a["win_rate"], 0.5)
        self.assertAlmostEqual(self.a["expectancy"], 2.5)

    def test_by_regime(self):
        self.assertAlmostEqual(self.a["by_regime"]["CHOPPY"]["expectancy"], -5.0)
        self.assertAlmostEqual(self.a["by_regime"]["TRENDING_UP"]["expectancy"], 10.0)

    def test_flags_negative_regime(self):
        flagged = [(f["dimension"], f["value"]) for f in self.a["flags"]]
        self.assertIn(("regime", "CHOPPY"), flagged)
        self.assertIn(("time_of_day", "power_hour"), flagged)
        # winning tags are not flagged
        self.assertNotIn(("regime", "TRENDING_UP"), flagged)

    def test_t_stat_strength(self):
        choppy_flag = next(f for f in self.a["flags"]
                           if f["dimension"] == "regime" and f["value"] == "CHOPPY")
        self.assertEqual(choppy_flag["strength"], "strong")   # consistent loss, |t| high

    def test_best_worst_time(self):
        self.assertEqual(self.a["best_time"], "morning")
        self.assertEqual(self.a["worst_time"], "power_hour")

    def test_worst_combos(self):
        combos = [c["combo"] for c in self.a["worst_combos"]]
        self.assertIn("CHOPPY @ power_hour", combos)


class TestScorecard(unittest.TestCase):
    def setUp(self):
        self.trades = [
            {"pnl": 100.0, "win": 1, "strategy": "momentum", "ticker": "AAPL",
             "entry_ts": "2026-08-05T10:00:00-04:00", "exit_ts": "2026-08-05T10:30:00-04:00",
             "exit_reason": "profit target", "max_favorable_pct": 0.02},
            {"pnl": 40.0, "win": 1, "strategy": "momentum", "ticker": "NVDA",
             "entry_ts": "2026-08-05T11:00:00-04:00", "exit_ts": "2026-08-05T11:20:00-04:00",
             "exit_reason": "Trailing stop @ 210", "max_favorable_pct": 0.03},
            {"pnl": -50.0, "win": 0, "strategy": "mean_reversion", "ticker": "WMT",
             "entry_ts": "2026-08-05T12:00:00-04:00", "exit_ts": "2026-08-05T12:10:00-04:00",
             "exit_reason": "Price 100 reached VWAP 99", "max_favorable_pct": 0.0},
        ]
        self.sc = jr.scorecard(self.trades)

    def test_headline_numbers(self):
        self.assertEqual(self.sc["n"], 3)
        self.assertAlmostEqual(self.sc["net_pnl"], 90.0)
        self.assertAlmostEqual(self.sc["win_rate"], 2 / 3)
        self.assertAlmostEqual(self.sc["avg_win"], 70.0)      # (100+40)/2
        self.assertAlmostEqual(self.sc["avg_loss"], -50.0)

    def test_best_worst_strategy(self):
        self.assertEqual(self.sc["best_strategy"], "momentum")
        self.assertEqual(self.sc["worst_strategy"], "mean_reversion")

    def test_hold_and_frequency(self):
        self.assertAlmostEqual(self.sc["avg_hold_min"], 20.0)   # (30+20+10)/3
        self.assertEqual(self.sc["days"], 1)
        self.assertAlmostEqual(self.sc["trades_per_day"], 3.0)

    def test_exit_buckets(self):
        self.assertEqual(self.sc["exit_reasons"]["mean-reversion target (VWAP)"], 1)
        self.assertEqual(self.sc["exit_reasons"]["trailing stop"], 1)
        self.assertEqual(self.sc["exit_reasons"]["profit target"], 1)

    def test_text_renders(self):
        txt = jr.scorecard_text(self.sc)
        self.assertIn("SCORECARD", txt)
        self.assertIn("GREEN", txt)   # net +$90

    def test_empty_scorecard(self):
        self.assertEqual(jr.scorecard([])["n"], 0)
        self.assertIn("no closed trades", jr.scorecard_text({"n": 0}))


class TestWeekly(unittest.TestCase):
    def _mk(self, days_ago, pnl, strat="momentum"):
        ts = (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()
        return {"entry_ts": ts, "exit_ts": ts, "pnl": pnl, "win": 1 if pnl > 0 else 0,
                "strategy": strat, "ticker": "AAPL", "exit_reason": "profit target",
                "max_favorable_pct": 0.0}

    def test_recent_trades_filters_by_date(self):
        trades = [self._mk(2, 5.0), self._mk(30, -5.0)]     # one this week, one a month ago
        out = jr.recent_trades(7, trades)
        self.assertEqual(len(out), 1)

    def test_daily_breakdown(self):
        mk = lambda d, pnl: {"exit_ts": d + "T14:00:00-04:00",
                             "entry_ts": d + "T13:00:00-04:00", "pnl": pnl}
        rows = jr.daily_breakdown(10, [mk("2026-08-05", 20.0), mk("2026-08-05", -5.0),
                                       mk("2026-08-04", 10.0)])
        self.assertEqual(rows[0]["date"], "2026-08-05")     # newest first
        self.assertAlmostEqual(rows[0]["net_pnl"], 15.0)    # 20 - 5
        self.assertEqual(rows[0]["trades"], 2)
        self.assertEqual(rows[0]["win_rate"], 50)
        self.assertEqual(rows[1]["date"], "2026-08-04")

    def test_equity_curve(self):
        mk = lambda d, pnl: {"exit_ts": d + "T14:00:00-04:00",
                             "entry_ts": d + "T13:00:00-04:00", "pnl": pnl}
        curve = jr.equity_curve([mk("2026-08-04", 10.0), mk("2026-08-05", -3.0),
                                 mk("2026-08-05", 5.0)])
        self.assertEqual([p["date"] for p in curve], ["2026-08-04", "2026-08-05"])
        self.assertAlmostEqual(curve[0]["cum_pnl"], 10.0)    # day 1 running total
        self.assertAlmostEqual(curve[1]["cum_pnl"], 12.0)    # 10 - 3 + 5

    def test_run_weekly_writes_and_appends(self):
        fake = [self._mk(1, 20.0), self._mk(2, -10.0)]
        path = os.path.join(tempfile.mkdtemp(prefix="weekly_"), "hist.json")
        with mock.patch.object(jr.journal, "closed_trades", return_value=fake):
            snap = jr.run_weekly(history_file=path, send=False)
            self.assertEqual(snap["week_trades"], 2)
            self.assertAlmostEqual(snap["week_net"], 10.0)
            self.assertEqual(len(json.load(open(path))), 1)   # snapshot written
            jr.run_weekly(history_file=path, send=False)
            self.assertEqual(len(json.load(open(path))), 2)   # appends, not overwrites


class TestTextReport(unittest.TestCase):
    def test_empty(self):
        self.assertIn("no closed trades", jr.text_report({"n": 0}))

    def test_readable(self):
        txt = jr.text_report(jr.analyze(_trades(), min_sample=8))
        self.assertIn("SUGGESTED FILTERS", txt)
        self.assertIn("CHOPPY", txt)


if __name__ == "__main__":
    unittest.main(verbosity=2)
