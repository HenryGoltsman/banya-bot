import asyncio
import os
from aiohttp import web
from bot import main as bot_main

async def health(request):
    return web.json_response({"status": "ok"})

async def start_web():
    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/health", health)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("PORT", "8000"))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()

async def run():
    await start_web()
    await bot_main()

if __name__ == "__main__":
    asyncio.run(run())
