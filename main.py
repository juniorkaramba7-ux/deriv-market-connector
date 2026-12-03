
import os
import time
import json
import asyncio
import websockets
import pandas as pd
import numpy as np
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

# ==========================================
# CONFIGURATION
# ==========================================

DERIV_TOKEN = os.getenv("DERIV_TOKEN")
DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL")

TARGET_INDEX = "R_75"
TIMEFRAME_SECS = 300
HISTORY_COUNT = 2000

# ==========================================
# STRATEGY PERFORMANCE LEDGERS
# ==========================================

strategy_ledgers = {
    "Mean-Reversion Fading": {
        "in_position": False, "buy_price": 0.0,
        "stop_loss": 0.0, "take_profit": 0.0, "trades": []
    },
    "Trend-Following Pullback": {
        "in_position": False, "buy_price": 0.0,
        "stop_loss": 0.0, "take_profit": 0.0, "trades": []
    },
    "SMC FVG Retest": {
        "in_position": False, "buy_price": 0.0,
        "stop_loss": 0.0, "take_profit": 0.0, "trades": []
    },
    "Momentum Sweep Breakout": {
        "in_position": False, "buy_price": 0.0,
        "stop_loss": 0.0, "take_profit": 0.0, "trades": []
    }
}


def update_backtest_ledger(name, price, trigger_buy=False, sl=0, tp=0):

    ledger = strategy_ledgers[name]

    if ledger["in_position"]:

        if price <= ledger["stop_loss"]:
            pnl = ledger["stop_loss"] - ledger["buy_price"]
            ledger["trades"].append(pnl)
            ledger["in_position"] = False

        elif price >= ledger["take_profit"]:
            pnl = ledger["take_profit"] - ledger["buy_price"]
            ledger["trades"].append(pnl)
            ledger["in_position"] = False

    if trigger_buy and not ledger["in_position"]:
        ledger["buy_price"] = price
        ledger["stop_loss"] = sl
        ledger["take_profit"] = tp
        ledger["in_position"] = True

    trades = ledger["trades"]
    wins = [x for x in trades if x > 0]
    losses = [x for x in trades if x <= 0]

    total = len(trades)

    win_rate = (len(wins) / total * 100) if total else 0

    gross_profit = sum(wins)
    gross_loss = abs(sum(losses))

    if gross_loss > 0:
        profit_factor = gross_profit / gross_loss
    else:
        profit_factor = gross_profit if gross_profit > 0 else 0

    return {
        "win_rate": f"{win_rate:.1f}%",
        "profit_factor": f"{profit_factor:.2f}",
        "total_trades": total
    }


# ==========================================
# RENDER HEALTH SERVER
# ==========================================

class HealthCheckHandler(BaseHTTPRequestHandler):

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-type", "text/plain")
        self.end_headers()
        self.wfile.write(b"Joey Multi-Strategy Engine Active.")

    def log_message(self, *args):
        pass


def run_health_server():
    port = int(os.getenv("PORT", 10000))
    server = HTTPServer(("0.0.0.0", port), HealthCheckHandler)
    server.serve_forever()


# ==========================================
# DISCORD ALERT SYSTEM
# ==========================================

def fire_discord_alert(name, entry, sl, tp, stats, confluence):

    if not DISCORD_WEBHOOK_URL:
        return

    import requests

    payload = {
        "embeds": [{
            "title": "⚡ NEW SCALPING SETUP DETECTED",
            "description": f"**Confluences:** {confluence}",
            "color": 3066993,
            "fields": [
                {
                    "name": "Asset",
                    "value": TARGET_INDEX,
                    "inline": True
                },
                {
                    "name": "Timeframe",
                    "value": "1 Minute",
                    "inline": True
                },
                {
                    "name": "Strategy",
                    "value": name,
                    "inline": False
                },
                {
                    "name": "Entry Signal Price",
                    "value": str(entry),
                    "inline": True
                },
                {
                    "name": "Stop Loss",
                    "value": str(sl),
                    "inline": True
                },
                {
                    "name": "Take Profit (1:2 RR)",
                    "value": str(tp),
                    "inline": True
                },
                {
                    "name": "Win Rate",
                    "value": stats["win_rate"],
                    "inline": True
                },
                {
                    "name": "Profit Factor",
                    "value": stats["profit_factor"],
                    "inline": True
                },
                {
                    "name": "Completed Trades",
                    "value": str(stats["total_trades"]),
                    "inline": True
                }
            ],
            "footer": {
                "text": "Joey Multi-Strategy Engine | 1:2 Risk Reward"
            },
            "timestamp": pd.Timestamp.now().isoformat()
        }]
    }

    try:
        response = requests.post(
            DISCORD_WEBHOOK_URL,
            json=payload,
            timeout=10
        )
        response.raise_for_status()

    except Exception as e:
        print(f"Discord warning: {e}", flush=True)


