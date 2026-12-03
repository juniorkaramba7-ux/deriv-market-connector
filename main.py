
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

DERIV_TOKEN = os.getenv("DERIV_TOKEN")
DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL")

SYMBOLS = ["R_10", "R_25", "R_75", "R_100"]
TIMEFRAME_SECS = 300
HISTORY_COUNT = 5000
RISK_REWARD = 2.0
SWING_LOOKBACK = 10
STOP_BUFFER = 0.001
POLL_SECONDS = 10

PUBLIC_URI = "wss://api.derivws.com/trading/v1/options/ws/public"

last_epoch_by_symbol = {}
last_report_by_symbol = {}
last_signal_keys = set()
live_tick_prices = {}

# LIVE STRATEGY ASSIGNMENTS
LIVE_STRATEGIES = {
    "R_100": [
        "Trend-Following Pullback",
        "SMC FVG Retest"
    ],
    "R_75": [
        "Trend-Following Pullback"
    ],
    "R_25": [
        "Momentum Sweep Breakout"
    ],
    "R_10": [
        "Joey Generated Sweep Range 8"
    ],
}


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
    HTTPServer(
        ("0.0.0.0", port),
        HealthCheckHandler
    ).serve_forever()


# ============================================================
# DISCORD REPORTING
# ============================================================

def send_discord_report(symbol, report):

    if not DISCORD_WEBHOOK_URL:
        return

    try:
        import requests

        lines = [
            f"**{symbol} | M5 | 5,000-candle evaluation**",
            f"Original benchmark winner: **{report['benchmark_winner']}**",
            f"Selected strategy: **{report['selected_strategy']}**",
            "",
            "**Out-of-sample test rankings**",
        ]

        for row in report["rankings"][:5]:
            lines.append(
                f"{row['name']} — "
                f"WR {row['win_rate']:.1f}% | "
                f"PF {row['profit_factor']:.2f} | "
                f"Exp {row['expectancy_r']:.2f}R | "
                f"Trades {row['trades']} | "
                f"DD {row['max_drawdown_r']:.1f}R"
            )

        if report["promoted"]:
            lines += [
                "",
                f"**Generated strategy passed promotion test:** "
                f"{report['selected_strategy']}"
            ]
        else:
            lines += [
                "",
                "No generated strategy beat the original benchmark reliably."
            ]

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
        df[col] = pd.to_numeric(
            df[col],
            errors="coerce"
        )

    df = df.dropna(
        subset=["open", "high", "low", "close"]
    ).reset_index(drop=True)

    df["ema_9"] = df["close"].ewm(
        span=9,
        adjust=False
    ).mean()

    df["ema_21"] = df["close"].ewm(
        span=21,
        adjust=False
    ).mean()

    df["ema_50"] = df["close"].ewm(
        span=50,
        adjust=False
    ).mean()

    df["bb_mid"] = df["close"].rolling(20).mean()
    df["bb_std"] = df["close"].rolling(20).std()

    df["bb_upper"] = (
        df["bb_mid"] + 2 * df["bb_std"]
    )

    df["bb_lower"] = (
        df["bb_mid"] - 2 * df["bb_std"]
    )

    delta = df["close"].diff()

    gain = delta.clip(lower=0).rolling(14).mean()
    loss = (-delta.clip(upper=0)).rolling(14).mean()

    rs = gain / loss.replace(0, np.nan)

    df["rsi"] = 100 - (100 / (1 + rs))

    ema12 = df["close"].ewm(
        span=12,
        adjust=False
    ).mean()

    ema26 = df["close"].ewm(
        span=26,
        adjust=False
    ).mean()

    df["macd_line"] = ema12 - ema26

    df["macd_signal"] = df["macd_line"].ewm(
        span=9,
        adjust=False
    ).mean()

    return df


# ============================================================
# ORIGINAL STRATEGY CONDITIONS FOR BACKTESTING
# ============================================================

def strategy_signal(df, i, strategy):

    row = df.iloc[i]

    if (
        pd.isna(row["bb_lower"])
        or pd.isna(row["rsi"])
    ):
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

        if i < 3:
            return False

        first_candle = df.iloc[i - 3]
        gap_candle = df.iloc[i - 1]

        gap_bottom = float(first_candle["high"])
        gap_top = float(gap_candle["low"])

        gap_exists = gap_top > gap_bottom

        retests_gap = (
            row["low"] <= gap_top
            and row["high"] >= gap_bottom
        )

        closes_in_gap = (
            row["close"] >= gap_bottom
            and row["close"] <= gap_top
        )

        return bool(
            gap_exists
            and retests_gap
            and closes_in_gap
        )

    if strategy["type"] == "sweep":

        lookback = strategy.get("range_lookback", 12)

        start = max(0, i - lookback)
        prior_range = df.iloc[start:i]

        if len(prior_range) < 5:
            return False

        range_low = prior_range["low"].min()

        return bool(
            row["low"] < range_low
            and row["close"] > row["open"]
        )

    return False


