import os
import json
import time
import asyncio
import threading
from datetime import datetime, timezone, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer

import requests
import websockets

# ============================================================
# Python port of "Gold 5-Model ICT Engine" (1m) - signals only
# ============================================================

DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL")
PUBLIC_URI = "wss://api.derivws.com/trading/v1/options/ws/public"

ALL_MODELS = (1, 2, 3, 4, 5)
NO_SMT = (1, 2, 5)

MARKETS = {
    "R_25":      {"name": "Volatility 25",  "models": NO_SMT,     "smt": None},
    "R_100":     {"name": "Volatility 100", "models": NO_SMT,     "smt": None},
    "frxXAUUSD": {"name": "Gold",           "models": ALL_MODELS, "smt": "frxXAGUSD"},
}

TRIGGERS = ["Zone retest", "Retest + rejection", "MSS close"]

CANDLES = 5000          # backtest length (1m candles)
HTF_SECS = 900          # Auto bias on 1m = 15m
CHART_UTC_OFFSET = 4    # your TradingView chart time zone (UTC+4)
PRICE_DP = 3

# ---- Indicator settings: must match TradingView inputs ----
MODE = "Standard"
DISC = "50% discount"   # "50% discount", "OTE 62-79%", "Off"
BIAS_ON = True          # HTF bias "Auto"
PIV_LEN = 3
SL_BUF = 0.15
RETEST_BARS = 20
SMT_INVERSE = False

IS_STD = MODE == "Standard"
IS_STR = MODE == "Strict"
DISP_ATR = 0.5 if IS_STD else 1.2 if IS_STR else 0.8
BODY_PCT = 0.5 if IS_STD else 0.7 if IS_STR else 0.6
MIN_DEPTH = 0.10 if IS_STR else 0.0 if IS_STD else 0.05
MAX_SHIFT = 30 if IS_STD else 12 if IS_STR else 20
GAP_ATR = 0.0 if IS_STD else 0.15 if IS_STR else 0.05

NAN = float("nan")


def isna(x):
    return x != x


# ============================================================
# SERIES HELPERS
# ============================================================

def atr_series(c, length=14):
    out = [NAN] * len(c)
    trs = []
    for i, bar in enumerate(c):
        tr = bar["high"] - bar["low"]
        if i:
            pc = c[i - 1]["close"]
            tr = max(tr, abs(bar["high"] - pc), abs(bar["low"] - pc))
        trs.append(tr)
        if i == length - 1:
            out[i] = sum(trs) / length
        elif i >= length:
            out[i] = (out[i - 1] * (length - 1) + tr) / length
    return out


def htf_series(candles, htf):
    """close[1] and EMA50[1] of the 15m chart, as in request.security."""
    alpha = 2 / 51
    emas = []
    for i, bar in enumerate(htf):
        prev = emas[-1] if emas else bar["close"]
        emas.append(alpha * bar["close"] + (1 - alpha) * prev)

    hc, he, j = [], [], -1
    for bar in candles:
        period = bar["epoch"] // HTF_SECS * HTF_SECS
        while j + 1 < len(htf) and htf[j + 1]["epoch"] < period:
            j += 1
        hc.append(htf[j]["close"] if j >= 0 else NAN)
        he.append(emas[j] if j >= 0 else NAN)
    return hc, he


def smt_series(candles, other):
    """Silver high/low aligned by time, last value carried forward."""
    hi, lo, j = [], [], -1
    for bar in candles:
        while j + 1 < len(other) and other[j + 1]["epoch"] <= bar["epoch"]:
            j += 1
        hi.append(other[j]["high"] if j >= 0 else NAN)
        lo.append(other[j]["low"] if j >= 0 else NAN)
    return hi, lo


# ============================================================
# ENGINE (same as Pine engine(d); shorts are mirrored)
# ============================================================

def engine(d, candles, atr, hc, he, smt_hi, smt_lo, models, trig):
    n = len(candles)
    o = [d * b["open"] for b in candles]
    c = [d * b["close"] for b in candles]
    h = [b["high"] if d == 1 else -b["low"] for b in candles]
    l = [b["low"] if d == 1 else -b["high"] for b in candles]
    if d == 1:
        si = [-x for x in smt_hi] if SMT_INVERSE else smt_lo
    else:
        si = smt_lo if SMT_INVERSE else [-x for x in smt_hi]

    liq = liq_smt = swing_hi = ext = mss_lvl = cisd = NAN
    swing_hi_bar = sw_bar = piv_bar = mss_bar = arm_bar = None
    smt = False
    z_top = [NAN] * 5
    z_bot = [NAN] * 5
    out = [(0, NAN)] * n

    for t in range(n):
        a = atr[t]

        # pivots, confirmed PIV_LEN bars later
        p = t - PIV_LEN
        if p - PIV_LEN >= 0:
            left = range(p - PIV_LEN, p)
            right = range(p + 1, t + 1)
            if all(l[j] >= l[p] for j in left) and all(l[j] > l[p] for j in right):
                liq = l[p]
                liq_smt = si[p]
            if all(h[j] <= h[p] for j in left) and all(h[j] < h[p] for j in right):
                swing_hi = h[p]
                swing_hi_bar = p

        # 1) sweep
        if not isna(liq) and l[t] < liq:
            deep = liq - l[t] >= MIN_DEPTH * a
            reject = not IS_STR or c[t] > (h[t] + l[t]) / 2
            if c[t] > liq and deep and reject and not isna(swing_hi) and swing_hi > c[t]:
                sw_bar = t
                ext = l[t]
                mss_lvl = swing_hi
                piv_bar = swing_hi_bar
                window = si[max(0, t - 2):t + 1]
                si_min = min(window) if not any(isna(x) for x in window) else NAN
                smt = not isna(liq_smt) and si_min > liq_smt
                mss_bar = arm_bar = None
                z_top = [NAN] * 5
                z_bot = [NAN] * 5
                cisd = NAN
                i = 0
                while i < 4 and t - i >= 0 and c[t - i] >= o[t - i]:
                    i += 1
                while i < 30 and t - i >= 0 and c[t - i] < o[t - i]:
                    cisd = o[t - i]
                    i += 1
            liq = NAN

        # invalidation
        if sw_bar is not None and t > sw_bar:
            too_slow = mss_bar is None and t - sw_bar > MAX_SHIFT
            stale = arm_bar is not None and t - arm_bar > RETEST_BARS
            if l[t] < ext or too_slow or stale:
                sw_bar = None

        # 2) MSS with displacement
        if sw_bar is not None and mss_bar is None and t > sw_bar and c[t] > mss_lvl:
            disp = False
            for i in range(0, 1 if IS_STR else 3):
                k = t - i
                if k > sw_bar and c[k] - o[k] >= DISP_ATR * a and c[k] - o[k] >= BODY_PCT * (h[k] - l[k]):
                    disp = True
            cisd_ok = not IS_STR or (not isna(cisd) and c[t] > cisd)
            if disp and cisd_ok:
                mss_bar = t
            else:
                sw_bar = None

        # 3) zones
        new_arm = False
        if (sw_bar is not None and t > sw_bar
                and (arm_bar is None or (mss_bar is not None and t == mss_bar + 1))):
            age = t - sw_bar
            f_bot = f_top = b_bot = b_top = NAN
            for i in range(0, age):
                m = t - i - 1
                if (t - i - 2 >= 0 and l[t - i] - h[t - i - 2] > GAP_ATR * a
                        and c[m] - o[m] >= BODY_PCT * (h[m] - l[m])):
                    f_bot = h[t - i - 2]
                    f_top = l[t - i]
            for i in range(age, age + 16):
                if t - i - 2 >= 0 and l[t - i - 2] - h[t - i] > GAP_ATR * a:
                    b_bot = h[t - i]
                    b_top = l[t - i - 2]
                    break

            has_bpr = False
            if not isna(f_bot) and not isna(b_bot):
                bpr_bot = max(f_bot, b_bot)
                bpr_top = min(f_top, b_top)
                has_bpr = bpr_top > bpr_bot

            ready = mss_bar is not None and t == mss_bar + 1
            if 2 in models and has_bpr and (ready or (not IS_STR and mss_bar is None)):
                z_bot[1], z_top[1] = bpr_bot, bpr_top

            if ready:
                k_bot = k_top = NAN
                k = t - piv_bar
                for j in range(k, k + 6):
                    q = t - j
                    if q >= 0 and c[q] > o[q]:
                        k_bot, k_top = l[q], h[q]
                        break
                if 1 in models and not isna(f_bot):
                    z_bot[0], z_top[0] = f_bot, f_top
                if 3 in models and smt and not isna(b_top) and c[t] > b_top:
                    z_bot[2], z_top[2] = b_bot, b_top
                if 4 in models and smt and not isna(k_bot):
                    z_bot[3], z_top[3] = k_bot, k_top
                if (5 in models and not isna(k_bot) and not isna(f_bot)
                        and min(f_top, k_top) > max(f_bot, k_bot)):
                    z_bot[4], z_top[4] = max(f_bot, k_bot), min(f_top, k_top)

            # discount filter
            top = max(h[sw_bar:t + 1])
            rng = top - ext
            for z in range(5):
                zt, zb = z_top[z], z_bot[z]
                if isna(zt):
                    continue
                mid = (zt + zb) / 2
                if DISC == "Off":
                    ok = True
                elif DISC == "50% discount":
                    ok = mid <= top - 0.5 * rng
                else:
                    ok = zb <= top - 0.62 * rng and zt >= top - 0.79 * rng
                if ok:
                    new_arm = True
                else:
                    z_top[z] = z_bot[z] = NAN
            if new_arm:
                arm_bar = t

        # 4) entry
        if sw_bar is not None and arm_bar is not None:
            bias_ok = not BIAS_ON or d * hc[t] > d * he[t]
            mask = 0
            for z in range(5):
                zt, zb = z_top[z], z_bot[z]
                if isna(zt):
                    continue
                touch = t > arm_bar and l[t] <= zt and c[t] >= zb
                if trig == "MSS close":
                    hit = new_arm
                elif trig == "Zone retest":
                    hit = touch
                else:
                    hit = touch and c[t] > o[t] and c[t] >= (zt + zb) / 2
                if hit and bias_ok and c[t] > ext:
                    mask |= 1 << z
                if t > arm_bar and c[t] < zb:
                    z_top[z] = NAN
            if mask:
                out[t] = (mask, d * (ext - SL_BUF * a))
                sw_bar = None

    return out


