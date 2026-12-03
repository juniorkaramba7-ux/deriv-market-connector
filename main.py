import os
import time
import json
import asyncio
import websockets
import pandas as pd
from http.server import BaseHTTPRequestHandler, HTTPServer
import threading

# Load access configuration securely from the environment
DERIV_TOKEN = os.getenv("DERIV_TOKEN")
TARGET_INDEX = "R_75"  # Volatility 75 Index
TIMEFRAME_SECS = 60     # M1 Scalping Candles

# ==========================================
# 🌐 FAKE WEB SERVER PORT BINDER (FOR RENDER FREE TIER)
# ==========================================
class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-type", "text/plain")
        self.end_headers()
        self.wfile.write(b"Bot is alive and tracking.")

def run_health_server():
    """Binds a port so Render free tier marks the app as Live."""
    port = int(os.getenv("PORT", 10000))
    server = HTTPServer(("0.0.0.0", port), HealthCheckHandler)
    print(f"🌍 Web binder listening on port {port}...", flush=True)
    server.serve_forever()

# ==========================================
# 📊 STRATEGY BRAIN CORE (STRICT 1:2 RR)
# ==========================================
def analyze_scalp_setup(df):
    if len(df) < 5:
        return

    last_candle = df.iloc[-2]
    prev_candle = df.iloc[-3]
    current_price = df.iloc[-1]['close']

    # Log check to server logs
    print(f"📊 Live Feed Active | Current V75 Price: {current_price} | Checking rules...", flush=True)

    is_bullish_momentum = (last_candle['close'] > last_candle['open']) and (prev_candle['close'] > prev_candle['open'])
    is_breakout = last_candle['close'] > prev_candle['high']

    if is_bullish_momentum and is_breakout:
        entry_price = round(current_price, 4)
        stop_loss_distance = abs(entry_price - last_candle['low'])
        stop_loss = round(entry_price - stop_loss_distance, 4)
        take_profit = round(entry_price + (stop_loss_distance * 2), 4)

        print("\n🔥 ──────────────────────────────────────", flush=True)
        print(f"⚡ M1 SCALPING SIGNAL GENERATED!", flush=True)
        print(f"🚀 Entry Buy Limit: {entry_price} | SL: {stop_loss} | TP (1:2 RR): {take_profit}", flush=True)
        print("────────────────────────────────────── 🔥\n", flush=True)

# ==========================================
# 📡 LIVE WEBSOCKET DATA PIPELINE
# ==========================================
async def start_deriv_pipeline():
    """Establishes full direct connection to Deriv WebSocket streaming networks."""
    # We remove the standby sleep checks entirely to force the system wide awake
    uri = "wss://://derivws.com"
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

        history_query = {
            "ticks_history": TARGET_INDEX,
            "adjust_start_time": 1,
            "count": 50,
            "end": "latest",
            "style": "candles",
            "granularity": TIMEFRAME_SECS
        }


        while True:
            try:
                await websocket.send(json.dumps(history_query))
                msg = await websocket.recv()
                msg_data = json.loads(msg)
                if "candles" in msg_data:
                    analyze_scalp_setup(pd.DataFrame(msg_data["candles"]))
            except Exception as e:
                print(f"⚠️ Stream read update: {e}", flush=True)
            await asyncio.sleep(10)

if __name__ == "__main__":
    # Start the fake web port binder thread
    web_thread = threading.Thread(target=run_health_server, daemon=True)
    web_thread.start()
    
    # Run market loop
    while True:
        try:
            asyncio.run(start_deriv_pipeline())
        except Exception as main_err:
            time.sleep(5)
