"""
journal_report.py  —  Module 8 analysis: weekly auto-analysis of the journal.

WHY
---
This is the point of the whole exercise. The journal records the conditions of
every trade; this turns that into plain-English answers:

  - win rate & expectancy by REGIME
  - best / worst TIME OF DAY
  - worst-performing TAG COMBINATIONS (e.g. "CHOPPY @ power_hour")
  - and most importantly: it flags any tag whose expectancy is negative with
    enough samples, and SUGGESTS a concrete filter rule you could turn on.

Expectancy = average $ P&L per trade. Each group also gets a t-stat
(mean / standard error) so you can tell a real signal from noise — a -$5
expectancy over 8 trades with t≈-0.4 is noise; the same over 40 trades with
t≈-3 is a habit worth blocking. Stdlib statistics only.
"""

import json
import logging
import math
import os
import statistics
from datetime import datetime, timedelta, timezone
from typing import Callable, List, Optional

import config
from modules import journal

logger = logging.getLogger(__name__)


def _agg(trades: List[dict], key_fn: Callable[[dict], Optional[str]]) -> dict:
    groups = {}
    for t in trades:
        k = key_fn(t)
        if k is None:
            continue
        groups.setdefault(k, []).append(float(t.get("pnl") or 0.0))
    out = {}
    for k, pnls in groups.items():
        n = len(pnls)
        wins = sum(1 for p in pnls if p > 0)
        mean = sum(pnls) / n
        sd = statistics.stdev(pnls) if n >= 2 else 0.0
        t_stat = (mean / (sd / math.sqrt(n))) if sd > 0 else None
        out[k] = {"n": n, "wins": wins, "win_rate": wins / n, "expectancy": mean,
                  "total_pnl": sum(pnls), "std": sd, "t_stat": t_stat}
    return out


def analyze(trades: Optional[List[dict]] = None, min_sample: Optional[int] = None) -> dict:
    """Compute the full analysis dict from closed champion trades."""
    trades = journal.closed_trades() if trades is None else trades
    min_sample = min_sample or config.REPORT_MIN_SAMPLE
    if not trades:
        return {"n": 0}

    pnls = [float(t.get("pnl") or 0.0) for t in trades]
    n = len(pnls)
    wins = sum(1 for p in pnls if p > 0)

    by_regime = _agg(trades, lambda t: t.get("regime") or "UNKNOWN")
    by_time = _agg(trades, lambda t: t.get("time_bucket") or "?")
    by_strategy = _agg(trades, lambda t: t.get("strategy") or "?")
    by_sizing = _agg(trades, lambda t: t.get("sizing_model") or "?")
    combos = _agg(trades, lambda t: "%s @ %s" % (t.get("regime") or "?", t.get("time_bucket") or "?"))

    # Flag negative-expectancy tags with enough evidence, suggest a filter.
    flags = []
    for dim, agg in (("regime", by_regime), ("time_of_day", by_time),
                     ("strategy", by_strategy), ("sizing", by_sizing)):
        for val, s in agg.items():
            if s["n"] >= min_sample and s["expectancy"] < 0:
                flags.append({
                    "dimension": dim, "value": val, "n": s["n"],
                    "expectancy": round(s["expectancy"], 2),
                    "win_rate": round(s["win_rate"], 3),
                    "t_stat": round(s["t_stat"], 2) if s["t_stat"] is not None else None,
                    "strength": _strength(s["t_stat"]),
                    "suggestion": "Consider avoiding %s=%s — avg $%.2f/trade over %d trades (win %.0f%%)"
                                  % (dim, val, s["expectancy"], s["n"], s["win_rate"] * 100),
                })
    flags.sort(key=lambda f: f["expectancy"])

    def _best_worst(agg):
        elig = {k: v for k, v in agg.items() if v["n"] >= min_sample} or agg
        if not elig:
            return (None, None)
        best = max(elig, key=lambda k: elig[k]["expectancy"])
        worst = min(elig, key=lambda k: elig[k]["expectancy"])
        return (best, worst)

    best_time, worst_time = _best_worst(by_time)
    worst_combos = sorted(
        [{"combo": k, **v} for k, v in combos.items() if v["n"] >= min_sample],
        key=lambda c: c["expectancy"])[:3]

    return {
        "n": n, "wins": wins, "win_rate": wins / n,
        "total_pnl": sum(pnls), "expectancy": sum(pnls) / n,
        "by_regime": by_regime, "by_time": by_time,
        "by_strategy": by_strategy, "by_sizing": by_sizing,
        "best_time": best_time, "worst_time": worst_time,
        "worst_combos": worst_combos, "flags": flags,
        "min_sample": min_sample,
    }


