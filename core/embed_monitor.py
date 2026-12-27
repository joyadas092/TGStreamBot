"""Background monitor for the configured EMBED_BASE_URL.

Periodically checks whether the configured embed URL:
- Redirects to a different domain/host (URL changed)
- Becomes unreachable / returns HTTP 4xx/5xx errors
- Recovers back to healthy status

Sends deduplicated Telegram alerts to all configured ADMINS with a 1-tap
inline button to update the live embed URL in MongoDB when a redirect is detected.
"""

from __future__ import annotations

import asyncio
import html
import logging
from typing import Any
from urllib.parse import urljoin, urlparse

import aiohttp
from pyrogram import Client
from pyrogram.enums import ParseMode
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from config import Config
from .database import Database
from .tmdb import create_http_session

logger = logging.getLogger(__name__)

# Short token -> suggested new base URL (for 1-tap Telegram callback buttons)
_SUGGESTED_URL_CACHE: dict[str, str] = {}
# (base_url, imdb_id) -> (available: bool | None, expires_at: float)
_AVAILABILITY_CACHE: dict[tuple[str, str], tuple[bool | None, float]] = {}

_last_status_key: str | None = None


def get_suggested_url(token: str) -> str | None:
    return _SUGGESTED_URL_CACHE.get(token)


async def check_embed_available(base_url: str, imdb_id: str | None) -> bool | None:
    """Return True if playable (2xx/3xx), False if definitely missing (404/410),
    or None if unknown/timeout/blocked. Cached in memory to avoid extra load.
    """
    import time

    clean_id = (imdb_id or "").strip()
    if not clean_id or not clean_id.startswith("tt"):
        return False
    clean_base = base_url.rstrip("/")
    key = (clean_base, clean_id)
    now = time.time()
    cached = _AVAILABILITY_CACHE.get(key)
    if cached and now < cached[1]:
        return cached[0]

    url = f"{clean_base}/{clean_id}"
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        )
    }
    result: bool | None = None
    try:
        async with create_http_session(timeout=aiohttp.ClientTimeout(total=5)) as session:
            async with session.get(url, headers=headers, allow_redirects=True) as resp:
                if 200 <= resp.status < 400:
                    result = True
                elif resp.status in (404, 410):
                    result = False
                else:
                    result = None
    except Exception:
        result = None

    # Cache 404 for 30m (so newly uploaded titles appear quickly), 200 for 2h, unknown for 2m
    ttl = 7200 if result is True else (1800 if result is False else 120)
    if len(_AVAILABILITY_CACHE) > 2000:
        stale = [k for k, (_, exp) in _AVAILABILITY_CACHE.items() if now >= exp]
        for k in stale:
            _AVAILABILITY_CACHE.pop(k, None)
    _AVAILABILITY_CACHE[key] = (result, now + ttl)
    return result


def reset_monitor_state() -> None:
    global _last_status_key
    _last_status_key = None


def _normalize_origin(url: str) -> str:
    parsed = urlparse(url.strip())
    if not parsed.scheme or not parsed.netloc:
        return ""
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}".rstrip("/")


def _extract_base_from_location(current_url: str, location: str) -> str:
    resolved = urljoin(current_url, location.strip())
    return _normalize_origin(resolved)


async def check_embed_url(base_url: str, test_imdb_id: str = "tt33044571") -> dict[str, Any]:
    """Probe the embed base URL without following cross-domain redirects."""
    clean_base = base_url.rstrip("/")
    origin = _normalize_origin(clean_base)
    probe_url = f"{clean_base}/{test_imdb_id}" if test_imdb_id else f"{clean_base}/"

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        )
    }

    timeout = aiohttp.ClientTimeout(total=12)
    try:
        async with create_http_session(timeout=timeout) as session:
            async with session.get(probe_url, headers=headers, allow_redirects=False) as resp:
                status = resp.status
                location = resp.headers.get("Location", "")

                # Redirect check
                if status in (301, 302, 303, 307, 308) and location:
                    new_origin = _extract_base_from_location(probe_url, location)
                    if new_origin and origin and new_origin != origin:
                        return {
                            "state": "redirected",
                            "status": status,
                            "current_base": clean_base,
                            "new_base": new_origin,
                            "location": urljoin(probe_url, location),
                            "message": f"Redirected ({status}) to {new_origin}",
                        }
                    # Same-origin redirect (e.g. http -> https or trailing slash)
                    return {
                        "state": "ok",
                        "status": status,
                        "current_base": clean_base,
                        "new_base": None,
                        "message": f"Online (same-host redirect {status})",
                    }

                if 200 <= status < 400:
                    return {
                        "state": "ok",
                        "status": status,
                        "current_base": clean_base,
                        "new_base": None,
                        "message": f"Online (HTTP {status})",
                    }

                # 403/405 can sometimes come from bot protection while site is still up,
                # so report clearly as warning/down rather than silently ignoring.
                return {
                    "state": "error",
                    "status": status,
                    "current_base": clean_base,
                    "new_base": None,
                    "message": f"Returned HTTP {status}",
                }
    except asyncio.TimeoutError:
        return {
            "state": "error",
            "status": None,
            "current_base": clean_base,
            "new_base": None,
            "message": "Request timed out",
        }
    except Exception as exc:
        return {
            "state": "error",
            "status": None,
            "current_base": clean_base,
            "new_base": None,
            "message": f"Unreachable ({type(exc).__name__}: {exc})",
        }


