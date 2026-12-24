import os
import json
import time
import asyncio
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

import requests
import websockets

# ============================================================
# JOEY AI - 5-MODEL ICT ENGINE (Python port of the Pine script)
# ============================================================

DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL")
PUBLIC_URI = "wss://api.derivws.com/trading/v1/options/ws/public"

# name, enabled models, SMT partner
MARKETS = {
    "frxXAUUSD": {"name": "GOLD", "models": {1, 2, 3, 4, 5}, "smt": "frxXAGUSD"},
    "R_25": {"name": "Volatility 25", "models": {1, 2, 5}, "smt": None},
    "R_100": {"name": "Volatility 100", "models": {1, 2, 5}, "smt": None},
}

TF = 60              # 1 minute
HTF = 900            # 15 minute bias ("Auto" on 1m)
HISTORY = 5000       # candles used for signals and win rate

# ---- Script settings (Standard mode) ----
DISP_ATR = 0.5
BODY_PCT = 0.5
MIN_DEPTH = 0.0
MAX_SHIFT = 30
GAP_ATR = 0.0
PIV = 3
SL_BUF = 0.15
RETEST_BARS = 20


# ============================================================
# INDICATORS
# ============================================================

def atr14(h, l, c):
    out, tr_sum, prev = [], 0.0, None
    for i in range(len(c)):
        tr = h[i] - l[i]
        if i:
            tr = max(tr, abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1]))
        if i < 14:
            tr_sum += tr
            prev = tr_sum / 14 if i == 13 else None
        else:
            prev = (prev * 13 + tr) / 14
        out.append(prev)
    return out