def _strength(t_stat) -> str:
    if t_stat is None:
        return "n/a"
    a = abs(t_stat)
    if a >= 2.5:
        return "strong"
    if a >= 1.5:
        return "moderate"
    return "weak/noise"


def _exit_category(reason: str) -> str:
    """Bucket a raw exit_reason string into a human category."""
    r = (reason or "").lower()
    if "vwap" in r:                         return "mean-reversion target (VWAP)"
    if "trailing stop" in r:                return "trailing stop"
    if "hard stop" in r:                    return "hard stop"
    if "crossed below" in r:                return "momentum faded (RSI)"
    if "partial" in r or "tier" in r:       return "scaled out (partial)"
    if "profit target" in r:                return "profit target"
    if "end-of-day" in r or "flatten" in r or "forced close" in r:
        return "end of day"
    return "other"


def _parse(ts: Optional[str]) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(ts) if ts else None
    except (ValueError, TypeError):
        return None


def scorecard(trades: Optional[List[dict]] = None) -> dict:
    """
    The plain-English 'is it working?' scorecard: net P&L, win rate, average win
    vs loss, expectancy, profit factor, trades/day, hold time, best/worst
    strategy & ticker, and how trades actually exit. Pure stdlib.
    """
    trades = journal.closed_trades() if trades is None else trades
    n = len(trades)
    if n == 0:
        return {"n": 0}

    pnls   = [float(t.get("pnl") or 0.0) for t in trades]
    wins   = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]
    gross_win  = sum(wins)
    gross_loss = abs(sum(losses))
    avg_win  = gross_win / len(wins) if wins else 0.0
    avg_loss = -gross_loss / len(losses) if losses else 0.0   # negative number

    holds, days = [], set()
    for t in trades:
        e, x = _parse(t.get("entry_ts")), _parse(t.get("exit_ts"))
        if e and x:
            holds.append((x - e).total_seconds() / 60.0)
        if e:
            days.add(e.date())

    exits: dict = {}
    for t in trades:
        c = _exit_category(t.get("exit_reason"))
        exits[c] = exits.get(c, 0) + 1

    by_strategy = _agg(trades, lambda t: t.get("strategy") or "?")
    by_ticker   = _agg(trades, lambda t: t.get("ticker") or "?")

    def _rank(agg, best=True):
        if not agg:
            return None
        return (max if best else min)(agg, key=lambda k: agg[k]["expectancy"])

    mfes = [float(t.get("max_favorable_pct") or 0.0) for t in trades]

    return {
        "n": n, "net_pnl": sum(pnls), "win_rate": len(wins) / n,
        "avg_win": avg_win, "avg_loss": avg_loss,
        "wl_ratio": (avg_win / abs(avg_loss)) if avg_loss else None,
        "expectancy": sum(pnls) / n,
        "profit_factor": (gross_win / gross_loss) if gross_loss else None,
        "trades_per_day": n / len(days) if days else n,
        "days": len(days),
        "avg_hold_min": sum(holds) / len(holds) if holds else 0.0,
        "avg_mfe_pct": sum(mfes) / n,
        "by_strategy": by_strategy, "by_ticker": by_ticker,
        "best_strategy": _rank(by_strategy, True),
        "worst_strategy": _rank(by_strategy, False),
        "best_ticker": _rank(by_ticker, True),
        "worst_ticker": _rank(by_ticker, False),
        "exit_reasons": dict(sorted(exits.items(), key=lambda kv: -kv[1])),
    }


