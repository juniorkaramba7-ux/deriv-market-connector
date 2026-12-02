import os
import time
import json
import asyncio
import websockets
import pandas as pd

# Load access configuration securely from the environment
DERIV_TOKEN = os.getenv("DERIV_TOKEN")
TARGET_INDEX = "R_75"  # Volatility 75 Index
TIMEFRAME_SECS = 60     # M1 Scalping Candles

def analyze_scalp_setup(df):
    """Processes live structural data matrix under strict 1:2 RR parameters."""
    if len(df) < 5:
        return

    last_candle = df.iloc[-2]
    prev_candle = df.iloc[-3]
    current_price = df.iloc[-1]['close']

    # Entry Trigger: 2 consecutive green expanding momentum bars
    is_bullish_momentum = (last_candle['close'] > last_candle['open']) and (prev_candle['close'] > prev_candle['open'])
    is_breakout = last_candle['close'] > prev_candle['high']

    # Log every live check to the server terminal to confirm data stream health
    print(f"📊 Live Feed Active | Current V75 Price: {current_price} | Checking rules...", flush=True)

    if is_bullish_momentum and is_breakout:
        entry_price = round(current_price, 4)
        
        # Risk Management Math Core
        stop_loss_distance = abs(entry_price - last_candle['low'])
        stop_loss = round(entry_price - stop_loss_distance, 4)
        take_profit = round(entry_price + (stop_loss_distance * 2), 4) # Strict 1:2 RR Match

        print("\n🔥 ──────────────────────────────────────", flush=True)
        print(f"⚡ M1 SCALPING SIGNAL GENERATED!", flush=True)
        print(f"📈 Asset: Volatility 75 Index", flush=True)
        print(f"🚀 Entry Buy Limit: {entry_price}", flush=True)
        print(f"🛑 Strict Stop Loss: {stop_loss}", flush=True)
        print(f"🎯 Target Profit (1:2 RR): {take_profit}", flush=True)
        print("────────────────────────────────────── 🔥\n", flush=True)

async def start_deriv_pipeline():
    """Establishes full connection to free Deriv WebSocket streaming networks."""
    if not DERIV_TOKEN or DERIV_TOKEN == "PENDING":
        print("ℹ️ Live Status: Awaiting valid DERIV_TOKEN to initiate full authentication stream.", flush=True)
        await asyncio.sleep(30)
        return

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

        # Continuous data query processing framework
        while True:
            try:
                await websocket.send(json.dumps(history_query))
                msg = await websocket.recv()
                msg_data = json.loads(msg)
                
                if "candles" in msg_data:
                    live_df = pd.DataFrame(msg_data["candles"])
                    analyze_scalp_setup(live_df)
                    
            except Exception as e:
                print(f"⚠️ Live stream read warning: {e}", flush=True)
                
            await asyncio.sleep(10) # Refreshes every 10 seconds to catch fast tick spikes

if __name__ == "__main__":
    while True:
        try:
            asyncio.run(start_deriv_pipeline())
        except Exception as main_err:
            print(f"🔄 Connection drop handled. Restarting core thread: {main_err}", flush=True)
            time.sleep(5)
