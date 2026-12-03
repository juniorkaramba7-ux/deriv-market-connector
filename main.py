import os
import time
import json
import asyncio
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import websockets
import pandas as pd
import numpy as np

# ============================================================
# JOEY AI - MULTI-MARKET STRATEGY INTELLIGENCE ENGINE
# ============================================================

DERIV_TOKEN = os.getenv("DERIV_TOKEN")  # kept for future authenticated use
DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL")

SYMBOLS = ["R_10", "R_25", "R_75", "R_100"]
TIMEFRAME_SECS = 300                 # M5
HISTORY_COUNT = 2000
RISK_REWARD = 2.0
SWING_LOOKBACK = 10
STOP_BUFFER = 0.001                 # 0.1% below swing low
POLL_SECONDS = 10

# Same connection endpoints and websocket request approach as supplied.
URIS = [
    "wss://api.derivws.com/trading/v1/options/ws/public",
    "wss://ws.derivws.com/websockets/v3?app_id=35854",
]

BASE_STRATEGIES = [
    "Mean-Reversion Fading",
    "Trend-Following Pullback",
    "SMC FVG Retest",
    "Momentum Sweep Breakout",
]

last_epoch_by_symbol = {}
last_report_by_symbol = {}


# ============================================================
# RENDER HEALTH SERVER
# ============================================================