async def _notify_admins(
    bot: Client,
    config: Config,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    if not config.admins:
        logger.warning("Embed monitor alert (no ADMINS configured): %s", text)
        return
    for admin_id in config.admins:
        try:
            await bot.send_message(
                chat_id=int(admin_id),
                text=text,
                reply_markup=reply_markup,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
        except Exception as exc:
            logger.warning("Failed to alert admin %s: %s", admin_id, exc)


async def run_single_check(
    bot: Client,
    config: Config,
    db: Database,
    tmdb: Any,
    force_notify_ok: bool = False,
) -> dict[str, Any]:
    global _last_status_key

    current_base = getattr(tmdb, "embed_base_url", config.embed_base_url)
    result = await check_embed_url(current_base, config.embed_monitor_test_id)
    state = result["state"]

    if state == "redirected":
        new_base = result["new_base"]
        status_key = f"redirect:{current_base}->{new_base}"
        if status_key != _last_status_key:
            _last_status_key = status_key
            token = f"{abs(hash(new_base)) % 1_000_000:x}"
            _SUGGESTED_URL_CACHE[token] = new_base
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton(f"✅ Update to {new_base}", callback_data=f"setembed:{token}")],
            ])
            msg = (
                "🚨 <b>Embed URL Change Detected!</b>\n\n"
                f"• <b>Old URL:</b> <code>{html.escape(current_base)}</code>\n"
                f"• <b>New URL:</b> <code>{html.escape(new_base)}</code>\n"
                f"• <b>HTTP Status:</b> {result['status']}\n\n"
                "Tap the button below to update the live Web App immediately (no redeploy needed), "
                f"or send:\n<code>/setembed {html.escape(new_base)}</code>"
            )
            await _notify_admins(bot, config, msg, reply_markup=kb)

    elif state == "error":
        status_key = f"error:{current_base}:{result.get('status') or result['message'][:40]}"
        if status_key != _last_status_key:
            _last_status_key = status_key
            msg = (
                "⚠️ <b>Embed URL Alert — Issue Detected!</b>\n\n"
                f"• <b>URL:</b> <code>{html.escape(current_base)}</code>\n"
                f"• <b>Reason:</b> {html.escape(result['message'])}\n\n"
                "If the domain changed, update it anytime with:\n"
                "<code>/setembed https://new-domain.com</code>"
            )
            await _notify_admins(bot, config, msg)

    elif state == "ok":
        prev = _last_status_key
        _last_status_key = f"ok:{current_base}"
        if force_notify_ok or (prev and (prev.startswith("error:") or prev.startswith("redirect:"))):
            msg = (
                "✅ <b>Embed URL is Back Online!</b>\n\n"
                f"• <b>URL:</b> <code>{html.escape(current_base)}</code>\n"
                f"• <b>Status:</b> {html.escape(result['message'])}"
            )
            await _notify_admins(bot, config, msg)

    return result


async def embed_monitor_loop(
    bot: Client,
    config: Config,
    db: Database,
    tmdb: Any,
) -> None:
    interval_sec = max(300, int(config.embed_check_interval_minutes) * 60)
    logger.info(
        "Embed URL monitor started (interval: %s min, test ID: %s)",
        config.embed_check_interval_minutes,
        config.embed_monitor_test_id,
    )
    # Initial delay so bot finishes starting cleanly
    await asyncio.sleep(25)
    while True:
        try:
            res = await run_single_check(bot, config, db, tmdb)
            logger.info("Embed monitor check: state=%s base=%s msg=%s", res["state"], res["current_base"], res["message"])
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Embed monitor loop error: %s", exc)
        await asyncio.sleep(interval_sec)
