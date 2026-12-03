import asyncio, json, time, websockets

URLS = [
    "wss://api.derivws.com/trading/v1/options/ws/public",
    "wss://ws.derivws.com/websockets/v3?app_id=1089",
]

async def try_url(url):
    t = time.time()
    try:
        async with websockets.connect(url, open_timeout=15) as ws:
            await ws.send(json.dumps({"ticks": "R_50", "subscribe": 1}))
            print("✅", url, "->", await asyncio.wait_for(ws.recv(), 10))
    except Exception as e:
        print("❌", url, type(e).__name__, repr(e), f"after {time.time()-t:.1f}s")

async def main():
    for u in URLS:
        await try_url(u)

asyncio.run(main())