class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"Joey AI Strategy Intelligence Engine Active."
        self.send_response(200)
        self.send_header("Content-type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def run_health_server():
    port = int(os.getenv("PORT", 10000))
    HTTPServer(("0.0.0.0", port), HealthCheckHandler).serve_forever()


# ============================================================
# DISCORD REPORTING
# ============================================================

def send_discord_report(symbol, report):
    if not DISCORD_WEBHOOK_URL:
        return

    try:
        import requests

        lines = [
            f"**{symbol} | M5 | 2,000-candle evaluation**",
            f"Original benchmark winner: **{report['benchmark_winner']}**",
            f"Selected strategy: **{report['selected_strategy']}**",
            "",
            "**Out-of-sample test rankings**",
        ]

        for row in report["rankings"][:5]:
            lines.append(
                f"{row['name']} — WR {row['win_rate']:.1f}% | "
                f"PF {row['profit_factor']:.2f} | "
                f"Exp {row['expectancy_r']:.2f}R | "
                f"Trades {row['trades']} | "
                f"DD {row['max_drawdown_r']:.1f}R"
            )

        if report["promoted"]:
            lines += ["", f"**Generated strategy passed promotion test:** {report['selected_strategy']}"]
        else:
            lines += ["", "No generated strategy beat the original benchmark reliably."]

        # Discord message limit is 2,000 characters.
        message = "\n".join(lines)[:1900]
        requests.post(
            DISCORD_WEBHOOK_URL,
            json={"content": message},
            timeout=10
        ).raise_for_status()

    except Exception as exc:
        print(f"Discord warning: {exc}", flush=True)


# ============================================================
# INDICATORS
# ============================================================

def calculate_indicators(source):
    df = source.copy()

    for col in ["open", "high", "low", "close"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")

    df = df.dropna(subset=["open", "high", "low", "close"]).reset_index(drop=True)

    df["ema_9"] = df["close"].ewm(span=9, adjust=False).mean()
    df["ema_21"] = df["close"].ewm(span=21, adjust=False).mean()
    df["ema_50"] = df["close"].ewm(span=50, adjust=False).mean()

    df["bb_mid"] = df["close"].rolling(20).mean()
    df["bb_std"] = df["close"].rolling(20).std()
    df["bb_upper"] = df["bb_mid"] + 2 * df["bb_std"]
    df["bb_lower"] = df["bb_mid"] - 2 * df["bb_std"]

    delta = df["close"].diff()
    gain = delta.clip(lower=0).rolling(14).mean()
    loss = (-delta.clip(upper=0)).rolling(14).mean()
    rs = gain / loss.replace(0, np.nan)
    df["rsi"] = 100 - (100 / (1 + rs))

    ema12 = df["close"].ewm(span=12, adjust=False).mean()
    ema26 = df["close"].ewm(span=26, adjust=False).mean()
    df["macd_line"] = ema12 - ema26
    df["macd_signal"] = df["macd_line"].ewm(span=9, adjust=False).mean()

    return df


# ============================================================
# STRATEGIES
# The four original conditions are retained as the benchmarks.
# Generated candidates are transparent parameter variations.
# All strategies are BUY-only, as in the supplied script.
# ============================================================

def strategy_signal(df, i, strategy):
    row = df.iloc[i]
    prev = df.iloc[i - 1]

    if pd.isna(row["bb_lower"]) or pd.isna(row["rsi"]):
        return False

    if strategy["type"] == "mean_reversion":
        return bool(
            row["close"] <= row["bb_lower"]
            and row["rsi"] < strategy["rsi_limit"]
            and row["close"] > row["ema_50"]
        )

    if strategy["type"] == "trend_pullback":
        return bool(
            row["ema_9"] > row["ema_21"]
            and row["macd_line"] > row["macd_signal"]
            and row["low"] <= row["ema_9"]
            and row["close"] > row["ema_9"]
        )

    if strategy["type"] == "fvg":
        # The previous candle completed a bullish FVG against the candle
        # two bars before it. The current candle must retrace into that gap.
        if i < 3:
            return False
        first_candle = df.iloc[i - 3]
        gap_candle = df.iloc[i - 1]
        gap_bottom = float(first_candle["high"])
        gap_top = float(gap_candle["low"])
        gap_exists = gap_top > gap_bottom
        retests_gap = row["low"] <= gap_top and row["high"] >= gap_bottom
        closes_in_gap = row["close"] >= gap_bottom and row["close"] <= gap_top
        return bool(gap_exists and retests_gap and closes_in_gap)

    if strategy["type"] == "sweep":
        start = max(0, i - strategy.get("range_lookback", 12))
        prior_range = df.iloc[start:i]
        if len(prior_range) < 5:
            return False
        range_low = prior_range["low"].min()
        return bool(row["low"] < range_low and row["close"] > row["open"])

    return False


def build_strategies():
    strategies = []

    # Original four, with their supplied core settings.
    strategies.extend([
        {
            "name": "Mean-Reversion Fading",
            "type": "mean_reversion",
            "rsi_limit": 35,
            "generated": False,
        },
        {
            "name": "Trend-Following Pullback",
            "type": "trend_pullback",
            "generated": False,
        },
        {
            "name": "SMC FVG Retest",
            "type": "fvg",
            "generated": False,
        },
        {
            "name": "Momentum Sweep Breakout",
            "type": "sweep",
            "range_lookback": 12,
            "generated": False,
        },
    ])

    # Joey's first transparent strategy-generation laboratory:
    # it tests parameter variations, not opaque or claimed machine learning.
    for rsi_limit in [25, 30, 40, 45]:
        strategies.append({
            "name": f"Joey Generated Mean Reversion RSI<{rsi_limit}",
            "type": "mean_reversion",
            "rsi_limit": rsi_limit,
            "generated": True,
        })

    for lookback in [8, 10, 16, 20]:
        strategies.append({
            "name": f"Joey Generated Sweep Range {lookback}",
            "type": "sweep",
            "range_lookback": lookback,
            "generated": True,
        })

    return strategies


# ============================================================
# CHRONOLOGICAL BACKTEST
# Signal candle closes first; entry is next candle open.
# If SL and TP are both touched in one candle, SL is assumed first.
# ============================================================

def backtest(df, strategy, start_i, end_i):
    trades = []
    equity_r = 0.0
    peak_r = 0.0
    max_dd = 0.0
    i = max(start_i, 60)

    while i < min(end_i - 1, len(df) - 1):
        if not strategy_signal(df, i, strategy):
            i += 1
            continue

        entry_i = i + 1
        entry = float(df.iloc[entry_i]["open"])

        swing_start = max(0, i - SWING_LOOKBACK + 1)
        swing_low = float(df.iloc[swing_start:i + 1]["low"].min())
        sl = swing_low * (1 - STOP_BUFFER)

        if sl >= entry:
            sl = entry - (entry * 0.005)

        risk = entry - sl
        if risk <= 0:
            i += 1
            continue

        tp = entry + (risk * RISK_REWARD)
        result_r = None
        exit_i = None

        for j in range(entry_i, min(end_i, len(df))):
            bar_low = float(df.iloc[j]["low"])
            bar_high = float(df.iloc[j]["high"])

            hit_sl = bar_low <= sl
            hit_tp = bar_high >= tp

            if hit_sl and hit_tp:
                result_r = -1.0
                exit_i = j
                break
            if hit_sl:
                result_r = -1.0
                exit_i = j
                break
            if hit_tp:
                result_r = RISK_REWARD
                exit_i = j
                break

        if result_r is None:
            # Unclosed trades at the end of a test segment are not counted.
            i += 1
            continue

        trades.append(result_r)
        equity_r += result_r
        peak_r = max(peak_r, equity_r)
        max_dd = max(max_dd, peak_r - equity_r)

        # One open trade per strategy at a time.
        i = exit_i + 1

    wins = [x for x in trades if x > 0]
    losses = [x for x in trades if x < 0]
    total = len(trades)
    gross_win = sum(wins)
    gross_loss = abs(sum(losses))

    return {
        "trades": total,
        "win_rate": (len(wins) / total * 100) if total else 0.0,
        "profit_factor": (gross_win / gross_loss) if gross_loss else (99.0 if gross_win else 0.0),
        "expectancy_r": (sum(trades) / total) if total else 0.0,
        "net_r": sum(trades),
        "max_drawdown_r": max_dd,
    }


def evaluate_market(symbol, raw_df):
    df = calculate_indicators(raw_df)

    if len(df) < 300:
        print(f"{symbol}: Not enough valid candles ({len(df)}).", flush=True)
        return None

    # Chronological split: first 60% train, next 20% validation, final 20% unseen test.
    n = len(df)
    train_end = int(n * 0.60)
    validation_end = int(n * 0.80)
    test_start = validation_end

    strategies = build_strategies()
    rows = []

    for strategy in strategies:
        train = backtest(df, strategy, 60, train_end)
        validation = backtest(df, strategy, train_end, validation_end)
        test = backtest(df, strategy, test_start, n)

        rows.append({
            "name": strategy["name"],
            "generated": strategy["generated"],
            "train": train,
            "validation": validation,
            "test": test,
        })

    # Rank only on the unseen test segment. Require a minimum trade sample.
    ranked = sorted(
        rows,
        key=lambda x: (
            x["test"]["expectancy_r"],
            x["test"]["profit_factor"],
            x["test"]["win_rate"],
        ),
        reverse=True,
    )

    original_rows = [x for x in rows if not x["generated"]]
    original_eligible = [
        x for x in original_rows
        if x["test"]["trades"] >= 5
    ]
    benchmark_pool = original_eligible or original_rows
    benchmark = max(
        benchmark_pool,
        key=lambda x: (
            x["test"]["expectancy_r"],
            x["test"]["profit_factor"],
            x["test"]["win_rate"],
        ),
    )

    # A generated strategy must beat the original benchmark on unseen data,
    # have a usable sample, positive expectancy, and positive validation expectancy.
    promoted = []
    for candidate in rows:
        if not candidate["generated"]:
            continue
        t = candidate["test"]
        v = candidate["validation"]
        b = benchmark["test"]

        passes = (
            t["trades"] >= 5
            and t["expectancy_r"] > 0
            and v["expectancy_r"] > 0
            and t["win_rate"] > b["win_rate"]
            and t["profit_factor"] > b["profit_factor"]
            and t["expectancy_r"] > b["expectancy_r"]
        )
        if passes:
            promoted.append(candidate)

    selected = max(
        promoted,
        key=lambda x: x["test"]["expectancy_r"],
    ) if promoted else benchmark

    return {
        "symbol": symbol,
        "candles": len(df),
        "benchmark_winner": benchmark["name"],
        "selected_strategy": selected["name"],
        "promoted": bool(promoted),
        "rankings": [
            {
                "name": x["name"],
                "generated": x["generated"],
                **x["test"],
            }
            for x in ranked
        ],
    }


# ============================================================
# DERIV DATA REQUESTS
# Retains the supplied websocket connection style and URI fallback.
# Each market gets its own 2,000-candle history request.
# ============================================================

async def request_history(ws, symbol):
    query = {
        "ticks_history": symbol,
        "adjust_start_time": 1,
        "count": HISTORY_COUNT,
        "end": "latest",
        "style": "candles",
        "granularity": TIMEFRAME_SECS,
    }

    await ws.send(json.dumps(query))
    raw = await asyncio.wait_for(ws.recv(), timeout=25)
    data = json.loads(raw)

    if "error" in data:
        raise RuntimeError(f"{symbol}: {data['error']}")

    if "candles" not in data:
        raise RuntimeError(f"{symbol}: Deriv response did not contain candles.")

    frame = pd.DataFrame(data["candles"])
    if frame.empty:
        raise RuntimeError(f"{symbol}: empty candle history.")

    return frame


async def run_all_markets(ws):
    for symbol in SYMBOLS:
        try:
            df = await request_history(ws, symbol)

            if len(df) < HISTORY_COUNT:
                print(
                    f"{symbol}: received {len(df)} candles; "
                    f"requested {HISTORY_COUNT}.",
                    flush=True,
                )
            else:
                print(f"{symbol}: loaded {len(df)} M5 candles.", flush=True)

            completed_epoch = int(df.iloc[-2]["epoch"]) if len(df) >= 2 else None

            if completed_epoch is not None and completed_epoch != last_epoch_by_symbol.get(symbol):
                last_epoch_by_symbol[symbol] = completed_epoch

                report = evaluate_market(symbol, df)
                if report:
                    print_report(report)
                    send_discord_report(symbol, report)
                    last_report_by_symbol[symbol] = report

        except Exception as exc:
            print(f"{symbol} processing error: {type(exc).__name__}: {exc}", flush=True)


def print_report(report):
    print("\n" + "=" * 58, flush=True)
    print(f"JOEY STRATEGY LAB | {report['symbol']} | M5", flush=True)
    print(f"Candles evaluated: {report['candles']}", flush=True)
    print(f"Original benchmark: {report['benchmark_winner']}", flush=True)
    print(f"Selected strategy: {report['selected_strategy']}", flush=True)
    print(f"Generated strategy promoted: {report['promoted']}", flush=True)
    print("-" * 58 + "\n", flush=True)

    for rank, row in enumerate(report["rankings"][:8], start=1):
        label = "GENERATED" if row["generated"] else "ORIGINAL"
        print(
            f"{rank}. [{label}] {row['name']} | "
            f"WR {row['win_rate']:.1f}% | "
            f"PF {row['profit_factor']:.2f} | "
            f"Exp {row['expectancy_r']:.2f}R | "
            f"Trades {row['trades']} | "
            f"DD {row['max_drawdown_r']:.1f}R",
            flush=True,
        )

    print("=" * 58 + "\n", flush=True)


async def start_deriv_pipeline():
    while True:
        connected = False

        for uri in URIS:
            print(f"Connecting to {uri}", flush=True)

            try:
                async with websockets.connect(
                    uri,
                    open_timeout=20,
                    ping_interval=20,
                    ping_timeout=20,
                ) as ws:
                    print("DERIV CONNECTION SUCCESSFUL", flush=True)
                    connected = True

                    while True:
                        await run_all_markets(ws)
                        await asyncio.sleep(POLL_SECONDS)

            except Exception as exc:
                print(
                    f"CONNECTION ERROR: {type(exc).__name__}: {exc!r}",
                    flush=True,
                )
                print("Trying next connection...", flush=True)

        if not connected:
            await asyncio.sleep(5)


# ============================================================
# MAIN
# ============================================================

if __name__ == "__main__":
    threading.Thread(target=run_health_server, daemon=True).start()

    print("=" * 58, flush=True)
    print("JOEY AI STRATEGY INTELLIGENCE ENGINE", flush=True)
    print(f"MARKETS: {', '.join(SYMBOLS)}", flush=True)
    print("TIMEFRAME: M5", flush=True)
    print(f"HISTORY TARGET: {HISTORY_COUNT} candles per market", flush=True)
    print("ORIGINAL STRATEGIES: 4", flush=True)
    print("GENERATED STRATEGY VARIATIONS: 8", flush=True)
    print("RISK REWARD: 1:2 | BUY-ONLY | PAPER RESEARCH", flush=True)
    print("NO LIVE ORDERS ARE PLACED", flush=True)
    print("=" * 58, flush=True)

    while True:
        try:
            asyncio.run(start_deriv_pipeline())
        except Exception as exc:
            print(f"MAIN LOOP ERROR: {type(exc).__name__}: {exc!r}", flush=True)

        print("Reconnecting in 5 seconds...", flush=True)
        time.sleep(5)
