#!/usr/bin/env python3
"""Crypto opportunity monitor -- ANALYSIS ONLY.

Reads PUBLIC Crypto.com Exchange market data (no API keys, no account, no orders),
looks for LONG and SHORT setups on 4H / 1H / 15M, and posts only real opportunities
to a Discord webhook. Data is Crypto.com data, NOT Bybit data.

Usage:
  python monitor.py --selftest   # offline logic test with synthetic candles
  python monitor.py --dry-run    # live scan, prints results, posts nothing
  python monitor.py              # live scan, posts opportunities to Discord
"""
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

BASE = "https://api.crypto.com/exchange/v1/public"
COINS = [c.strip().upper() for c in os.getenv(
    "COINS", "BTC,ETH,SOL,XRP,DOGE,ADA,SUI,LINK,DOT,AVAX,LTC,NEAR").split(",") if c.strip()]
MIN_RR = float(os.getenv("MIN_RR", "1.5"))                  # reject below this
MIN_OI_USD = float(os.getenv("MIN_OI_USD", "1000000"))      # liquidity gate
MAX_SPREAD_PCT = float(os.getenv("MAX_SPREAD_PCT", "0.15"))
STOP_MIN, STOP_MAX = 0.02, 0.10                              # stop distance 2%..10%
COOLDOWN_H = float(os.getenv("COOLDOWN_HOURS", "6"))
STATE_FILE = os.getenv("STATE_FILE", "state.json")
WEBHOOK = os.getenv("DISCORD_WEBHOOK_URL", "")
MAX_ALERTS = 5
SOURCES = [x.strip().lower() for x in os.getenv("SOURCES", "cryptocom,hyperliquid").split(",") if x.strip()]
HL_URL = "https://api.hyperliquid.xyz/info"
HL_TOP = int(os.getenv("HL_TOP", "12"))                          # extra coins taken from Hyperliquid
HL_MIN_OI_USD = float(os.getenv("HL_MIN_OI_USD", "20000000"))    # Hyperliquid liquidity gate
HL_MS = {"15m": 900_000, "1h": 3_600_000, "4h": 14_400_000}


# ---------------------------------------------------------------- data access
def api_get(path, params=None):
    url = f"{BASE}/{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    last_err = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "signal-monitor/1.0"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            if body.get("code", 0) != 0:
                raise RuntimeError(f"API code {body.get('code')}: {body.get('message')}")
            return body["result"]
        except (urllib.error.URLError, RuntimeError, ValueError, KeyError) as exc:
            last_err = exc
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"request failed: {url} ({last_err})")


def _num(d, *keys):
    for k in keys:
        if k in d and d[k] not in (None, ""):
            return float(d[k])
    raise KeyError(keys)


def _opt(d, *keys):
    try:
        return _num(d, *keys)
    except (KeyError, ValueError):
        return 0.0


def fetch_candles(instrument, timeframe, count=120):
    """Closed candles only, oldest -> newest (the still-forming last candle is dropped)."""
    res = api_get("get-candlestick", {"instrument_name": instrument,
                                      "timeframe": timeframe, "count": count})
    rows = []
    for d in res.get("data", []):
        rows.append({"t": _num(d, "t", "timestamp"), "o": _num(d, "o", "open"),
                     "h": _num(d, "h", "high"), "l": _num(d, "l", "low"),
                     "c": _num(d, "c", "close"), "v": _opt(d, "v", "volume")})
    rows.sort(key=lambda r: r["t"])
    return rows[:-1]


def fetch_tickers():
    res = api_get("get-tickers")
    out = {}
    for d in res.get("data", []):
        name = d.get("i") or d.get("instrument_name")
        if not name:
            continue
        try:
            last = _num(d, "a", "last")
            oi = _num(d, "oi", "open_interest")
            bid = _num(d, "b", "best_bid")
            ask = _num(d, "k", "best_ask")
        except (KeyError, ValueError):
            continue
        out[name] = {"oi_usd": oi * last,
                     "spread_pct": (ask / bid - 1) * 100 if bid > 0 and ask > 0 else 99.0}
    return out


# ---------------------------------------------------------------- Hyperliquid (public, no keys)
def hl_post(body):
    data = json.dumps(body).encode("utf-8")
    last_err = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(HL_URL, data=data, method="POST",
                                         headers={"Content-Type": "application/json",
                                                  "User-Agent": "signal-monitor/1.0"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                out = json.loads(resp.read().decode("utf-8"))
            time.sleep(0.15)  # stay well inside the public rate limit
            return out
        except (urllib.error.URLError, ValueError) as exc:
            last_err = exc
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"Hyperliquid request failed ({last_err})")


def hl_fetch_candles(coin, timeframe, count=120):
    """Closed candles only, oldest -> newest."""
    end = int(time.time() * 1000)
    start = end - HL_MS[timeframe] * count
    data = hl_post({"type": "candleSnapshot",
                    "req": {"coin": coin, "interval": timeframe,
                            "startTime": start, "endTime": end}})
    rows = [{"t": float(d["t"]), "o": float(d["o"]), "h": float(d["h"]),
             "l": float(d["l"]), "c": float(d["c"]), "v": float(d.get("v") or 0)}
            for d in data]
    rows.sort(key=lambda r: r["t"])
    return rows[:-1]


def hl_tickers():
    meta, ctxs = hl_post({"type": "metaAndAssetCtxs"})
    out = {}
    for asset, ctx in zip(meta["universe"], ctxs):
        name = asset.get("name", "")
        if not name or asset.get("isDelisted") or ":" in name:
            continue
        try:
            mark = float(ctx["markPx"])
            out[name] = {"oi_usd": float(ctx["openInterest"]) * mark,
                         "spread_pct": 0.0,
                         "vol_usd": float(ctx.get("dayNtlVlm") or 0)}
        except (KeyError, ValueError, TypeError):
            continue
    return out


def hl_coins(tickers, scanned):
    ranked = sorted(((n, t) for n, t in tickers.items()
                     if t["oi_usd"] >= HL_MIN_OI_USD and n.upper() not in scanned),
                    key=lambda x: -x[1]["vol_usd"])
    return [n for n, _ in ranked[:HL_TOP]]


def make_sources():
    out = []
    for name in SOURCES:
        if name == "cryptocom":
            out.append({"name": name, "label": "Crypto.com Exchange public data (NOT Bybit)",
                        "tickers": fetch_tickers, "coins": lambda tk, sc: COINS,
                        "inst": lambda b: f"{b}USD-PERP", "fetch": fetch_candles,
                        "min_oi": MIN_OI_USD, "max_spread": MAX_SPREAD_PCT})
        elif name == "hyperliquid":
            out.append({"name": name,
                        "label": "Hyperliquid public data (NOT Bybit; Bybit listing unverified)",
                        "tickers": hl_tickers, "coins": hl_coins,
                        "inst": lambda b: b, "fetch": hl_fetch_candles,
                        "min_oi": HL_MIN_OI_USD, "max_spread": 999.0})
        else:
            print(f"unknown source ignored: {name}")
    return out


# ---------------------------------------------------------------- indicators
def ema(values, n):
    k = 2 / (n + 1)
    e = values[0]
    for v in values[1:]:
        e = v * k + e * (1 - k)
    return e


def atr(rows, n=14):
    trs = []
    for i in range(1, len(rows)):
        h, l, pc = rows[i]["h"], rows[i]["l"], rows[i - 1]["c"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    return sum(trs[-n:]) / min(n, len(trs))


SHORT_GROUP = (3, 5, 8, 10, 12, 15)      # fast ribbon (like the ribbon on the BTC chart)
LONG_GROUP = (30, 35, 40, 45, 50, 60)    # slow ribbon


def ribbon(closes):
    f = sum(ema(closes, n) for n in SHORT_GROUP) / len(SHORT_GROUP)
    sl = sum(ema(closes, n) for n in LONG_GROUP) / len(LONG_GROUP)
    return f, sl


def ribbon_side(closes):
    f, sl = ribbon(closes)
    if f < sl and closes[-1] < sl:
        return "SHORT"
    if f > sl and closes[-1] > sl:
        return "LONG"
    return None


def bollinger(closes, n=20, k=2.0):
    w = closes[-n:]
    mid = sum(w) / len(w)
    sd = (sum((x - mid) ** 2 for x in w) / len(w)) ** 0.5
    return mid - k * sd, mid, mid + k * sd


def volume_profile(rows, bins=40):
    """Approximate volume profile: (POC, value-area low, value-area high)."""
    lo, hi = min(r["l"] for r in rows), max(r["h"] for r in rows)
    if hi <= lo:
        return None
    step = (hi - lo) / bins
    vol = [0.0] * bins
    for r in rows:
        a = min(int((r["l"] - lo) / step), bins - 1)
        b = min(int((r["h"] - lo) / step), bins - 1)
        v = (r.get("v") or 1.0) / (b - a + 1)
        for i in range(a, b + 1):
            vol[i] += v
    poc = max(range(bins), key=lambda i: vol[i])
    total, got, i0, i1 = sum(vol), vol[poc], poc, poc
    while got < 0.7 * total and (i0 > 0 or i1 < bins - 1):
        up = vol[i1 + 1] if i1 < bins - 1 else -1
        dn = vol[i0 - 1] if i0 > 0 else -1
        if up >= dn:
            i1 += 1
            got += vol[i1]
        else:
            i0 -= 1
            got += vol[i0]
    return lo + (poc + 0.5) * step, lo + i0 * step, lo + (i1 + 1) * step


def fmt(x):
    return f"{x:.6g}"


# ---------------------------------------------------------------- strategy
def analyse(base, get):
    """Return (setup dict, None) or (None, reject reason). get(tf) loads candles lazily."""
    c4 = get("4h")
    if len(c4) < 70:
        return None, "not enough candle data"

    # 1) 4H trend: EMA ribbon (fast group vs slow group) must agree with EMA20/50
    cl4 = [c["c"] for c in c4]
    side = ribbon_side(cl4)
    e20, e50 = ema(cl4, 20), ema(cl4, 50)
    if side is None:
        return None, "4H ribbon shows no clear trend (range)"
    if (side == "SHORT") != (e20 < e50):
        return None, "4H ribbon and EMA20/50 disagree"

    # 2) 1H confirmation
    c1 = get("1h")
    if len(c1) < 70:
        return None, "not enough candle data"
    cl1 = [c["c"] for c in c1]
    e9_1, e21_1 = ema(cl1, 9), ema(cl1, 21)
    if side == "SHORT" and not (e9_1 < e21_1 and cl1[-1] < e21_1):
        return None, "1H does not confirm SHORT"
    if side == "LONG" and not (e9_1 > e21_1 and cl1[-1] > e21_1):
        return None, "1H does not confirm LONG"

    # 3) 15M entry: ribbon aligned + retest of EMA21 + candle close, no chasing outside Bollinger
    c15 = get("15m")
    if len(c15) < 70:
        return None, "not enough candle data"
    cl15 = [c["c"] for c in c15]
    f15, s15 = ribbon(cl15)
    if (side == "SHORT" and f15 >= s15) or (side == "LONG" and f15 <= s15):
        return None, "15M ribbon not aligned"
    e21_15 = ema(cl15, 21)
    a15 = atr(c15)
    last = c15[-1]
    recent = c15[-9:-1]
    bb_lo, _, bb_hi = bollinger(cl15)
    if side == "SHORT":
        if last["c"] < bb_lo:
            return None, "price extended below 15M Bollinger band (avoid chasing)"
        retest = max(c["h"] for c in recent) >= e21_15 - 0.15 * a15
        trigger = last["c"] < e21_15 and last["c"] < last["o"] and retest
    else:
        if last["c"] > bb_hi:
            return None, "price extended above 15M Bollinger band (avoid chasing)"
        retest = min(c["l"] for c in recent) <= e21_15 + 0.15 * a15
        trigger = last["c"] > e21_15 and last["c"] > last["o"] and retest
    if not trigger:
        return None, "15M entry trigger not met"

    # 4) stop: beyond recent 1H swing / ATR, clamped to 2%..10%
    entry = last["c"]
    a1 = atr(c1)
    if side == "SHORT":
        dist = max(max(c["h"] for c in c1[-12:]) - entry, 1.0 * a1) + 0.1 * a1
    else:
        dist = max(entry - min(c["l"] for c in c1[-12:]), 1.0 * a1) + 0.1 * a1
    dist = min(max(dist, entry * STOP_MIN), entry * STOP_MAX)
    stop = entry + dist if side == "SHORT" else entry - dist

    # 5) targets from volume-profile levels and recent extremes
    prof = volume_profile(c1[-96:])
    if not prof:
        return None, "no volume profile"
    poc, val, vah = prof
    if side == "SHORT":
        levels = [poc, val, vah, min(c["l"] for c in c1[-48:]), min(c["l"] for c in c4[-60:])]
        cands = sorted({round(x, 10) for x in levels if x < entry}, reverse=True)
        ok = [x for x in cands if (entry - x) >= MIN_RR * dist]
    else:
        levels = [poc, vah, val, max(c["h"] for c in c1[-48:]), max(c["h"] for c in c4[-60:])]
        cands = sorted({round(x, 10) for x in levels if x > entry})
        ok = [x for x in cands if (x - entry) >= MIN_RR * dist]
    if not ok:
        return None, f"no target gives R/R >= {MIN_RR}"
    tp1 = ok[0]
    further = [x for x in ok[1:] if abs(x - tp1) / tp1 > 0.01]
    tp2 = further[0] if further else None
    rr = abs(entry - tp1) / dist

    _, mid1, _ = bollinger(cl1)
    lo1, _, hi1 = bollinger(cl1)
    width1 = (hi1 - lo1) / mid1 * 100
    word = "below" if side == "SHORT" else "above"
    reasons = [
        f"4H: EMA ribbon + EMA20/50 trend {side} (price {word} slow ribbon)",
        f"1H: EMA9 {word} EMA21 (confirmation); Bollinger width {width1:.1f}%",
        f"15M: ribbon aligned, retest of EMA21 then {'bearish' if side == 'SHORT' else 'bullish'} close",
        f"Volume profile (1H, ~4 days): POC {fmt(poc)}, value area {fmt(val)}-{fmt(vah)}; "
        f"price {'below' if entry < poc else 'above'} POC",
        f"Stop {dist / entry * 100:.1f}% from entry, beyond recent 1H swing / ATR",
    ]
    return {"base": base, "side": side, "entry": entry, "stop": stop, "tp1": tp1,
            "tp2": tp2, "rr": rr, "reasons": reasons}, None


# ---------------------------------------------------------------- output
def message(s, oi_usd):
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    targets = fmt(s["tp1"]) + (f" / {fmt(s['tp2'])}" if s["tp2"] else "")
    lines = [
        f"**{s['side']} {s['base']}** - potential setup (analysis only)",
        f"Reference entry: {fmt(s['entry'])}",
        f"Stop: {fmt(s['stop'])}",
        f"Targets: {targets}",
        f"R/R (to first target): {s['rr']:.2f}",
        "Reasons:",
    ] + [f"- {r}" for r in s["reasons"]] + [
        f"Liquidity: open interest ~ ${oi_usd:,.0f}",
        f"Source: {s.get('source_label', 'public market data (NOT Bybit)')} | {now}",
        "Not financial advice. No orders are placed by this tool.",
    ]
    return "\n".join(lines)


def post_discord(text):
    data = json.dumps({"content": text[:1900]}).encode("utf-8")
    req = urllib.request.Request(WEBHOOK, data=data, method="POST",
                                 headers={"Content-Type": "application/json",
                                          "User-Agent": "signal-monitor/1.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.status


def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f)


# ---------------------------------------------------------------- main
def scan(dry_run, sources=None):
    sources = sources if sources is not None else make_sources()
    state, now, found, scanned = load_state(), time.time(), [], set()
    failed = 0
    for src in sources:
        try:
            tickers = src["tickers"]()
        except Exception as exc:
            print(f"[{src['name']}] tickers failed: {exc}")
            failed += 1
            continue
        for base in src["coins"](tickers, scanned):
            tk = tickers.get(src["inst"](base))
            if not tk:
                print(f"[{src['name']}] {base}: not listed, skipped")
                continue
            if tk["oi_usd"] < src["min_oi"] or tk["spread_pct"] > src["max_spread"]:
                print(f"[{src['name']}] {base}: skipped (liquidity: OI ${tk['oi_usd']:,.0f}, "
                      f"spread {tk['spread_pct']:.3f}%)")
                continue
            scanned.add(base.upper())
            cache = {}

            def get(tf, _i=src["inst"](base), _f=src["fetch"], _c=cache):
                if tf not in _c:
                    _c[tf] = _f(_i, tf)
                return _c[tf]
            try:
                setup, why = analyse(base, get)
            except Exception as exc:  # keep scanning other coins
                print(f"[{src['name']}] {base}: error {exc}")
                continue
            if not setup:
                print(f"[{src['name']}] {base}: no setup ({why})")
                continue
            setup["source_label"] = src["label"]
            key = f"{src['name']}:{base}:{setup['side']}"
            if now - state.get(key, 0) < COOLDOWN_H * 3600:
                print(f"[{src['name']}] {base}: {setup['side']} setup already alerted recently")
                continue
            found.append((setup, tk["oi_usd"], key))

    if sources and failed == len(sources):
        raise RuntimeError("all data sources failed - check the log above")
    found.sort(key=lambda x: x[0]["rr"], reverse=True)
    if not found:
        print("NO OPPORTUNITY")
        return 0
    for setup, oi, key in found[:MAX_ALERTS]:
        text = message(setup, oi)
        print(text, "\n")
        if not dry_run:
            if not WEBHOOK:
                print("DISCORD_WEBHOOK_URL is not set; nothing posted")
                continue
            post_discord(text)
            state[key] = now
    if not dry_run:
        save_state(state)
    return len(found)


# ---------------------------------------------------------------- self-test
def _mk(closes, t0, step, wiggle=0.001):
    rows, prev = [], closes[0]
    for i, c in enumerate(closes):
        o = prev
        rows.append({"t": t0 + i * step, "o": o, "c": c, "v": 100.0 + (i % 7) * 10,
                     "h": max(o, c) * (1 + wiggle), "l": min(o, c) * (1 - wiggle)})
        prev = c
    return rows


def selftest():
    # SHORT: 4H downtrend; 1H crash then partial bounce then roll-over; 15M retest + bearish close
    c4 = _mk([2000 - 5 * i for i in range(100)], 0, 14400)
    seg = [1800 - 10 * i for i in range(40)]                 # decline to ~1410
    seg += [1410 + 5.7 * i for i in range(30)]               # bounce to ~1575
    seg += [1575 - 1.9 * i for i in range(30)]               # roll-over to ~1520
    c1 = _mk(seg, 0, 3600)
    f15 = [1530 - 0.1 * i + ((-1) ** i) * 3.0 for i in range(90)] + \
          [1521, 1525, 1523, 1527, 1522, 1526, 1524, 1527, 1523, 1519]
    c15 = _mk(f15, 0, 900)

    def src_for(c4_, c1_, c15_, coins=("TEST",)):
        data = {"4h": c4_, "1h": c1_, "15m": c15_}
        return [{"name": "test", "label": "Synthetic test data", "coins": lambda tk, sc: list(coins),
                 "tickers": lambda: {"TESTUSD-PERP": {"oi_usd": 5e7, "spread_pct": 0.01}},
                 "inst": lambda b: f"{b}USD-PERP", "fetch": lambda i, tf: data[tf],
                 "min_oi": 1e6, "max_spread": 0.15}]
    global STATE_FILE
    STATE_FILE = "/tmp/selftest_state.json"

    def fresh():
        if os.path.exists(STATE_FILE):
            os.remove(STATE_FILE)
    fresh()
    n = scan(True, sources=src_for(c4, c1, c15))
    print("selftest SHORT found:", n)

    K = 1520.0 ** 2

    def mirror(rows):  # price inversion keeps percentage moves symmetric
        return [{"t": r["t"], "o": K / r["o"], "c": K / r["c"], "v": r["v"],
                 "h": K / r["l"], "l": K / r["h"]} for r in rows]
    fresh()
    n_long = scan(True, sources=src_for(mirror(c4), mirror(c1), mirror(c15)))
    print("selftest LONG found:", n_long)

    flat = _mk([1500.0] * 100, 0, 3600)
    fresh()
    n2 = scan(True, sources=src_for(flat, flat, flat))
    print("selftest FLAT found:", n2)

    # Hyperliquid parsing with sample payloads (shape taken from the public docs)
    global hl_post
    real_post = hl_post
    now_ms = int(time.time() * 1000)

    def fake_post(body):
        if body["type"] == "metaAndAssetCtxs":
            return [{"universe": [{"name": "BTC"}, {"name": "kPEPE"}, {"name": "OLD", "isDelisted": True}]},
                    [{"markPx": "50000", "openInterest": "1000", "dayNtlVlm": "9e8"},
                     {"markPx": "0.004", "openInterest": "9e9", "dayNtlVlm": "3e7"},
                     {"markPx": "1", "openInterest": "1", "dayNtlVlm": "1"}]]
        return [{"t": now_ms - 3600000 * (3 - i), "T": 0, "s": "BTC", "i": "1h",
                 "o": "100", "c": "101", "h": "102", "l": "99", "v": "5", "n": 1} for i in range(3)]
    hl_post = fake_post
    try:
        tk = hl_tickers()
        ok_tk = set(tk) == {"BTC", "kPEPE"} and abs(tk["BTC"]["oi_usd"] - 5e7) < 1
        ok_coins = hl_coins(tk, {"BTC"}) == ["kPEPE"]
        rows = hl_fetch_candles("BTC", "1h", 3)
        ok_rows = len(rows) == 2 and rows[0]["c"] == 101.0 and rows[0]["v"] == 5.0
    finally:
        hl_post = real_post
    print("selftest HYPERLIQUID parsing:", ok_tk and ok_coins and ok_rows)
    return n == 1 and n_long == 1 and n2 == 0 and ok_tk and ok_coins and ok_rows


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(0 if selftest() else 1)
    try:
        scan(dry_run="--dry-run" in sys.argv)
    except Exception as exc:
        print(f"scan failed: {exc}")
        sys.exit(1)
