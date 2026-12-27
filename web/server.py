"""aiohttp web server serving the Netflix-style streaming Web App & JSON API."""

from __future__ import annotations

import logging
from pathlib import Path

from aiohttp import web

from config import Config
from core.tmdb import MOVIE_GENRES, TV_GENRES, TMDBClient

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"


def create_web_app(config: Config, tmdb: TMDBClient) -> web.Application:
    app = web.Application()

    async def handle_health(_: web.Request) -> web.Response:
        return web.json_response({"ok": True, "brand": config.app_brand_name})

    async def handle_config(_: web.Request) -> web.Response:
        return web.json_response({
            "brand": config.app_brand_name,
            "embed_base_url": config.embed_base_url,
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

    async def handle_index(_: web.Request) -> web.FileResponse:
        return web.FileResponse(STATIC_DIR / "index.html")

    # API routes
    app.router.add_get("/health", handle_health)
    app.router.add_get("/api/config", handle_config)
    app.router.add_get("/api/home", handle_home)
    app.router.add_get("/api/search", handle_search)
    app.router.add_get("/api/details/{media_type}/{tmdb_id}", handle_details)
    app.router.add_get("/api/tv/{tmdb_id}/season/{season_number}", handle_season)
    app.router.add_get("/api/genre/{media_type}/{genre_id}", handle_genre)
    app.router.add_get("/api/imdb/{imdb_id}", handle_imdb)

    # Static assets
    app.router.add_static("/static", path=str(STATIC_DIR), name="static")

    # SPA routes
    app.router.add_get("/", handle_index)
    app.router.add_get("/watch/{media_type}/{tmdb_id}", handle_index)
    app.router.add_get("/search", handle_index)
    app.router.add_get("/movies", handle_index)
    app.router.add_get("/series", handle_index)
    app.router.add_get("/mylist", handle_index)

    return app
