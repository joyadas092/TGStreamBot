"""Standalone entrypoint for StreamWebBot + Netflix-style Web App Server."""

from __future__ import annotations

import asyncio
import logging
import sys

from aiohttp import web
from pyrogram import Client, idle

from bot.handlers import register_handlers
from config import load_config
from core.database import Database
from core.embed_monitor import embed_monitor_loop
from core.tmdb import TMDBClient
from web.server import create_web_app

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logging.getLogger("pyrogram").setLevel(logging.WARNING)
logging.getLogger("aiohttp.access").setLevel(logging.WARNING)

logger = logging.getLogger("StreamWebBot")


async def run() -> None:
    config = load_config()
    db = Database(uri=config.database_uri, db_name=config.database_name)
    tmdb = TMDBClient(api_key=config.tmdb_api_key, embed_base_url=config.embed_base_url)

    await db.connect()

    # Load runtime embed_base_url override from MongoDB (if set via /setembed)
    saved_embed = await db.get_setting("embed_base_url")
    if isinstance(saved_embed, str) and saved_embed.strip().startswith(("http://", "https://")):
        tmdb.embed_base_url = saved_embed.strip().rstrip("/")
        logger.info("Loaded runtime embed_base_url from DB: %s", tmdb.embed_base_url)

    # Start aiohttp Web App Server
    web_app = create_web_app(config, tmdb)
    runner = web.AppRunner(web_app)
    await runner.setup()
    site = web.TCPSite(runner, config.host, config.port)
    await site.start()
    logger.info("Netflix-style Web App listening on http://%s:%s (public URL: %s)", config.host, config.port, config.web_app_url)

    # Start Telegram Bot (Kurigram / Pyrogram)
    bot = Client(
        name="streamweb_bot",
        api_id=config.api_id,
        api_hash=config.api_hash,
        bot_token=config.bot_token,
        in_memory=True,
    )
    register_handlers(bot, config, db, tmdb)

    await bot.start()
    me = await bot.get_me()
    bot.me = me
    logger.info("Telegram Bot started: @%s (%s)", me.username, me.first_name)

    if not config.is_https_webapp:
        logger.warning(
            "WEB_APP_URL is %s (not HTTPS). Telegram Mini App WebAppInfo buttons require an HTTPS URL. "
            "Set WEB_APP_URL to your deployed HTTPS domain (e.g. Koyeb/Render/Cloudflare Tunnel) for native Mini App mode.",
            config.web_app_url,
        )

    monitor_task = asyncio.create_task(embed_monitor_loop(bot, config, db, tmdb))

    try:
        await idle()
    finally:
        logger.info("Shutting down StreamWebBot...")
        monitor_task.cancel()
        try:
            await monitor_task
        except asyncio.CancelledError:
            pass
        try:
            await bot.stop()
        except Exception:
            pass
        await runner.cleanup()
        await db.close()


if __name__ == "__main__":
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        logger.info("Stopped by user.")