# ==========================================
# TECHNICAL INDICATORS
# ==========================================

def calculate_indicators(df):

    df = df.copy()

    for column in ["open", "high", "low", "close"]:
        df[column] = pd.to_numeric(df[column], errors="coerce")

    df["ema_9"] = df["close"].ewm(
        span=9, adjust=False
    ).mean()

    df["ema_21"] = df["close"].ewm(
        span=21, adjust=False
    ).mean()

    df["ema_50"] = df["close"].ewm(
        span=50, adjust=False
    ).mean()

    # Bollinger Bands

    df["bb_mid"] = df["close"].rolling(20).mean()

    df["bb_std"] = df["close"].rolling(20).std()

    df["bb_upper"] = df["bb_mid"] + (2 * df["bb_std"])

    df["bb_lower"] = df["bb_mid"] - (2 * df["bb_std"])

    # RSI

    delta = df["close"].diff()

    gain = delta.clip(lower=0).rolling(14).mean()

    loss = (-delta.clip(upper=0)).rolling(14).mean()

    rs = gain / loss.replace(0, np.nan)

    df["rsi"] = 100 - (100 / (1 + rs))

    # MACD

    ema12 = df["close"].ewm(
        span=12, adjust=False
    ).mean()

    ema26 = df["close"].ewm(
        span=26, adjust=False
    ).mean()

    df["macd_line"] = ema12 - ema26

    df["macd_signal"] = df["macd_line"].ewm(
        span=9, adjust=False
    ).mean()

    return df


# ==========================================
# FOUR-STRATEGY BRAIN MATRIX
# ==========================================

def run_strategy_matrix(df):

    if len(df) < 60:
        return

    df = calculate_indicators(df)

    last_candle = df.iloc[-2]
    prev_candle = df.iloc[-3]
    current_price = float(df.iloc[-1]["close"])

    if pd.isna(last_candle["bb_lower"]):
        return

    print(
        f"📊 Screening {TARGET_INDEX} | "
        f"Quote: {current_price}",
        flush=True
    )

    # Update existing strategy positions

    for name in strategy_ledgers:
        update_backtest_ledger(name, current_price)

    # ======================================
    # STRATEGY 1: MEAN-REVERSION FADING
    # ======================================

    is_strat_1 = (
        last_candle["close"] <= last_candle["bb_lower"]
        and last_candle["rsi"] < 35
        and current_price > last_candle["ema_50"]
    )

    # ======================================
    # STRATEGY 2: TREND-FOLLOWING PULLBACK
    # ======================================

    is_strat_2 = (
        last_candle["ema_9"] > last_candle["ema_21"]
        and last_candle["macd_line"] > last_candle["macd_signal"]
        and last_candle["low"] <= last_candle["ema_9"]
        and last_candle["close"] > last_candle["ema_9"]
    )

    # ======================================
    # STRATEGY 3: SMC FAIR VALUE GAP RETEST
    # ======================================

    c1 = df.iloc[-4]
    c3 = df.iloc[-2]

    has_fvg = c3["low"] > c1["high"]

    is_strat_3 = (
        has_fvg
        and current_price <= c3["low"]
        and current_price >= c1["high"]
    )

    # ======================================
    # STRATEGY 4: MOMENTUM SWEEP BREAKOUT
    # ======================================

    local_range = df.iloc[-14:-2]

    range_low = local_range["low"].min()

    is_strat_4 = (
        last_candle["low"] < range_low
        and last_candle["close"] > last_candle["open"]
    )

    # ======================================
    # SELECT MATCHED STRATEGY
    # ======================================

    matched = None

    if is_strat_1:
        matched = (
            "Mean-Reversion Fading",
            "Bollinger lower-band pierce + RSI below 35 "
            "+ EMA50 macro filter."
        )

    elif is_strat_2:
        matched = (
            "Trend-Following Pullback",
            "EMA9 above EMA21 + bullish MACD "
            "+ EMA9 pullback and close confirmation."
        )

    elif is_strat_3:
        matched = (
            "SMC FVG Retest",
            "Bullish three-candle Fair Value Gap "
            "+ price returning inside the gap."
        )

    elif is_strat_4:
        matched = (
            "Momentum Sweep Breakout",
            "Previous range-low liquidity sweep "
            "+ bullish candle close."
        )

    if matched is None:
        print("⏳ No strategy matched.", flush=True)
        return

    strategy_name, confluence = matched

    # ======================================
    # ENTRY, STOP LOSS AND TAKE PROFIT
    # ======================================

    entry = round(current_price, 4)

    recent_window = df.iloc[-11:-1]

    swing_low = float(recent_window["low"].min())

    stop_loss = round(swing_low * 0.999, 4)

    if stop_loss >= entry:
        stop_loss = round(entry - (entry * 0.005), 4)

    risk = entry - stop_loss

    if risk <= 0:
        return

    take_profit = round(entry + (risk * 2), 4)

    # ======================================
    # PERFORMANCE TRACKING
    # ======================================

    ledger = strategy_ledgers[strategy_name]

    if ledger["in_position"]:
        print(
            f"⏳ {strategy_name} already tracking an open setup.",
            flush=True
        )
        return

    stats = update_backtest_ledger(
        strategy_name,
        entry,
        trigger_buy=True,
        sl=stop_loss,
        tp=take_profit
    )

    # ======================================
    # SIGNAL OUTPUT
    # ======================================

    print("\n" + "=" * 45, flush=True)
    print("🔥 NEW BUY SETUP DETECTED", flush=True)
    print(f"Strategy: {strategy_name}", flush=True)
    print(f"Entry: {entry}", flush=True)
    print(f"Stop Loss: {stop_loss}", flush=True)
    print(f"Take Profit: {take_profit}", flush=True)
    print(f"Risk Reward: 1:2", flush=True)
    print(f"Confluences: {confluence}", flush=True)
    print(f"Win Rate: {stats['win_rate']}", flush=True)
    print(f"Profit Factor: {stats['profit_factor']}", flush=True)
    print("=" * 45 + "\n", flush=True)

    fire_discord_alert(
        strategy_name,
        entry,
        stop_loss,
        take_profit,
        stats,
        confluence
    )


