"""Standalone entrypoint for StreamWebBot + Netflix-style Web App Server."""

from __future__ import annotations

import asyncio
import logging
import sys

from aiohttp import web
from pyrogram import Client, idle
from pyrogram.enums import ParseMode
from pyrogram.types import BotCommand, BotCommandScopeChat, BotCommandScopeDefault, InlineKeyboardButton, InlineKeyboardMarkup

from bot.handlers import register_handlers
from config import load_config
from core.database import Database
from core.embed_monitor import embed_monitor_loop
from core.premium import format_expiry_ist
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


async def premium_expiry_reminder_loop(bot: Client, config, db: Database) -> None:
    """Send a 1-time renewal reminder to premium users expiring within 24 hours."""
    await asyncio.sleep(45)
    while True:
        try:
            expiring = await db.get_expiring_premium_users(window_seconds=86400)
            for user_doc in expiring:
                uid = user_doc.get("user_id")
                until_ts = float(user_doc.get("premium_until") or 0)
                if not uid or not until_ts:
                    continue
                until_txt = format_expiry_ist(until_ts)
                kb = InlineKeyboardMarkup([
                    [InlineKeyboardButton("👑 Renew Premium (Ad-Free)", callback_data="prem:open")],
                ])
                try:
                    await bot.send_message(
                        chat_id=int(uid),
                        text=(
                            f"⏰ <b>Premium Expiring Soon!</b>\n\n"
                            f"Your <b>{config.app_brand_name} Premium</b> plan expires on:\n"
                            f"📅 <b>{until_txt}</b>\n\n"
                            f"Renew now starting at <b>{config.premium_price_stars}⭐ Stars</b> or <b>₹{config.premium_price_inr}</b> to keep 100% ad-free streaming! 🍿"
                        ),
                        reply_markup=kb,
                        parse_mode=ParseMode.HTML,
                    )
                    await db.mark_expiry_reminded(int(uid), until_ts)
                    logger.info("Sent 24h premium expiry reminder to user %s", uid)
                except Exception as exc:
                    logger.debug("Expiry reminder send failed for %s: %s", uid, exc)
                    await db.mark_expiry_reminded(int(uid), until_ts)
                await asyncio.sleep(0.2)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("premium_expiry_reminder_loop error: %s", exc)
        await asyncio.sleep(3600)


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
    web_app = create_web_app(config, tmdb, db=db)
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
    web_app["bot_username"] = me.username or ""
    logger.info("Telegram Bot started: @%s (%s)", me.username, me.first_name)

    # Register bot commands in Telegram menu (public + admin-only)
    public_commands = [
        BotCommand("start", "Start bot & open StreamFlix"),
        BotCommand("search", "Search movies & web series"),
        BotCommand("premium", "Go Ad-Free (1m / 3m / 6m Plans)"),
        BotCommand("status", "Check your plan & expiry status"),
        BotCommand("help", "How to use this bot"),
    ]
    admin_commands = public_commands + [
        BotCommand("admin", "Open admin control panel"),
        BotCommand("stats", "Bot & cache statistics"),
        BotCommand("broadcast", "Reply to message to broadcast"),
        BotCommand("embed", "Check active embed URL status"),
        BotCommand("setembed", "Update embed base URL live"),
        BotCommand("setforce", "Update force-sub channel live"),
        BotCommand("setadtimer", "Player ad timer: /setadtimer <1st_min> <repeat_min>"),
        BotCommand("setplan", "Customize plan: /setplan <1m|3m|6m> <inr> <stars> <usd>"),
        BotCommand("grantprem", "Grant premium: /grantprem <id> [days]"),
        BotCommand("revokeprem", "Revoke premium: /revokeprem <id>"),
    ]
    try:
        await bot.set_bot_commands(public_commands, scope=BotCommandScopeDefault())
        for admin_id in config.admins:
            try:
                await bot.set_bot_commands(admin_commands, scope=BotCommandScopeChat(chat_id=int(admin_id)))
            except Exception as exc:
                logger.debug("Could not set admin commands for %s: %s", admin_id, exc)
        logger.info("Registered Telegram bot commands (public: %d, admin: %d)", len(public_commands), len(admin_commands))
    except Exception as exc:
        logger.warning("Failed to register bot commands: %s", exc)

    if not config.is_https_webapp:
        logger.warning(
            "WEB_APP_URL is %s (not HTTPS). Telegram Mini App WebAppInfo buttons require an HTTPS URL. "
            "Set WEB_APP_URL to your deployed HTTPS domain (e.g. Koyeb/Render/Cloudflare Tunnel) for native Mini App mode.",
            config.web_app_url,
        )

    monitor_task = asyncio.create_task(embed_monitor_loop(bot, config, db, tmdb))
    reminder_task = asyncio.create_task(premium_expiry_reminder_loop(bot, config, db))

    try:
        await idle()
    finally:
        logger.info("Shutting down StreamWebBot...")
        for t in (monitor_task, reminder_task):
            t.cancel()
            try:
                await t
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