# ============================================================
# LIVE BUY AND SELL SIGNAL CONDITIONS
# ============================================================

def strategy_direction(df, i, strategy):

    row = df.iloc[i]

    if strategy["type"] == "trend_pullback":

        if (
            row["ema_9"] > row["ema_21"]
            and row["macd_line"] > row["macd_signal"]
            and row["low"] <= row["ema_9"]
            and row["close"] > row["ema_9"]
        ):
            return "BUY"

        if (
            row["ema_9"] < row["ema_21"]
            and row["macd_line"] < row["macd_signal"]
            and row["high"] >= row["ema_9"]
            and row["close"] < row["ema_9"]
        ):
            return "SELL"

    elif strategy["type"] == "fvg":

        if i >= 3:

            first = df.iloc[i - 3]
            gap = df.iloc[i - 1]

            bull_bottom = float(first["high"])
            bull_top = float(gap["low"])

            if (
                bull_top > bull_bottom
                and row["low"] <= bull_top
                and row["high"] >= bull_bottom
                and bull_bottom <= row["close"] <= bull_top
            ):
                return "BUY"

            bear_bottom = float(gap["high"])
            bear_top = float(first["low"])

            if (
                bear_top > bear_bottom
                and row["high"] >= bear_bottom
                and row["low"] <= bear_top
                and bear_bottom <= row["close"] <= bear_top
            ):
                return "SELL"

    elif strategy["type"] == "sweep":

        lookback = strategy.get("range_lookback", 12)

        prior = df.iloc[
            max(0, i - lookback):i
        ]

        if len(prior) >= 5:

            range_low = float(prior["low"].min())
            range_high = float(prior["high"].max())

            if (
                row["low"] < range_low
                and row["close"] > row["open"]
                and row["close"] > range_low
            ):
                return "BUY"

            if (
                row["high"] > range_high
                and row["close"] < row["open"]
                and row["close"] < range_high
            ):
                return "SELL"

    return None


# ============================================================
# STRATEGY BUILDER
# ============================================================

def build_strategies():

    strategies = [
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
    ]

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


def live_strategy_specs(symbol):

    wanted = LIVE_STRATEGIES.get(symbol, [])

    return [
        s for s in build_strategies()
        if s["name"] in wanted
    ]


# ============================================================
# LIVE SIGNAL ALERTS
# ============================================================

def send_live_signal(
    symbol,
    strategy,
    direction,
    entry,
    stop,
    target,
    candle_epoch
):

    message = (
        f" 🚨 **JOEY AI LIVE SIGNAL **🚨 | {symbol} | M5**\n"
        f"Direction: **{direction}**\n"
        f"💵Strategy: **{strategy}**\n"
        f"📌Entry reference: `{entry:.5f}`\n"
        f"🛑Stop loss: `{stop:.5f}`\n"
        f"✅Take profit (1:2 RR): `{target:.5f}`\n"
        f"Candle close epoch: `{candle_epoch}`\n"
        f"Paper signal only — no order placed."
    )

    print(
        "\n" + message.replace("**", "").replace("`", "") + "\n",
        flush=True
    )

    if DISCORD_WEBHOOK_URL:

        try:
            import requests

            requests.post(
                DISCORD_WEBHOOK_URL,
                json={"content": message},
                timeout=10
            ).raise_for_status()

        except Exception as exc:
            print(
                f"Discord signal warning: {exc}",
                flush=True
            )


def evaluate_live_signals(symbol, raw_df):

    df = calculate_indicators(raw_df)

    # Use the previous candle because the last candle is forming.
    i = len(df) - 2

    if i < 60:
        return

    row = df.iloc[i]
    candle_epoch = int(row["epoch"])

    for strategy in live_strategy_specs(symbol):

        direction = strategy_direction(
            df,
            i,
            strategy
        )

        if not direction:
            continue

        signal_key = (
            symbol,
            strategy["name"],
            direction,
            candle_epoch
        )

        if signal_key in last_signal_keys:
            continue

        start = max(0, i - SWING_LOOKBACK + 1)

        entry = float(row["close"])

        if direction == "BUY":

            swing = float(
                df.iloc[start:i + 1]["low"].min()
            )

            stop = swing * (1 - STOP_BUFFER)

            if stop >= entry:
                stop = entry - entry * 0.005

            risk = entry - stop
            target = entry + risk * RISK_REWARD

        else:

            swing = float(
                df.iloc[start:i + 1]["high"].max()
            )

            stop = swing * (1 + STOP_BUFFER)

            if stop <= entry:
                stop = entry + entry * 0.005

            risk = stop - entry
            target = entry - risk * RISK_REWARD

        if risk <= 0 or target <= 0:
            continue

        last_signal_keys.add(signal_key)

        send_live_signal(
            symbol,
            strategy["name"],
            direction,
            entry,
            stop,
            target,
            candle_epoch
        )


