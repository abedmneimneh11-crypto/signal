#!/usr/bin/env python3
"""Walk-forward backtest -- ANALYSIS ONLY, no orders, no keys, no accounts.

Compares three strategies on Hyperliquid PUBLIC candles (not Bybit data):
  A. trend_pullback  - the monitor's current rules (4H ribbon trend, 1H confirm, 15M retest)
  B. breakout        - 4H ribbon trend + 1H range breakout with volume, fixed 2R target
  C. range_reversion - 4H ribbon shows NO trend; fade 1H Bollinger extremes, target = 1H mean

Conservative assumptions: entry at the close of the signal 15M candle, stop checked before
target when both fall inside one candle, round-trip fee charged, one trade at a time per coin.
Hyperliquid serves only the latest 5000 candles per timeframe, so the 15M test window is
about 52 days. A small sample proves little; past results do not predict the future.

Usage:
  python backtest.py --selftest     # offline logic checks
  python backtest.py [--post]       # live run; --post sends the summary to Discord
"""
import json
import os
import sys
import time
import urllib.request
from bisect import bisect_right

import monitor as m

COINS = [c.strip() for c in os.getenv(
    "BT_COINS", "BTC,ETH,SOL,XRP,DOGE,HYPE,AAVE,LINK,AVAX,SUI,ZEC,BNB").split(",") if c.strip()]
FEE_PCT = float(os.getenv("BT_FEE_PCT", "0.10"))        # round-trip fee, % of notional
MAX_BARS = int(os.getenv("BT_MAX_BARS", "192"))          # 15M bars (48h) before a time-out exit
SLEEP = float(os.getenv("BT_SLEEP", "6"))                # seconds between Hyperliquid requests
MS = {"15m": 900_000, "1h": 3_600_000, "4h": 14_400_000}
WARMUP = 120


# ---------------------------------------------------------------- strategies
def closes(rows):
    return [r["c"] for r in rows]


def hourly_close_event(c1, c15):
    """True only on the 15M bar where a 1H candle has just closed (one evaluation per hour)."""
    return c1 and c1[-1]["t"] + MS["1h"] == c15[-1]["t"] + MS["15m"]


def strat_trend(base, get):
    setup, _ = m.analyse(base, get)
    return setup


def strat_breakout(base, get):
    c4, c1, c15 = get("4h"), get("1h"), get("15m")
    if min(len(c4), len(c1), len(c15)) < 70 or not hourly_close_event(c1, c15):
        return None
    side = m.ribbon_side(closes(c4))
    if not side:
        return None
    ref = c1[-21:-1]
    hh, ll = max(c["h"] for c in ref), min(c["l"] for c in ref)
    avg_v = sum(c["v"] for c in ref) / len(ref)
    last1, prev1 = c1[-1], c1[-2]
    vol_ok = avg_v > 0 and last1["v"] > 1.5 * avg_v
    entry = c15[-1]["c"]
    if side == "LONG" and vol_ok and last1["c"] > hh and prev1["c"] <= hh:
        pass
    elif side == "SHORT" and vol_ok and last1["c"] < ll and prev1["c"] >= ll:
        pass
    else:
        return None
    dist = min(max(1.5 * m.atr(c1), entry * m.STOP_MIN), entry * m.STOP_MAX)
    sign = 1 if side == "LONG" else -1
    return {"side": side, "entry": entry, "stop": entry - sign * dist, "tp1": entry + sign * 2 * dist,
            "rr": 2.0}


def strat_range(base, get):
    c4, c1, c15 = get("4h"), get("1h"), get("15m")
    if min(len(c4), len(c1), len(c15)) < 70 or not hourly_close_event(c1, c15):
        return None
    if m.ribbon_side(closes(c4)) is not None:
        return None                       # only trade when the 4H shows no trend
    cl1 = closes(c1)
    lo, mid, hi = m.bollinger(cl1)
    entry = c15[-1]["c"]
    bull = c15[-1]["c"] > c15[-1]["o"]
    if cl1[-1] < lo and bull:
        side, tp = "LONG", mid
    elif cl1[-1] > hi and not bull:
        side, tp = "SHORT", mid
    else:
        return None
    dist = min(max(1.5 * m.atr(c1), entry * m.STOP_MIN), entry * m.STOP_MAX)
    reward = (tp - entry) if side == "LONG" else (entry - tp)
    if reward <= 0 or reward / dist < m.MIN_RR:
        return None
    sign = 1 if side == "LONG" else -1
    return {"side": side, "entry": entry, "stop": entry - sign * dist, "tp1": tp, "rr": reward / dist}


