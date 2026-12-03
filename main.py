import os
import time
import json
import asyncio
import websockets
import pandas as pd
import numpy as np
from http.server import BaseHTTPRequestHandler, HTTPServer
import threading

# Secure Environment Configuration
DERIV_TOKEN = os.getenv("DERIV_TOKEN")
DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL")
TARGET_INDEX = "R_75"  
TIMEFRAME_SECS = 300     # 5-MINUTE (5M) TIMEFRAME

# ==========================================
# 📊 EMBEDDED STRATEGY PERFORMANCE LEDGERS
# ==========================================
strategy_ledgers = {
    "Mean-Reversion Fading": {"in_position": False, "buy_price": 0.0, "stop_loss": 0.0, "take_profit": 0.0, "trades": []},
    "Trend-Following Pullback": {"in_position": False, "buy_price": 0.0, "stop_loss": 0.0, "take_profit": 0.0, "trades": []},
    "SMC FVG Retest": {"in_position": False, "buy_price": 0.0, "stop_loss": 0.0, "take_profit": 0.0, "trades": []},
    "Momentum Sweep Breakout": {"in_position": False, "buy_price": 0.0, "stop_loss": 0.0, "take_profit": 0.0, "trades": []}
}

def update_backtest_ledger(strategy_name, current_price, trigger_buy=False, sl=0.0, tp=0.0):
    ledger = strategy_ledgers[strategy_name]
    
    if ledger["in_position"]:
        if current_price <= ledger["stop_loss"]:
            pnl = ledger["stop_loss"] - ledger["buy_price"]
            ledger["trades"].append(pnl)
            ledger["in_position"] = False
        elif current_price >= ledger["take_profit"]:
            pnl = ledger["take_profit"] - ledger["buy_price"]
            ledger["trades"].append(pnl)
            ledger["in_position"] = False

    if trigger_buy and not ledger["in_position"]:
        ledger["buy_price"] = current_price
        ledger["stop_loss"] = sl
        ledger["take_profit"] = tp
        ledger["in_position"] = True

    total_trades = len(ledger["trades"])
    if total_trades == 0:
        return {"win_rate": "0.0%", "profit_factor": "0.00", "total_trades": 0}

    wins = [t for t in ledger["trades"] if t > 0]
    losses = [t for t in ledger["trades"] if t <= 0]
    
    win_rate = f"{round((len(wins) / total_trades) * 100, 1)}%"
    gross_profit = sum(wins)
    gross_loss = abs(sum(losses))
    profit_factor = f"{round(gross_profit / gross_loss, 2)}" if gross_loss > 0 else f"{round(gross_profit, 2) if gross_profit > 0 else '1.00'}"

    return {"win_rate": win_rate, "profit_factor": profit_factor, "total_trades": total_trades}

# ==========================================
# 🌐 WEB SERVER HANDSHAKE FOR RENDER FREE TIER
# ==========================================
class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-type", "text/plain")
        self.end_headers()
        self.wfile.write(b"Multi-Strategy Engine Active.")

def run_health_server():
    port = int(os.getenv("PORT", 10000))
    server = HTTPServer(("0.0.0.0", port), HealthCheckHandler)
    server.serve_forever()

# ==========================================
# 📡 DISCORD NOTIFICATION SENDER
# ==========================================
def fire_discord_alert(strategy_name, entry, sl, tp, stats, confluence_text):
    if not DISCORD_WEBHOOK_URL:
        return
    import requests
    
    payload = {
        "embeds": [{
            "title": "⚡ 5M SCALPING SETUP DETECTED ⚡",
            "description": f"⚙️ **Confluences:** {confluence_text}",
            "color": 3066993,
            "fields": [
                {"name": "📈 Asset", "value": f"`{TARGET_INDEX}`", "inline": True},
                {"name": "🧠 Strategy Pattern", "value": f"**{strategy_name}**", "inline": True},
                {"name": "🚀 Entry Buy Limit", "value": f"**{entry}**", "inline": False},
                {"name": "🛑 Stop Loss (Swing Low)", "value": f"`{sl}`", "inline": True},
                {"name": "🎯 Target Profit (1:2 RR)", "value": f"`{tp}`", "inline": True},
                {"name": f"📊 {strategy_name} Win Rate", "value": f"`{stats['win_rate']}`", "inline": False},
                {"name": f"⚖️ {strategy_name} Profit Factor", "value": f"`{stats['profit_factor']}`", "inline": True},
                {"name": "🔢 Total Trades Sampled", "value": f"`{stats['total_trades']}`", "inline": True}
            ],
            "footer": {"text": "Render 5m Matrix Engine • Structural Swing Protection Active"},
            "timestamp": pd.Timestamp.now().isoformat()
        }]
    }
    try:
        requests.post(DISCORD_WEBHOOK_URL, json=payload)
    except Exception as e:
        print(f"Alert relay warning: {e}", flush=True)