# ============================================================
# CHRONOLOGICAL BACKTEST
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

        swing_start = max(
            0,
            i - SWING_LOOKBACK + 1
        )

        swing_low = float(
            df.iloc[swing_start:i + 1]["low"].min()
        )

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

        for j in range(
            entry_i,
            min(end_i, len(df))
        ):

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
            i += 1
            continue

        trades.append(result_r)

        equity_r += result_r
        peak_r = max(peak_r, equity_r)
        max_dd = max(
            max_dd,
            peak_r - equity_r
        )

        i = exit_i + 1

    wins = [x for x in trades if x > 0]
    losses = [x for x in trades if x < 0]

    total = len(trades)
    gross_win = sum(wins)
    gross_loss = abs(sum(losses))

    return {
        "trades": total,
        "win_rate": (
            len(wins) / total * 100
            if total else 0.0
        ),
        "profit_factor": (
            gross_win / gross_loss
            if gross_loss
            else (99.0 if gross_win else 0.0)
        ),
        "expectancy_r": (
            sum(trades) / total
            if total else 0.0
        ),
        "net_r": sum(trades),
        "max_drawdown_r": max_dd,
    }


# ============================================================
# MARKET EVALUATION
# ============================================================

def evaluate_market(symbol, raw_df):

    df = calculate_indicators(raw_df)

    if len(df) < 300:
        print(
            f"{symbol}: Not enough valid candles ({len(df)}).",
            flush=True
        )
        return None

    n = len(df)

    train_end = int(n * 0.60)
    validation_end = int(n * 0.80)
    test_start = validation_end

    strategies = build_strategies()
    rows = []

    for strategy in strategies:

        train = backtest(
            df,
            strategy,
            60,
            train_end
        )

        validation = backtest(
            df,
            strategy,
            train_end,
            validation_end
        )

        test = backtest(
            df,
            strategy,
            test_start,
            n
        )

        rows.append({
            "name": strategy["name"],
            "generated": strategy["generated"],
            "train": train,
            "validation": validation,
            "test": test,
        })

    ranked = sorted(
        rows,
        key=lambda x: (
            x["test"]["expectancy_r"],
            x["test"]["profit_factor"],
            x["test"]["win_rate"],
        ),
        reverse=True,
    )

    original_rows = [
        x for x in rows
        if not x["generated"]
    ]

    original_eligible = [
        x for x in original_rows
        if x["test"]["trades"] >= 5
    ]

    benchmark_pool = (
        original_eligible
        or original_rows
    )

    benchmark = max(
        benchmark_pool,
        key=lambda x: (
            x["test"]["expectancy_r"],
            x["test"]["profit_factor"],
            x["test"]["win_rate"],
        ),
    )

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

    selected = (
        max(
            promoted,
            key=lambda x: x["test"]["expectancy_r"]
        )
        if promoted
        else benchmark
    )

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
# DERIV HISTORICAL CANDLE REQUESTS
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

    raw = await asyncio.wait_for(
        ws.recv(),
        timeout=25
    )

    data = json.loads(raw)

    if "error" in data:
        raise RuntimeError(
            f"{symbol}: {data['error']}"
        )

    if "candles" not in data:
        raise RuntimeError(
            f"{symbol}: Deriv response did not contain candles."
        )

    frame = pd.DataFrame(data["candles"])

    if frame.empty:
        raise RuntimeError(
            f"{symbol}: empty candle history."
        )

    return frame


async def run_all_markets(ws):

    for symbol in SYMBOLS:

        try:
            df = await request_history(
                ws,
                symbol
            )

            print(
                f"{symbol}: received {len(df)} M5 candles "
                f"(target {HISTORY_COUNT}).",
                flush=True
            )

            completed_epoch = (
                int(df.iloc[-2]["epoch"])
                if len(df) >= 2
                else None
            )

            if (
                completed_epoch is not None
                and completed_epoch != last_epoch_by_symbol.get(symbol)
            ):

                last_epoch_by_symbol[symbol] = completed_epoch

                evaluate_live_signals(
                    symbol,
                    df
                )

                report = evaluate_market(
                    symbol,
                    df
                )

                if report:
                    print_report(report)
                    send_discord_report(
                        symbol,
                        report
                    )

                    last_report_by_symbol[symbol] = report

        except Exception as exc:

            print(
                f"{symbol} processing error: "
                f"{type(exc).__name__}: {exc}",
                flush=True
            )


# ============================================================
# REPORT DISPLAY
# ============================================================