# ============================================================
# TRADES + BACKTEST (one trade at a time, per trigger)
# ============================================================

def run_trigger(candles, longs, shorts):
    direction = 0
    sl = tp1 = tp2 = 0.0
    got1 = False
    wins1 = n1 = wins2 = n2 = 0
    signals = []

    for t, bar in enumerate(candles):
        if direction:
            up = direction == 1
            sl_hit = bar["low"] <= sl if up else bar["high"] >= sl
            hit1 = bar["high"] >= tp1 if up else bar["low"] <= tp1
            hit2 = bar["high"] >= tp2 if up else bar["low"] <= tp2
            if sl_hit:
                if not got1:
                    n1 += 1
                n2 += 1
                direction = 0
            else:
                if hit1 and not got1:
                    got1 = True
                    n1 += 1
                    wins1 += 1
                if hit2:
                    n2 += 1
                    wins2 += 1
                    direction = 0

        if not direction:
            lm, ls = longs[t]
            sm, ss = shorts[t]
            buy = lm > 0 and bar["close"] > ls
            sell = not buy and sm > 0 and bar["close"] < ss
            if buy or sell:
                direction = 1 if buy else -1
                mask = lm if buy else sm
                entry = bar["close"]
                sl = ls if buy else ss
                risk = abs(entry - sl)
                tp1 = entry + direction * risk
                tp2 = entry + direction * 2 * risk
                got1 = False
                signals.append({
                    "epoch": bar["epoch"],
                    "side": "BUY" if buy else "SELL",
                    "models": "+".join(f"M{z + 1}" for z in range(5) if mask >> z & 1),
                    "entry": entry, "sl": sl, "tp1": tp1, "tp2": tp2,
                })

    return signals, (wins1, n1, wins2, n2)


def analyse(cfg, candles, htf, silver):
    atr = atr_series(candles)
    hc, he = htf_series(candles, htf)
    smt_hi, smt_lo = smt_series(candles, silver)
    results = {}
    for trig in TRIGGERS:
        args = (candles, atr, hc, he, smt_hi, smt_lo, cfg["models"], trig)
        results[trig] = run_trigger(candles, engine(1, *args), engine(-1, *args))
    return results


# ============================================================
# DISCORD
# ============================================================

def rate(wins, total):
    return f"{100 * wins / total:.0f}% ({wins}/{total})" if total else "- (0 trades)"


def post(text):
    print(text, flush=True)
    if not DISCORD_WEBHOOK_URL:
        return
    try:
        requests.post(DISCORD_WEBHOOK_URL, json={"content": text}, timeout=10).raise_for_status()
    except Exception as exc:
        print(f"Discord warning: {exc}", flush=True)