STRATEGIES = {"trend_pullback": strat_trend, "breakout": strat_breakout, "range_reversion": strat_range}


# ---------------------------------------------------------------- simulation
def simulate(c15, i, setup, fee_pct=FEE_PCT, max_bars=MAX_BARS):
    """Return (exit_index, net_R) for a trade opened at the close of candle i."""
    side, entry, stop, tp = setup["side"], setup["entry"], setup["stop"], setup["tp1"]
    dist = abs(entry - stop)
    fee_r = fee_pct / 100.0 * entry / dist
    last = min(len(c15) - 1, i + max_bars)
    for j in range(i + 1, last + 1):
        h, l = c15[j]["h"], c15[j]["l"]
        hit_stop = h >= stop if side == "SHORT" else l <= stop
        hit_tp = l <= tp if side == "SHORT" else h >= tp
        if hit_stop:                       # conservative: stop first when both are inside one candle
            return j, -1.0 - fee_r
        if hit_tp:
            return j, abs(tp - entry) / dist - fee_r
    close = c15[last]["c"]
    r = (entry - close) / dist if side == "SHORT" else (close - entry) / dist
    return last, r - fee_r


def walk_forward(coin, data, fn):
    c4, c1, c15 = data["4h"], data["1h"], data["15m"]
    close4 = [c["t"] + MS["4h"] for c in c4]
    close1 = [c["t"] + MS["1h"] for c in c1]
    trades, busy_until = [], -1
    for i in range(WARMUP, len(c15) - 1):
        if i <= busy_until:
            continue
        t_close = c15[i]["t"] + MS["15m"]
        n1, n4 = bisect_right(close1, t_close), bisect_right(close4, t_close)
        views = {"15m": c15[max(0, i - WARMUP + 1): i + 1],
                 "1h": c1[max(0, n1 - WARMUP): n1],
                 "4h": c4[max(0, n4 - WARMUP): n4]}
        try:
            setup = fn(coin, lambda tf, v=views: v[tf])
        except Exception:
            setup = None
        if not setup:
            continue
        j, r = simulate(c15, i, setup)
        trades.append({"coin": coin, "t": c15[i]["t"], "side": setup["side"], "r": r})
        busy_until = j
    return trades


def stats(trades):
    n = len(trades)
    if n == 0:
        return {"n": 0}
    trades = sorted(trades, key=lambda x: x["t"])
    rs = [t["r"] for t in trades]
    wins = [r for r in rs if r > 0]
    losses = [r for r in rs if r <= 0]
    eq = peak = dd = 0.0
    for r in rs:
        eq += r
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
    pf = (sum(wins) / abs(sum(losses))) if losses and sum(losses) != 0 else float("inf")
    return {"n": n, "win": len(wins) / n * 100, "avg": sum(rs) / n, "total": sum(rs), "pf": pf, "dd": dd,
            "long": sum(1 for t in trades if t["side"] == "LONG"),
            "short": sum(1 for t in trades if t["side"] == "SHORT")}


def summarize(results):
    lines = ["Backtest (Hyperliquid public candles, NOT Bybit; ~50 days of 15M; fee "
             f"{FEE_PCT}% round trip; stop-first; no slippage/funding)"]
    for name, trades in results.items():
        s = stats(trades)
        if s["n"] == 0:
            lines.append(f"- {name}: 0 trades")
            continue
        flag = " (sample too small)" if s["n"] < 30 else ""
        lines.append(f"- {name}: {s['n']} trades (L{s['long']}/S{s['short']}), win {s['win']:.0f}%, "
                     f"avg {s['avg']:+.2f}R, total {s['total']:+.1f}R, PF {s['pf']:.2f}, "
                     f"max DD {s['dd']:.1f}R{flag}")
    lines.append("Past results do not predict the future. Analysis only, not financial advice.")
    return "\n".join(lines)


# ---------------------------------------------------------------- data
def load(coin):
    out = {}
    for tf in ("15m", "1h", "4h"):
        for attempt in range(4):
            try:
                out[tf] = m.hl_fetch_candles(coin, tf, count=5000)
                break
            except Exception as exc:
                print(f"{coin} {tf}: retry {attempt + 1} ({exc})")
                time.sleep(20 * (attempt + 1))
        else:
            return None
        time.sleep(SLEEP)
    return out


def post_discord(text):
    url = os.getenv("DISCORD_WEBHOOK_URL", "")
    if not url:
        print("DISCORD_WEBHOOK_URL not set; summary not posted")
        return
    req = urllib.request.Request(url, data=json.dumps({"content": text[:1900]}).encode("utf-8"),
                                 method="POST", headers={"Content-Type": "application/json",
                                                         "User-Agent": "signal-backtest/1.0"})
    urllib.request.urlopen(req, timeout=20).read()