def print_report(report):

    print("\n" + "=" * 58, flush=True)

    print(
        f"JOEY STRATEGY LAB | {report['symbol']} | M5",
        flush=True
    )

    print(
        f"Candles evaluated: {report['candles']}",
        flush=True
    )

    print(
        f"Original benchmark: {report['benchmark_winner']}",
        flush=True
    )

    print(
        f"Selected strategy: {report['selected_strategy']}",
        flush=True
    )

    print(
        f"Generated strategy promoted: {report['promoted']}",
        flush=True
    )

    print("-" * 58, flush=True)

    for rank, row in enumerate(
        report["rankings"][:8],
        start=1
    ):

        label = (
            "GENERATED"
            if row["generated"]
            else "ORIGINAL"
        )

        print(
            f"{rank}. [{label}] {row['name']} | "
            f"WR {row['win_rate']:.1f}% | "
            f"PF {row['profit_factor']:.2f} | "
            f"Exp {row['expectancy_r']:.2f}R | "
            f"Trades {row['trades']} | "
            f"DD {row['max_drawdown_r']:.1f}R",
            flush=True
        )

    print("=" * 58 + "\n", flush=True)


# ============================================================
# HISTORY CONNECTION
# ============================================================

async def history_poll_loop():

    while True:

        try:

            print(
                f"Connecting history feed to {PUBLIC_URI}",
                flush=True
            )

            async with websockets.connect(
                PUBLIC_URI,
                open_timeout=20,
                ping_interval=20,
                ping_timeout=20
            ) as ws:

                print(
                    "DERIV HISTORY CONNECTION SUCCESSFUL",
                    flush=True
                )

                while True:

                    await run_all_markets(ws)

                    await asyncio.sleep(POLL_SECONDS)

        except Exception as exc:

            print(
                f"HISTORY FEED ERROR: "
                f"{type(exc).__name__}: {exc!r}",
                flush=True
            )

            await asyncio.sleep(5)


# ============================================================
# LIVE TICK CONNECTION
# ============================================================

async def live_tick_loop():

    while True:

        try:

            print(
                "Connecting live tick stream",
                flush=True
            )

            async with websockets.connect(
                PUBLIC_URI,
                open_timeout=20,
                ping_interval=20,
                ping_timeout=20
            ) as ws:

                for symbol in SYMBOLS:

                    await ws.send(
                        json.dumps({
                            "ticks": symbol,
                            "subscribe": 1
                        })
                    )

                print(
                    f"LIVE TICK STREAM ACTIVE: {', '.join(SYMBOLS)}",
                    flush=True
                )

                async for raw in ws:

                    message = json.loads(raw)

                    tick = message.get("tick")

                    if tick:

                        symbol = tick.get("symbol")
                        quote = tick.get("quote")
                        epoch = tick.get("epoch")

                        if (
                            symbol in SYMBOLS
                            and quote is not None
                        ):

                            live_tick_prices[symbol] = {
                                "quote": float(quote),
                                "epoch": epoch
                            }

        except Exception as exc:

            print(
                f"LIVE TICK FEED ERROR: "
                f"{type(exc).__name__}: {exc!r}",
                flush=True
            )

            await asyncio.sleep(5)


# ============================================================
# START BOTH CONNECTIONS
# ============================================================

async def start_deriv_pipeline():

    await asyncio.gather(
        history_poll_loop(),
        live_tick_loop()
    )


# ============================================================
# MAIN
# ============================================================

if __name__ == "__main__":

    threading.Thread(
        target=run_health_server,
        daemon=True
    ).start()

    print("=" * 58, flush=True)

    print(
        "JOEY AI STRATEGY INTELLIGENCE ENGINE",
        flush=True
    )

    print(
        f"MARKETS: {', '.join(SYMBOLS)}",
        flush=True
    )

    print(
        "TIMEFRAME: M5",
        flush=True
    )

    print(
        f"HISTORY TARGET: {HISTORY_COUNT} candles per market",
        flush=True
    )

    print(
        "ORIGINAL STRATEGIES: 4",
        flush=True
    )

    print(
        "GENERATED STRATEGY VARIATIONS: 8",
        flush=True
    )

    print(
        "RISK REWARD: 1:2 | LIVE BUY/SELL SIGNALS AFTER M5 CLOSE",
        flush=True
    )

    for market, strategies in LIVE_STRATEGIES.items():

        print(
            f"LIVE {market}: {', '.join(strategies)}",
            flush=True
        )

    print(
        "NO LIVE ORDERS ARE PLACED",
        flush=True
    )

    print("=" * 58, flush=True)

    while True:

        try:

            asyncio.run(
                start_deriv_pipeline()
            )

        except Exception as exc:

            print(
                f"MAIN LOOP ERROR: "
                f"{type(exc).__name__}: {exc!r}",
                flush=True
            )

        print(
            "Reconnecting in 5 seconds...",
            flush=True
        )

        time.sleep(5)