def message(cfg, trig, s, stats, count):
    tz = timezone(timedelta(hours=CHART_UTC_OFFSET))
    when = datetime.fromtimestamp(s["epoch"], tz).strftime("%d %b %H:%M")
    w1, n1, w2, n2 = stats
    dot = "🟢" if s["side"] == "BUY" else "🔴"
    f = f".{PRICE_DP}f"
    return "\n".join([
        f"{dot} **{s['side']} | {cfg['name']} | 1m**",
        f"Models: {s['models']}",
        f"Trigger: **{trig}**",
        f"Entry: `{s['entry']:{f}}`",
        f"Stop Loss: `{s['sl']:{f}}`",
        f"TP 1:1: `{s['tp1']:{f}}`",
        f"TP 1:2: `{s['tp2']:{f}}`",
        f"Backtest ({count} candles, {trig})",
        f"Win rate 1:1: {rate(w1, n1)}",
        f"Win rate 1:2: {rate(w2, n2)}",
        f"Signal candle: {when} (chart time) | signal only, no order placed",
    ])


# ============================================================
# DERIV DATA
# ============================================================

async def history(ws, symbol, granularity, count):
    await ws.send(json.dumps({
        "ticks_history": symbol, "adjust_start_time": 1, "count": count,
        "end": "latest", "style": "candles", "granularity": granularity,
    }))
    data = json.loads(await asyncio.wait_for(ws.recv(), timeout=30))
    if "error" in data:
        raise RuntimeError(f"{symbol}: {data['error']}")
    current = int(time.time()) // granularity * granularity
    return [
        {"epoch": int(x["epoch"]), "open": float(x["open"]), "high": float(x["high"]),
         "low": float(x["low"]), "close": float(x["close"])}
        for x in data.get("candles", [])
        if int(x["epoch"]) < current       # closed candles only
    ]


last_seen = {}


async def check_market(ws, symbol, cfg):
    candles = await history(ws, symbol, 60, CANDLES)
    if not candles:
        return
    latest = candles[-1]["epoch"]
    previous = last_seen.get(symbol)
    if latest == previous:
        return

    htf = await history(ws, symbol, HTF_SECS, 1000)
    silver = await history(ws, cfg["smt"], 60, CANDLES) if cfg["smt"] else []
    results = analyse(cfg, candles, htf, silver)

    for trig, (signals, stats) in results.items():
        if previous is None:
            print(f"{cfg['name']} | {trig} | 1:1 {rate(*stats[:2])} | "
                  f"1:2 {rate(*stats[2:])}", flush=True)
            continue
        for s in signals:
            fresh = time.time() - s["epoch"] < 240
            if s["epoch"] > previous and fresh:
                post(message(cfg, trig, s, stats, len(candles)))

    last_seen[symbol] = latest


async def bot_loop():
    while True:
        try:
            async with websockets.connect(
                PUBLIC_URI, open_timeout=20, ping_interval=20,
                ping_timeout=20, max_size=10_000_000,
            ) as ws:
                print("Connected to Deriv", flush=True)
                while True:
                    for symbol, cfg in MARKETS.items():
                        await check_market(ws, symbol, cfg)
                    # wake 2 seconds after the next candle closes
                    await asyncio.sleep(62 - time.time() % 60)
        except Exception as exc:
            print(f"FEED ERROR: {type(exc).__name__}: {exc!r}", flush=True)
            await asyncio.sleep(5)


# ============================================================
# RENDER HEALTH SERVER + KEEP-ALIVE
# ============================================================

class Health(BaseHTTPRequestHandler):
    def _head(self):
        self.send_response(200)
        self.send_header("Content-type", "text/plain")
        self.end_headers()

    def do_GET(self):
        self._head()
        self.wfile.write(b"Bot active")

    def do_HEAD(self):
        self._head()

    def log_message(self, *args):
        pass


def keep_alive():
    url = os.getenv("RENDER_EXTERNAL_URL")
    while url:
        time.sleep(600)
        try:
            requests.get(url, timeout=15)
        except Exception as exc:
            print(f"Keep-alive warning: {exc}", flush=True)


if __name__ == "__main__":
    server = HTTPServer(("0.0.0.0", int(os.getenv("PORT", 10000))), Health)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    threading.Thread(target=keep_alive, daemon=True).start()
    asyncio.run(bot_loop())