# ==========================================
# ⚙️ LIGHTWEIGHT TECHNICAL INDICATORS
# ==========================================
def calculate_indicators(df):
    df['ema_9'] = df['close'].ewm(span=9, adjust=False).mean()
    df['ema_21'] = df['close'].ewm(span=21, adjust=False).mean()
    df['ema_50'] = df['close'].ewm(span=50, adjust=False).mean()
    
    df['bb_mid'] = df['close'].rolling(window=20).mean()
    df['bb_std'] = df['close'].rolling(window=20).std()
    df['bb_upper'] = df['bb_mid'] + (df['bb_std'] * 2)
    df['bb_lower'] = df['bb_mid'] - (df['bb_std'] * 2)
    
    delta = df['close'].diff()
    gain = (delta.where(delta > 0, 0)).rolling(window=14).mean()
    loss = (-delta.where(delta < 0, 0)).rolling(window=14).mean()
    rs = gain / loss
    df['rsi'] = 100 - (100 / (1 + rs))
    
    df['ema_12'] = df['close'].ewm(span=12, adjust=False).mean()
    df['ema_26'] = df['close'].ewm(span=26, adjust=False).mean()
    df['macd_line'] = df['ema_12'] - df['ema_26']
    df['macd_signal'] = df['macd_line'].ewm(span=9, adjust=False).mean()
    
    return df

# ==========================================
# 🧠 TRADING STRATEGY BRAIN MATRIX
# ==========================================
def run_strategy_matrix(df, is_historical=False):
    if len(df) < 30:
        return

    c_idx = -1
    l_idx = -2
    
    current_price = float(df.iloc[c_idx]['close'])
    last_candle = df.iloc[l_idx]

    for name in strategy_ledgers.keys():
        update_backtest_ledger(name, current_price, trigger_buy=False)

    if not is_historical:
        print(f"📊 Screening 5M Charts | Quote: {current_price}", flush=True)

    last_body = abs(last_candle['close'] - last_candle['open'])
    prev_candle = df.iloc[-3]
    prev_body = abs(prev_candle['close'] - prev_candle['open'])

    # Strategy 1: Mean-Reversion Fading
    is_strat_1 = (last_candle['close'] <= last_candle['bb_lower']) and \
                 (last_candle['rsi'] < 35) and \
                 (current_price > last_candle['ema_50'])
                 
    # Strategy 2: Trend-Following Pullbacks
    is_strat_2 = (last_candle['ema_9'] > last_candle['ema_21']) and \
                 (last_candle['macd_line'] > last_candle['macd_signal']) and \
                 (last_candle['low'] <= last_candle['ema_9']) and \
                 (last_candle['close'] > last_candle['ema_9'])

    # Strategy 3: SMC FVG Retests
    c_1 = df.iloc[-4]
    c_3 = df.iloc[-2]
    has_fvg = c_3['low'] > c_1['high']
    is_strat_3 = has_fvg and (current_price <= c_3['low']) and (current_price >= c_1['high'])

    # Strategy 4: Momentum Breakouts & Sweeps
    local_range = df.iloc[-14:-2]
    range_low = local_range['low'].min()
    is_strat_4 = (last_candle['low'] < range_low) and (last_candle['close'] > last_candle['open'])

    triggered = False
    strategy_name = ""
    confluence_text = ""

    if is_strat_1:
        triggered = True
        strategy_name = "Mean-Reversion Fading"
        confluence_text = "Lower Bollinger Band pierce + RSI Oversold condition + Upper 50 EMA Macro Filter."
    elif is_strat_2:
        triggered = True
        strategy_name = "Trend-Following Pullback"
        confluence_text = "Bullish EMA Ribbon extension (9/21 EMA) + Positive MACD alignment + Structural Pullback touch."
    elif is_strat_3:
        triggered = True
        strategy_name = "SMC FVG Retest"
        confluence_text = "Fair Value Gap imbalance boundary validation + Institutional Order Block sweep test."
    elif is_strat_4:
        triggered = True
        strategy_name = "Momentum Sweep Breakout"
        confluence_text = "Structural Range low liquidity pool sweep + Bullish impulse expansion confirmation."

    if triggered:
        entry_price = round(current_price, 4)
        recent_window = df.iloc[-11:-1]
        swing_low = float(recent_window['low'].min())
        stop_loss = round(swing_low * 0.999, 4)
        
        if stop_loss >= entry_price:
            stop_loss = round(entry_price - (entry_price * 0.005), 4)

        stop_loss_distance = entry_price - stop_loss
        take_profit = round(entry_price + (stop_loss_distance * 2), 4)

        metrics = update_backtest_ledger(strategy_name, entry_price, trigger_buy=True, sl=stop_loss, tp=take_profit)

        if not is_historical:
            print(f"🔥 MATCHED: {strategy_name} | Entry: {entry_price}", flush=True)
            fire_discord_alert(strategy_name, entry_price, stop_loss, take_profit, metrics, confluence_text)

# ==========================================
# 📡 LIVE WEBSOCKET DATA PIPELINE
# ==========================================
URIS = [
    "wss://://derivws.com",
    "wss://://derivws.com",
]
last_epoch = None

async def start_deriv_pipeline():
    global last_epoch
    
    historical_query = {
        "ticks_history": TARGET_INDEX, 
        "adjust_start_time": 1, 
        "count": 2000,
        "end": "latest", 
        "style": "candles", 
        "granularity": TIMEFRAME_SECS
    }
                        
    live_stream_query = {
        "ticks_history": TARGET_INDEX, 
        "adjust_start_time": 1, 
        "count": 50,
        "end": "latest", 
        "style": "candles", 
        "granularity": TIMEFRAME_SECS
    }
                         
        for uri in URIS:
            print(f"🔄 Connecting to {uri}", flush=True)
            try:
