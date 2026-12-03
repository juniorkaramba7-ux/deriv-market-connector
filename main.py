import os
import time
import json
import asyncio
import websockets
import pandas as pd
from http.server import BaseHTTPRequestHandler, HTTPServer
import threading

# Secure Environment Configuration
DERIV_TOKEN = os.getenv("DERIV_TOKEN")
DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL")
TARGET_INDEX = "R_75"  
TIMEFRAME_SECS = 60     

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
def fire_discord_alert(strategy_name, entry, sl, tp):
    if not DISCORD_WEBHOOK_URL:
        return
    import requests
    payload = {
        "content": f"⚡ **NEW SCALPING SETUP DETECTED** ⚡\n"
                   f"📈 **Asset:** Volatility 75 Index\n"
                   f"🧠 **Strategy:** {strategy_name}\n"
                   f"───────────────────\n"
                   f"🚀 **Entry Buy Limit:** {entry}\n"
                   f"🛑 **Stop Loss:** {sl}\n"
                   f"🎯 **Target Profit (1:2 RR):** {tp}\n"
                   f"───────────────────\n"
                   f"⏰ System running active scan loop."
    }
    try:
        requests.post(DISCORD_WEBHOOK_URL, json=payload)
    except Exception as e:
        print(f"Alert relay warning: {e}", flush=True)

# ==========================================
# 🧠 TRADING STRATEGY BRAIN MATRIX
# ==========================================
def run_strategy_matrix(df):
    if len(df) < 5:
        return

    last_candle = df.iloc[-2]
    prev_candle = df.iloc[-3]
    current_price = df.iloc[-1]['close']

    print(f"📊 Tracking Live Chart | V75 Quote: {current_price} | Screening 3 Strategies...", flush=True)

    # Calculate Body sizes
    last_body = abs(last_candle['close'] - last_candle['open'])
    prev_body = abs(prev_candle['close'] - prev_candle['open'])

    triggered = False
    strategy_name = ""

    # Strategy 1: Momentum Breakout
    is_strat_1 = (last_candle['close'] > last_candle['open']) and (prev_candle['close'] > prev_candle['open']) and (last_candle['close'] > prev_candle['high'])
    
    # Strategy 2: Mean Reversion Pullback
    is_strat_2 = (prev_candle['close'] < prev_candle['open']) and (last_candle['close'] > last_candle['open']) and (last_candle['close'] > prev_candle['close'])
    
    # Strategy 3: Volume Body Expansion
    is_strat_3 = (last_candle['close'] > last_candle['open']) and (last_body > (prev_body * 2))

    if is_strat_1:
        triggered = True
        strategy_name = "Momentum Breakout Trend"
    elif is_strat_2:
        triggered = True
        strategy_name = "Mean Reversion Pullback"
    elif is_strat_3:
        triggered = True
        strategy_name = "Volume Expansion Spike"

    if triggered:
        entry_price = round(current_price, 4)
        stop_loss_distance = abs(entry_price - last_candle['low'])
        stop_loss = round(entry_price - stop_loss_distance, 4)
        take_profit = round(entry_price + (stop_loss_distance * 2), 4)

        print(f"🔥 MATCHED: {strategy_name} | Entry: {entry_price}", flush=True)
        fire_discord_alert(strategy_name, entry_price, stop_loss, take_profit)

# ==========================================
# 📡 LIVE WEBSOCKET DATA PIPELINE
# ==========================================
async def start_deriv_pipeline():
    """Establishes full direct connection to Deriv WebSocket streaming networks."""
        uri = "wss://ws.derivws.com/websockets/v3?app_id=35854"

    print("🔄 Attempting handshake with Deriv WebSocket servers...", flush=True)
    
    async with websockets.connect(uri) as websocket:
        # Authenticate session
        await websocket.send(json.dumps({"authorize": DERIV_TOKEN}))
        auth_response = await websocket.recv()
        auth_data = json.loads(auth_response)
        
        if "error" in auth_data:
            print(f"❌ Authentication Failed: {auth_data['error']['message']}", flush=True)
            return
            
        print(f"✅ Securely connected! Account: {auth_data['authorize']['email']}", flush=True)

        query = {"ticks_history": TARGET_INDEX, "adjust_start_time": 1, "count": 50, "end": "latest", "style": "candles", "granularity": TIMEFRAME_SECS}

        while True:
            try:
                await websocket.send(json.dumps(query))
                msg = await websocket.recv()
                msg_data = json.loads(msg)
                if "candles" in msg_data:
                    run_strategy_matrix(pd.DataFrame(msg_data["candles"]))
            except Exception as e:
                pass
            await asyncio.sleep(10)

if __name__ == "__main__":
    web_thread = threading.Thread(target=run_health_server, daemon=True)
    web_thread.start()
    while True:
        try:
            asyncio.run(start_deriv_pipeline())
        except Exception as main_err:
            time.sleep(5)