def htf_bias(bars):
    """Previous closed 15m close and EMA50 for every 1m bar."""
    buckets = []
    for b in bars:
        key = b["epoch"] // HTF
        if buckets and buckets[-1][0] == key:
            buckets[-1][1] = b["close"]
        else:
            buckets.append([key, b["close"]])

    closes = [x[1] for x in buckets]
    ema = [None] * len(closes)
    if len(closes) >= 50:
        ema[49] = sum(closes[:50]) / 50
        for i in range(50, len(closes)):
            ema[i] = ema[i - 1] + (2 / 51) * (closes[i] - ema[i - 1])

    prev = {buckets[i][0]: (closes[i - 1], ema[i - 1]) for i in range(1, len(buckets))}
    return [prev.get(b["epoch"] // HTF, (None, None)) for b in bars]


# ============================================================
# ENGINE (shorts are mirrored longs: d = -1)
# ============================================================

class Engine:
    def __init__(self, d, models, o, h, l, c, si, atr, bias):
        self.d = d
        self.models = models
        self.o = [d * x for x in o]
        self.c = [d * x for x in c]
        self.h = h if d == 1 else [-x for x in l]
        self.l = l if d == 1 else [-x for x in h]
        self.si = si
        self.atr = atr
        self.bias = bias
        self.liq = self.liq_smt = self.swing_hi = self.swing_hi_bar = None
        self.sw = self.ext = self.mss_lvl = self.piv_bar = None
        self.mss_bar = self.arm_bar = None
        self.smt = False
        self.zones = [None] * 5

    def body_ok(self, i):
        return self.c[i] - self.o[i] >= BODY_PCT * (self.h[i] - self.l[i])

    def step(self, i):
        o, h, l, c = self.o, self.h, self.l, self.c
        atr = self.atr[i]
        if atr is None:
            return 0, None

        # Pivots (swing points confirmed PIV bars later)
        m = i - PIV
        if m - PIV >= 0:
            if (all(l[m] <= l[k] for k in range(m - PIV, m))
                    and all(l[m] < l[k] for k in range(m + 1, i + 1))):
                self.liq = l[m]
                self.liq_smt = self.si[m] if self.si else None
            if (all(h[m] >= h[k] for k in range(m - PIV, m))
                    and all(h[m] > h[k] for k in range(m + 1, i + 1))):
                self.swing_hi = h[m]
                self.swing_hi_bar = m

        # 1) Real sweep
        if self.liq is not None and l[i] < self.liq:
            deep = self.liq - l[i] >= MIN_DEPTH * atr
            if (c[i] > self.liq and deep and self.swing_hi is not None
                    and self.swing_hi > c[i]):
                self.sw = i
                self.ext = l[i]
                self.mss_lvl = self.swing_hi
                self.piv_bar = self.swing_hi_bar
                self.smt = False
                if self.si and self.liq_smt is not None and i >= 2:
                    self.smt = min(self.si[i - 2:i + 1]) > self.liq_smt
                self.mss_bar = self.arm_bar = None
                self.zones = [None] * 5
            self.liq = None

        # Invalidation
        if self.sw is not None and i > self.sw:
            too_slow = self.mss_bar is None and i - self.sw > MAX_SHIFT
            stale = self.arm_bar is not None and i - self.arm_bar > RETEST_BARS
            if l[i] < self.ext or too_slow or stale:
                self.sw = None

        # 2) Real MSS with displacement
        if (self.sw is not None and self.mss_bar is None and i > self.sw
                and c[i] > self.mss_lvl):
            disp = any(
                i - k > self.sw
                and c[i - k] - o[i - k] >= DISP_ATR * atr
                and self.body_ok(i - k)
                for k in range(3)
            )
            if disp:
                self.mss_bar = i
            else:
                self.sw = None

        # 3) Build zones
        new_arm = False
        ready = self.mss_bar is not None and i == self.mss_bar + 1
        if self.sw is not None and i > self.sw and (self.arm_bar is None or ready):
            new_arm = self.build_zones(i, atr, ready)

        # 4) Entry
        mask, stop = 0, None
        if self.sw is not None and self.arm_bar is not None:
            hc, he = self.bias[i]
            bias_ok = hc is not None and he is not None and self.d * hc > self.d * he
            for z, zone in enumerate(self.zones):
                if zone is None:
                    continue
                bot, top = zone
                touch = i > self.arm_bar and l[i] <= top and c[i] >= bot
                if touch and bias_ok and c[i] > self.ext:
                    mask |= 1 << z
                if i > self.arm_bar and c[i] < bot:
                    self.zones[z] = None
            if mask:
                stop = self.d * (self.ext - SL_BUF * atr)
                self.sw = None
        return mask, stop

    def build_zones(self, i, atr, ready):
        o, h, l, c = self.o, self.h, self.l, self.c
        age = i - self.sw
        fvg = bear = None

        # Bullish FVG in the up leg
        for k in range(age):
            if i - k - 2 < 0:
                break
            if l[i - k] - h[i - k - 2] > GAP_ATR * atr and self.body_ok(i - k - 1):
                fvg = (h[i - k - 2], l[i - k])

        # Bearish FVG in the down leg
        for k in range(age, age + 16):
            if i - k - 2 < 0:
                break
            if l[i - k - 2] - h[i - k] > GAP_ATR * atr:
                bear = (h[i - k], l[i - k - 2])
                break

        def overlap(a, b):
            if not a or not b:
                return None
            bot, top = max(a[0], b[0]), min(a[1], b[1])
            return (bot, top) if top > bot else None

        bpr = overlap(fvg, bear)
        if 2 in self.models and bpr:
            if ready or self.mss_bar is None:
                self.zones[1] = bpr

        if ready:
            breaker = None
            start = i - self.piv_bar
            for j in range(start, start + 6):
                if i - j < 0:
                    break
                if c[i - j] > o[i - j]:
                    breaker = (l[i - j], h[i - j])
                    break
            if 1 in self.models and fvg:
                self.zones[0] = fvg
            if 3 in self.models and self.smt and bear and c[i] > bear[1]:
                self.zones[2] = bear
            if 4 in self.models and self.smt and breaker:
                self.zones[3] = breaker
            if 5 in self.models and overlap(fvg, breaker):
                self.zones[4] = overlap(fvg, breaker)

        # 50% discount filter
        top_price = max(h[i - age:i + 1])
        eq = top_price - 0.5 * (top_price - self.ext)
        new_arm = False
        for z, zone in enumerate(self.zones):
            if zone is None:
                continue
            if (zone[0] + zone[1]) / 2 <= eq:
                new_arm = True
            else:
                self.zones[z] = None
        if new_arm:
            self.arm_bar = i
        return new_arm


# ============================================================
# REPLAY: signals + one-trade-at-a-time win rate
# ============================================================

def replay(bars, models, partner=None):
    o = [b["open"] for b in bars]
    h = [b["high"] for b in bars]
    l = [b["low"] for b in bars]
    c = [b["close"] for b in bars]
    atr = atr14(h, l, c)
    bias = htf_bias(bars)

    si_long = si_short = None
    if partner:
        by_epoch = {b["epoch"]: b for b in partner}
        last = partner[0]
        si_long, si_short = [], []
        for b in bars:
            last = by_epoch.get(b["epoch"], last)
            si_long.append(last["low"])
            si_short.append(-last["high"])

    longs = Engine(1, models, o, h, l, c, si_long, atr, bias)
    shorts = Engine(-1, models, o, h, l, c, si_short, atr, bias)

    stats = {k: [0, 0] for k in ("1:1", "1:2")}   # [wins, resolved]
    trade = None
    signal = None

    def score(key, won):
        stats[key][1] += 1
        stats[key][0] += int(won)

    for i in range(len(bars)):
        long_mask, long_stop = longs.step(i)
        short_mask, short_stop = shorts.step(i)
        signal = None

        if trade:
            buy = trade["side"] == "BUY"
            sl_hit = l[i] <= trade["sl"] if buy else h[i] >= trade["sl"]
            hit1 = h[i] >= trade["tp1"] if buy else l[i] <= trade["tp1"]
            hit2 = h[i] >= trade["tp2"] if buy else l[i] <= trade["tp2"]
            if sl_hit:
                if not trade["got1"]:
                    score("1:1", False)
                score("1:2", False)
                trade = None
            else:
                if hit1 and not trade["got1"]:
                    trade["got1"] = True
                    score("1:1", True)
                if hit2:
                    score("1:2", True)
                    trade = None

        if trade is None:
            if long_mask and c[i] > long_stop:
                side, mask, sl, d = "BUY", long_mask, long_stop, 1
            elif short_mask and c[i] < short_stop:
                side, mask, sl, d = "SELL", short_mask, short_stop, -1
            else:
                continue
            risk = abs(c[i] - sl)
            trade = {
                "side": side,
                "entry": c[i],
                "sl": sl,
                "tp1": c[i] + d * risk,
                "tp2": c[i] + d * 2 * risk,
                "got1": False,
                "epoch": bars[i]["epoch"],
                "models": [z + 1 for z in range(5) if mask & (1 << z)],
            }
            signal = dict(trade)

    return signal, stats


# ============================================================
# DISCORD
# ============================================================

def post_discord(message):
    print("\n" + message + "\n", flush=True)
    if not DISCORD_WEBHOOK_URL:
        return
    try:
        requests.post(
            DISCORD_WEBHOOK_URL, json={"content": message}, timeout=10
        ).raise_for_status()
    except Exception as exc:
        print(f"Discord warning: {exc}", flush=True)


def format_signal(name, s, stats):
    def wr(key):
        wins, total = stats[key]
        return f"{wins / total * 100:.0f}% ({wins}/{total})" if total else "no trades yet"

    marker = "🟢" if s["side"] == "BUY" else "🔴"
    when = datetime.fromtimestamp(s["epoch"] + TF, timezone.utc).strftime("%H:%M UTC")
    models = ", ".join(f"M{m}" for m in s["models"])
    return (
        f"{marker} **{s['side']} | {name} | 1m**\n"
        f"Models: {models}\n"
        f"Entry: `{s['entry']:.3f}`\n"
        f"Stop Loss: `{s['sl']:.3f}`\n"
        f"TP 1:1: `{s['tp1']:.3f}`\n"
        f"TP 1:2: `{s['tp2']:.3f}`\n"
        f"Win rate 1:1: {wr('1:1')}\n"
        f"Win rate 1:2: {wr('1:2')}\n"
        f"Time: {when} | signal only, no order placed"
    )


# ============================================================
# DERIV DATA
# ============================================================

cache = {}
last_done = {}


async def fetch(ws, symbol, count):
    await ws.send(json.dumps({
        "ticks_history": symbol,
        "adjust_start_time": 1,
        "count": count,
        "end": "latest",
        "style": "candles",
        "granularity": TF,
    }))
    data = json.loads(await asyncio.wait_for(ws.recv(), timeout=25))
    if "error" in data:
        raise RuntimeError(f"{symbol}: {data['error']}")
    return [
        {k: (int(x[k]) if k == "epoch" else float(x[k]))
         for k in ("epoch", "open", "high", "low", "close")}
        for x in data.get("candles", [])
    ]


async def get_candles(ws, symbol):
    """Full history once, then only the newest candles."""
    old = cache.get(symbol)
    new = await fetch(ws, symbol, 20 if old else HISTORY)
    if old and new and new[0]["epoch"] > old[-1]["epoch"]:
        old = None                      # gap: reload everything
        new = await fetch(ws, symbol, HISTORY)
    merged = {b["epoch"]: b for b in (old or []) + new}
    cache[symbol] = [merged[e] for e in sorted(merged)][-HISTORY:]
    now = time.time()
    return [b for b in cache[symbol] if b["epoch"] + TF <= now]   # closed only


async def scan(ws):
    for symbol, cfg in MARKETS.items():
        try:
            bars = await get_candles(ws, symbol)
            if len(bars) < 800:
                print(f"{symbol}: only {len(bars)} candles, waiting.", flush=True)
                continue
            newest = bars[-1]["epoch"]
            if newest == last_done.get(symbol):
                continue
            partner = await get_candles(ws, cfg["smt"]) if cfg["smt"] else None
            signal, stats = replay(bars, cfg["models"], partner)
            last_done[symbol] = newest
            fresh = time.time() - (newest + TF) < 120     # skip closed market
            print(f"{cfg['name']}: checked candle {newest}", flush=True)
            if signal and fresh:
                post_discord(format_signal(cfg["name"], signal, stats))
        except (websockets.ConnectionClosed, asyncio.TimeoutError):
            raise
        except Exception as exc:
            print(f"{symbol} error: {type(exc).__name__}: {exc}", flush=True)


async def run_bot():
    while True:
        try:
            async with websockets.connect(
                PUBLIC_URI, open_timeout=20, ping_interval=20,
                ping_timeout=20, max_size=None
            ) as ws:
                print("DERIV CONNECTION SUCCESSFUL", flush=True)
                while True:
                    await scan(ws)
                    # wake 2 seconds after the next minute closes
                    await asyncio.sleep(TF - time.time() % TF + 2)
        except Exception as exc:
            print(f"FEED ERROR: {type(exc).__name__}: {exc!r}", flush=True)
            await asyncio.sleep(5)


# ============================================================
# RENDER HEALTH SERVER + KEEP ALIVE
# ============================================================

class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def do_GET(self):
        self.do_HEAD()
        self.wfile.write(b"Joey AI 5-Model Engine Active.")

    def log_message(self, *args):
        pass


def run_health_server():
    port = int(os.getenv("PORT", 10000))
    HTTPServer(("0.0.0.0", port), HealthCheckHandler).serve_forever()


def keep_alive_loop():
    url = os.getenv("RENDER_EXTERNAL_URL")
    while url:
        time.sleep(600)
        try:
            requests.get(url, timeout=15)
        except Exception as exc:
            print(f"Keep-alive warning: {exc}", flush=True)


if __name__ == "__main__":
    threading.Thread(target=run_health_server, daemon=True).start()
    threading.Thread(target=keep_alive_loop, daemon=True).start()
    post_discord("✅ Joey AI 5-Model engine online: GOLD, V25, V100 (1m, Standard)")
    asyncio.run(run_bot())