def main(post):
    results = {k: [] for k in STRATEGIES}
    used = 0
    for coin in COINS:
        data = load(coin)
        if not data or len(data["15m"]) < WARMUP + 50:
            print(f"{coin}: skipped (no data)")
            continue
        used += 1
        for name, fn in STRATEGIES.items():
            tr = walk_forward(coin, data, fn)
            results[name].extend(tr)
            print(f"{coin} {name}: {len(tr)} trades")
    if not used:
        raise RuntimeError("no data loaded")
    text = summarize(results)
    print("\n" + text)
    if post:
        post_discord(text)


# ---------------------------------------------------------------- self-test
def selftest():
    ok = True

    def mk(rows):
        return [{"t": i * 900_000, "o": o, "h": h, "l": l, "c": c, "v": 1.0}
                for i, (o, h, l, c) in enumerate(rows)]

    # SHORT hits target
    c = mk([(100, 100, 100, 100), (100, 101, 99, 100), (100, 100, 94, 95)])
    j, r = simulate(c, 0, {"side": "SHORT", "entry": 100, "stop": 105, "tp1": 95}, fee_pct=0)
    ok &= (j == 2 and abs(r - 1.0) < 1e-9)
    # SHORT stopped out
    c = mk([(100, 100, 100, 100), (100, 106, 99, 104)])
    j, r = simulate(c, 0, {"side": "SHORT", "entry": 100, "stop": 105, "tp1": 90}, fee_pct=0)
    ok &= (j == 1 and r == -1.0)
    # both inside one candle -> stop first (conservative)
    c = mk([(100, 100, 100, 100), (100, 106, 89, 100)])
    j, r = simulate(c, 0, {"side": "SHORT", "entry": 100, "stop": 105, "tp1": 90}, fee_pct=0)
    ok &= (r == -1.0)
    # LONG target and fee
    c = mk([(100, 100, 100, 100), (100, 111, 99, 110)])
    j, r = simulate(c, 0, {"side": "LONG", "entry": 100, "stop": 95, "tp1": 110}, fee_pct=0.1)
    ok &= abs(r - (2.0 - 0.1 / 100 * 100 / 5)) < 1e-9
    # time-out exit
    c = mk([(100, 100, 100, 100)] + [(100, 101, 99, 101)] * 5)
    j, r = simulate(c, 0, {"side": "LONG", "entry": 100, "stop": 95, "tp1": 120}, fee_pct=0, max_bars=3)
    ok &= (j == 3 and abs(r - 0.2) < 1e-9)
    print("selftest simulate:", ok)

    # no look-ahead: every candle visible to a strategy must be closed by the decision time
    rows15 = [{"t": i * 900_000, "o": 100.0, "h": 101.0, "l": 99.0, "c": 100.0, "v": 1.0} for i in range(600)]
    rows1 = [{"t": i * 3_600_000, "o": 100.0, "h": 101.0, "l": 99.0, "c": 100.0, "v": 1.0} for i in range(400)]
    rows4 = [{"t": i * 14_400_000, "o": 100.0, "h": 101.0, "l": 99.0, "c": 100.0, "v": 1.0} for i in range(200)]
    seen = {"bad": 0, "calls": 0}

    def probe(coin, get):
        seen["calls"] += 1
        c15 = get("15m")
        t_close = c15[-1]["t"] + MS["15m"]
        for tf in ("15m", "1h", "4h"):
            if get(tf) and get(tf)[-1]["t"] + MS[tf] > t_close:
                seen["bad"] += 1
        return None
    walk_forward("T", {"15m": rows15, "1h": rows1, "4h": rows4}, probe)
    look_ok = seen["calls"] > 100 and seen["bad"] == 0
    print("selftest no-lookahead:", look_ok, f"({seen['calls']} calls)")
    ok &= look_ok

    # stats arithmetic
    s = stats([{"t": 1, "r": 2.0, "side": "LONG"}, {"t": 2, "r": -1.0, "side": "SHORT"},
               {"t": 3, "r": -1.0, "side": "SHORT"}, {"t": 4, "r": 2.0, "side": "LONG"}])
    st_ok = (s["n"] == 4 and abs(s["avg"] - 0.5) < 1e-9 and abs(s["pf"] - 2.0) < 1e-9 and s["dd"] == 2.0)
    print("selftest stats:", st_ok)
    return bool(ok and st_ok)


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(0 if selftest() else 1)
    try:
        main("--post" in sys.argv)
    except Exception as exc:
        print(f"backtest failed: {exc}")
        sys.exit(1)