def scorecard_text(sc: Optional[dict] = None) -> str:
    sc = sc or scorecard()
    if sc.get("n", 0) == 0:
        return "SCORECARD — no closed trades yet. Let it run, then check back."
    g = "GREEN" if sc["net_pnl"] > 0 else "RED"
    wl = "%.2f" % sc["wl_ratio"] if sc["wl_ratio"] else "n/a"
    pf = "%.2f" % sc["profit_factor"] if sc["profit_factor"] else "n/a"
    L = [
        "SCORECARD  (%d trades over %d day(s)) — %s" % (sc["n"], sc["days"], g),
        "  Net P&L        $%+.2f   (expectancy $%+.2f/trade)" % (sc["net_pnl"], sc["expectancy"]),
        "  Win rate       %.0f%%   (avg win $%+.2f vs avg loss $%.2f, ratio %s)"
        % (sc["win_rate"] * 100, sc["avg_win"], sc["avg_loss"], wl),
        "  Profit factor  %s   (>1 makes money)" % pf,
        "  Trades/day     %.1f    avg hold %.1f min" % (sc["trades_per_day"], sc["avg_hold_min"]),
        "  Best strategy  %s     worst %s" % (sc["best_strategy"], sc["worst_strategy"]),
        "  Best ticker    %s     worst %s" % (sc["best_ticker"], sc["worst_ticker"]),
        "  How trades exit:",
    ]
    for cat, cnt in sc["exit_reasons"].items():
        L.append("     %-28s %3d  (%.0f%%)" % (cat, cnt, 100 * cnt / sc["n"]))
    return "\n".join(L)


def text_report(analysis: Optional[dict] = None) -> str:
    a = analysis or analyze()
    if a.get("n", 0) == 0:
        return "📓 JOURNAL REPORT — no closed trades yet. Let it run and trade, then check back."

    L = []
    L.append("📓 JOURNAL REPORT  (%d trades, win %.0f%%, total $%.2f, expectancy $%.2f/trade)"
             % (a["n"], a["win_rate"] * 100, a["total_pnl"], a["expectancy"]))

    L.append("\nWin rate & expectancy by REGIME:")
    for k, s in sorted(a["by_regime"].items(), key=lambda kv: kv[1]["expectancy"], reverse=True):
        L.append("  %-14s n=%-3d win%% %3.0f  exp $%7.2f" % (k, s["n"], s["win_rate"] * 100, s["expectancy"]))

    L.append("\nBy TIME OF DAY:")
    for k, s in sorted(a["by_time"].items(), key=lambda kv: kv[1]["expectancy"], reverse=True):
        L.append("  %-12s n=%-3d win%% %3.0f  exp $%7.2f" % (k, s["n"], s["win_rate"] * 100, s["expectancy"]))
    if a["best_time"]:
        L.append("  → best: %s   worst: %s" % (a["best_time"], a["worst_time"]))

    if a["worst_combos"]:
        L.append("\nWorst tag COMBINATIONS (n≥%d):" % a["min_sample"])
        for c in a["worst_combos"]:
            L.append("  %-22s n=%-3d exp $%7.2f" % (c["combo"], c["n"], c["expectancy"]))

    L.append("\n⚑ SUGGESTED FILTERS (negative expectancy, n≥%d):" % a["min_sample"])
    if a["flags"]:
        for f in a["flags"]:
            L.append("  [%s] %s" % (f["strength"], f["suggestion"]))
    else:
        L.append("  none — nothing is losing money with enough evidence yet. ✅")

    return "\n".join(L)


# ── Weekly auto-report (cron entrypoint) ──────────────────────────────────────

def recent_trades(days: int, trades: Optional[List[dict]] = None) -> List[dict]:
    """Closed trades whose ENTRY was within the last `days` days."""
    trades = journal.closed_trades() if trades is None else trades
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    out = []
    for t in trades:
        e = _parse(t.get("entry_ts"))
        if e is None:
            continue
        if e.tzinfo is None:
            e = e.replace(tzinfo=timezone.utc)
        if e >= cutoff:
            out.append(t)
    return out


def daily_breakdown(days: int = 10, trades: Optional[List[dict]] = None) -> List[dict]:
    """
    Realized P&L grouped by calendar day (ET) from closed trades, newest first —
    'how much did we make/lose each day'. Computed live, no cron needed. Journal
    timestamps already carry the ET offset, so .date() is the ET trading day.
    """
    trades = journal.closed_trades() if trades is None else trades
    by_day: dict = {}
    for t in trades:
        e = _parse(t.get("exit_ts") or t.get("entry_ts"))
        if e is None:
            continue
        key = e.date().isoformat()
        d = by_day.setdefault(key, {"date": key, "trades": 0, "net_pnl": 0.0, "wins": 0})
        p = float(t.get("pnl") or 0.0)
        d["trades"] += 1
        d["net_pnl"] += p
        d["wins"] += 1 if p > 0 else 0
    rows = sorted(by_day.values(), key=lambda r: r["date"], reverse=True)[:days]
    for r in rows:
        r["net_pnl"] = round(r["net_pnl"], 2)
        r["win_rate"] = round(100 * r["wins"] / r["trades"]) if r["trades"] else 0
    return rows


def equity_curve(trades: Optional[List[dict]] = None) -> List[dict]:
    """Cumulative realized P&L by ET day (chronological) — the equity/profit curve
    the dashboard plots. Each point is the running total after that day's trades."""
    trades = journal.closed_trades() if trades is None else trades
    by_day: dict = {}
    for t in trades:
        e = _parse(t.get("exit_ts") or t.get("entry_ts"))
        if e is None:
            continue
        key = e.date().isoformat()
        by_day[key] = by_day.get(key, 0.0) + float(t.get("pnl") or 0.0)
    out, cum = [], 0.0
    for day in sorted(by_day):
        cum += by_day[day]
        out.append({"date": day, "cum_pnl": round(cum, 2)})
    return out


def run_weekly(history_file: Optional[str] = None, send: bool = True) -> dict:
    """
    Compute this week's scorecard, append a snapshot to the history file (which
    the dashboard reads), and push the text to Telegram if configured. Returns
    the snapshot. This is what the weekly cron job calls.
    """
    week = scorecard(recent_trades(7))
    allt = scorecard()
    snap = {
        "date":           datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "week_trades":    week.get("n", 0),
        "week_net":       round(week.get("net_pnl", 0.0), 2),
        "week_win_rate":  round(week.get("win_rate", 0.0) * 100) if week.get("n") else 0,
        "alltime_trades": allt.get("n", 0),
        "alltime_net":    round(allt.get("net_pnl", 0.0), 2),
        "alltime_pf":     round(allt["profit_factor"], 2) if allt.get("profit_factor") else None,
    }

    path = history_file or config.WEEKLY_SCORECARD_FILE
    hist: List[dict] = []
    if os.path.exists(path):
        try:
            with open(path) as fh:
                hist = json.load(fh)
        except (ValueError, OSError):
            hist = []
    hist.append(snap)
    hist = hist[-52:]                                   # keep ~a year of weeks
    if os.path.dirname(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        json.dump(hist, fh, indent=2)

    if send:
        try:                                            # never let delivery break the cron
            from modules import alerts
            body = scorecard_text(week) if week.get("n") else "No trades in the last 7 days."
            alerts.send_report("WEEKLY SCORECARD — last 7 days\n" + body)
        except Exception as exc:
            logger.warning("weekly report send failed: %s", exc)
    logger.info("weekly scorecard written: %s", snap)
    return snap


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    print(scorecard_text(scorecard(recent_trades(7))))
    run_weekly()