# ==========================================
# DERIV WEBSOCKET CONNECTION
# ==========================================

URIS = [
    "wss://api.derivws.com/trading/v1/options/ws/public",
    "wss://ws.derivws.com/websockets/v3?app_id=35854",
]

last_epoch = None


async def start_deriv_pipeline():

    global last_epoch

    query = {
        "ticks_history": TARGET_INDEX,
        "adjust_start_time": 1,
        "count": HISTORY_COUNT,
        "end": "latest",
        "style": "candles",
        "granularity": TIMEFRAME_SECS
    }

    for uri in URIS:

        print(f"🔄 Connecting to {uri}", flush=True)

        try:

            async with websockets.connect(
                uri,
                open_timeout=20,
                ping_interval=20,
                ping_timeout=20
            ) as ws:

                print("✅ DERIV CONNECTION SUCCESSFUL", flush=True)

                while True:

                    await ws.send(json.dumps(query))

                    raw_data = await asyncio.wait_for(
                        ws.recv(),
                        timeout=15
                    )

                    data = json.loads(raw_data)

                    if "error" in data:

                        print(
                            f"❌ DERIV API ERROR: {data['error']}",
                            flush=True
                        )

                    elif "candles" in data:

                        df = pd.DataFrame(data["candles"])

                        if len(df) >= 60:

                            completed_epoch = int(
                                df.iloc[-2]["epoch"]
                            )

                            if completed_epoch != last_epoch:

                                last_epoch = completed_epoch

                                run_strategy_matrix(df)

                    await asyncio.sleep(10)

        except Exception as e:

            print(
                f"❌ CONNECTION ERROR: {type(e).__name__}: {e!r}",
                flush=True
            )

            print("🔄 Trying next connection...", flush=True)


# ==========================================
# MAIN ENGINE
# ==========================================

if __name__ == "__main__":

    threading.Thread(
        target=run_health_server,
        daemon=True
    ).start()

    print("=" * 45, flush=True)
    print("JOEY MULTI-STRATEGY ENGINE", flush=True)
    print("ASSET: VOLATILITY 75", flush=True)
    print("TIMEFRAME: 1 MINUTE", flush=True)
    print("STRATEGIES: 4", flush=True)
    print("RISK REWARD: 1:2", flush=True)
    print("=" * 45, flush=True)

    while True:

        try:
            asyncio.run(start_deriv_pipeline())

        except Exception as e:

            print(
                f"❌ MAIN LOOP ERROR: {type(e).__name__}: {e!r}",
                flush=True
            )

        print("🔄 Reconnecting in 5 seconds...", flush=True)

        time.sleep(5)
