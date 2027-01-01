"""aiohttp web server serving the Netflix-style streaming Web App & JSON API."""

from __future__ import annotations

import logging
from pathlib import Path

from aiohttp import web

from config import Config
from core.ads_config import get_monetag_config
from core.database import Database
from core.embed_monitor import check_embed_available
from core.force_sub import _bot_api_check_member, _chat_ref_for, get_fsub_config, get_targets
from core.premium import format_usd, get_payment_config, get_premium_plans, is_paypal_configured, is_razorpay_configured
from core.tmdb import MOVIE_GENRES, TV_GENRES, TMDBClient

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"


def create_web_app(config: Config, tmdb: TMDBClient, db: Database | None = None) -> web.Application:
    app = web.Application()

    async def handle_health(_: web.Request) -> web.Response:
        return web.json_response({"ok": True, "brand": config.app_brand_name})

    async def handle_config(request: web.Request) -> web.Response:
        monetag = await get_monetag_config(db, config)
        pay_cfg = await get_payment_config(db)
        plans = await get_premium_plans(db, config, enabled_only=True)
        starter = plans[0] if plans else {
            "price_inr": config.premium_price_inr,
            "stars": config.premium_price_stars,
            "price_usd": config.premium_price_usd,
            "days": config.premium_days,
        }
        paypal_on = bool(pay_cfg.get("paypal_enabled", True)) and is_paypal_configured(config)
        rzp_on = bool(pay_cfg.get("razorpay_enabled", True)) and is_razorpay_configured(config)
        stars_on = bool(pay_cfg.get("stars_enabled", True))
        return web.json_response({
            "brand": config.app_brand_name,
            "embed_base_url": tmdb.embed_base_url,
            "bot_username": request.app.get("bot_username") or "",
            "monetag": monetag,
            "premium": {
                "enabled": bool(pay_cfg.get("enabled", True)) and bool(plans),
                "price_inr": int(starter["price_inr"]),
                "price_stars": int(starter["stars"]),
                "price_usd": float(starter["price_usd"]),
                "price_usd_str": format_usd(starter["price_usd"]),
                "days": int(starter["days"]),
                "stars_enabled": stars_on,
                "razorpay_enabled": rzp_on,
                "paypal_enabled": paypal_on,
                "plans": plans,
            },
            "movie_genres": [{"id": k, "name": v} for k, v in MOVIE_GENRES.items()],
            "tv_genres": [{"id": k, "name": v} for k, v in TV_GENRES.items()],
        })

    async def handle_home(_: web.Request) -> web.Response:
        feed = await tmdb.get_home_feed()
        return web.json_response(feed)

    async def handle_search(request: web.Request) -> web.Response:
        query = (request.query.get("q") or "").strip()
        media_filter = (request.query.get("type") or "all").strip().lower()
        if media_filter not in ("all", "movie", "tv"):
            media_filter = "all"
        try:
            page = max(1, int(request.query.get("page") or "1"))
        except ValueError:
            page = 1
        data = await tmdb.search_multi(query, page=page, media_filter=media_filter)
        return web.json_response(data)

    async def handle_details(request: web.Request) -> web.Response:
        media_type = request.match_info.get("media_type", "movie").lower()
        tmdb_id = request.match_info.get("tmdb_id", "").strip()
        if media_type not in ("movie", "tv") or not tmdb_id.isdigit():
            return web.json_response({"error": "Invalid media_type or id"}, status=400)
        details = await tmdb.get_details(media_type, tmdb_id)
        if not details:
            return web.json_response({"error": "Not found"}, status=404)
        return web.json_response(details)

    async def handle_season(request: web.Request) -> web.Response:
        tmdb_id = request.match_info.get("tmdb_id", "").strip()
        season_str = request.match_info.get("season_number", "1").strip()
        if not tmdb_id.isdigit() or not season_str.isdigit():
            return web.json_response({"error": "Invalid parameters"}, status=400)
        episodes = await tmdb.get_season_episodes(tmdb_id, int(season_str))
        return web.json_response({"episodes": episodes})

    async def handle_genre(request: web.Request) -> web.Response:
        media_type = request.match_info.get("media_type", "movie").lower()
        genre_id = request.match_info.get("genre_id", "").strip()
        if media_type not in ("movie", "tv") or not genre_id.isdigit():
            return web.json_response({"error": "Invalid parameters"}, status=400)
        try:
            page = max(1, int(request.query.get("page") or "1"))
        except ValueError:
            page = 1
        data = await tmdb.discover_by_genre(media_type, genre_id, page=page)
        return web.json_response(data)

    async def handle_imdb(request: web.Request) -> web.Response:
        imdb_id = request.match_info.get("imdb_id", "").strip()
        if not imdb_id.startswith("tt"):
            return web.json_response({"error": "Invalid IMDb ID"}, status=400)
        details = await tmdb.find_by_imdb(imdb_id)
        if not details:
            return web.json_response({"error": "Not found"}, status=404)
        return web.json_response(details)

    async def handle_fsub_check(request: web.Request) -> web.Response:
        raw_uid = (request.query.get("user_id") or "").strip()
        fsub = await get_fsub_config(db, config)
        if not fsub.get("enabled", True):
            return web.json_response({"ok": True, "missing": []})
        targets = get_targets(config, fsub.get("channels"), fsub.get("invite_urls"))
        if not targets:
            return web.json_response({"ok": True, "missing": []})

        all_links = [
            {"label": f"Join Channel {i + 1}" if len(targets) > 1 else "Join Updates Channel", "url": t["url"]}
            for i, t in enumerate(targets)
            if t.get("url")
        ]

        if not raw_uid.isdigit():
            # Opened outside Telegram Mini App — return links so UI can show a soft subscribe banner
            return web.json_response({"ok": True, "guest": True, "channels": all_links, "missing": []})

        uid = int(raw_uid)
        if not fsub.get("check_admins", True) and uid in config.admins:
            return web.json_response({"ok": True, "missing": []})

        missing: list[dict[str, str]] = []
        for idx, t in enumerate(targets):
            ref = t.get("ref")
            if ref is None:
                continue
            status = await _bot_api_check_member(config.bot_token, ref, uid)
            if status == "active":
                continue
            # Also check pending join request in MongoDB for private channels
            if db is not None and isinstance(ref, int):
                if await db.has_join_request(uid, ref, max_age_seconds=config.force_sub_request_ttl_seconds):
                    continue
            missing.append({
                "label": f"Join Channel {idx + 1}" if len(targets) > 1 else "Join Updates Channel",
                "url": t.get("url") or "",
            })

        return web.json_response({"ok": len(missing) == 0, "missing": missing, "channels": all_links})

    async def handle_profile_get(request: web.Request) -> web.Response:
        raw_uid = (request.query.get("user_id") or "").strip()
        if not raw_uid.isdigit() or db is None:
            return web.json_response({"ok": False, "error": "user_id required"}, status=400)
        uid = int(raw_uid)
        first_name = (request.query.get("first_name") or "").strip()
        username = (request.query.get("username") or "").strip() or None
        photo_url = (request.query.get("photo_url") or "").strip() or None
        profile = await db.upsert_user(uid, first_name=first_name, username=username, photo_url=photo_url)
        is_prem = await db.is_user_premium(uid)
        profile = dict(profile or {})
        profile["is_premium"] = is_prem
        history = await db.get_watch_history(uid, limit=30)
        return web.json_response({
            "ok": True,
            "profile": profile,
            "history": history,
        })

    async def handle_history_post(request: web.Request) -> web.Response:
        if db is None:
            return web.json_response({"ok": False}, status=503)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "Invalid JSON"}, status=400)
        raw_uid = str(body.get("user_id") or "").strip()
        item = body.get("item")
        if not raw_uid.isdigit() or not isinstance(item, dict):
            return web.json_response({"ok": False, "error": "Invalid payload"}, status=400)
        await db.add_watch_history(int(raw_uid), item)
        return web.json_response({"ok": True})

    async def handle_history_delete(request: web.Request) -> web.Response:
        raw_uid = (request.query.get("user_id") or "").strip()
        if not raw_uid.isdigit() or db is None:
            return web.json_response({"ok": False}, status=400)
        await db.clear_watch_history(int(raw_uid))
        return web.json_response({"ok": True})

    async def handle_embed_status(request: web.Request) -> web.Response:
        imdb_id = request.match_info.get("imdb_id", "").strip()
        if not imdb_id.startswith("tt"):
            return web.json_response({"available": False})
        avail = await check_embed_available(tmdb.embed_base_url, imdb_id)
        return web.json_response({"available": avail, "imdb_id": imdb_id})

    async def handle_home_filter(request: web.Request) -> web.Response:
        key = request.match_info.get("filter_key", "").strip().lower()
        try:
            page = max(1, int(request.query.get("page") or "1"))
        except ValueError:
            page = 1
        data = await tmdb.get_home_filter(key, page=page)
        return web.json_response(data)

    async def handle_index(_: web.Request) -> web.FileResponse:
        return web.FileResponse(STATIC_DIR / "index.html")

    # API routes
    app.router.add_get("/health", handle_health)
    app.router.add_get("/api/config", handle_config)
    app.router.add_get("/api/home", handle_home)
    app.router.add_get("/api/home-filter/{filter_key}", handle_home_filter)
    app.router.add_get("/api/search", handle_search)
    app.router.add_get("/api/details/{media_type}/{tmdb_id}", handle_details)
    app.router.add_get("/api/tv/{tmdb_id}/season/{season_number}", handle_season)
    app.router.add_get("/api/genre/{media_type}/{genre_id}", handle_genre)
    app.router.add_get("/api/imdb/{imdb_id}", handle_imdb)
    app.router.add_get("/api/embed-status/{imdb_id}", handle_embed_status)
    app.router.add_get("/api/fsub-check", handle_fsub_check)
    app.router.add_get("/api/profile", handle_profile_get)
    app.router.add_post("/api/history", handle_history_post)
    app.router.add_delete("/api/history", handle_history_delete)

    # Static assets
    app.router.add_static("/static", path=str(STATIC_DIR), name="static")

    # SPA routes
    app.router.add_get("/", handle_index)
    app.router.add_get("/watch/{media_type}/{tmdb_id}", handle_index)
    app.router.add_get("/search", handle_index)
    app.router.add_get("/movies", handle_index)
    app.router.add_get("/series", handle_index)
    app.router.add_get("/mylist", handle_index)
    app.router.add_get("/profile", handle_index)

    return app
