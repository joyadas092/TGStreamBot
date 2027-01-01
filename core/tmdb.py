"""Async TMDB API client for StreamWebBot.

Provides:
- Fast multi-search (movies & TV series) with similarity scoring
- Full movie/TV details including IMDb ID (`external_ids.imdb_id`) for vegaplay.im embed
- Trending, Popular, Top Rated, Latest, Genre, and Hindi/Bollywood rows for the Netflix-style Web App
- Built-in in-memory TTL caching and ThreadedResolver for Windows/Koyeb reliability
"""

from __future__ import annotations

import asyncio
import difflib
import logging
import re
import time
from typing import Any

import aiohttp

logger = logging.getLogger(__name__)

TMDB_BASE_URL = "https://api.themoviedb.org/3"
IMG_POSTER_W500 = "https://image.tmdb.org/t/p/w500"
IMG_POSTER_W780 = "https://image.tmdb.org/t/p/w780"
IMG_BACKDROP_W1280 = "https://image.tmdb.org/t/p/w1280"
IMG_BACKDROP_ORIG = "https://image.tmdb.org/t/p/original"

_REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=12)

_NOISE_WORDS_RE = re.compile(
    r"\b("
    r"pl(i|e)*(s|z+|ease|se|ese)|send|snd|giv(e)?|gib|me|bro|bruh|broh|helo|hello|find|"
    r"movie(s)?|film(s)?|web\s*series|series|show(s)?|full|new|latest|print|link|file|"
    r"download|watch|online|stream|dual\s*audio|multi\s*audio|audio|dubbed|dub|esub(s)?|"
    r"eng\s*sub|sub(s)?|hdrip|webrip|web[\s\-]?dl|bluray|brrip|camrip|hdts|pre\s*dvd|"
    r"hevc|x264|x265|10bit|aac|ddp?5\.1|"
    r"360p|480p|720p|1080p|1440p|2160p|4k|hd|uhd|"
    r"season\s*\d+|s\d{1,2}\s*e\d{1,2}|s\d{1,2}|ep\s*\d+|all\s*episodes?"
    r")\b",
    re.IGNORECASE,
)

_LANG_WORDS_RE = re.compile(
    r"\b("
    r"hindi|hin|tamil|tam|telugu|tel|malayalam|mal|kannada|kan|"
    r"bengali|ben|marathi|mar|punjabi|pun|gujarati|guj|urdu|urd|"
    r"english|eng|korean|kor|japanese|jap|chinese|chi|spanish|french|in"
    r")\b",
    re.IGNORECASE,
)

_YEAR_RE = re.compile(r"\b((?:19|20)\d{2})\b")


def _extract_year(text: str) -> str | None:
    m = _YEAR_RE.search(text or "")
    return m.group(1) if m else None


def clean_search_query(text: str, strip_languages: bool = False) -> str:
    """Clean Telegram group movie requests (mirrors moviebotV10 logic)."""
    s = re.sub(r"[\._\+\-\(\)\[\]]+", " ", (text or "").strip())
    s = _NOISE_WORDS_RE.sub(" ", s)
    if strip_languages:
        s = _LANG_WORDS_RE.sub(" ", s)
    # Remove standalone 4-digit year for TMDB text match (we score year separately)
    s = _YEAR_RE.sub(" ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def build_query_candidates(raw_query: str) -> list[str]:
    """Generate ordered TMDB search candidates from raw query."""
    raw = re.sub(r"\s+", " ", (raw_query or "").strip())
    if not raw:
        return []
    candidates: list[str] = []

    def _add(q: str) -> None:
        q = q.strip()
        if len(q) >= 2 and q.lower() not in [c.lower() for c in candidates]:
            candidates.append(q)

    # 1. Cleaned keeping languages (preserves real titles like "Hindi Medium", "English Vinglish"!)
    _add(clean_search_query(raw, strip_languages=False))
    # 2. Cleaned without languages (fixes "Alias Rukmini hindi" -> "Alias Rukmini", "Leo tamil" -> "Leo")
    _add(clean_search_query(raw, strip_languages=True))
    # 3. Raw query itself
    _add(raw)

    # 4. If multi-word, try dropping the last word as a soft fallback (e.g. typos/extra tag)
    base = candidates[0] if candidates else raw
    parts = base.split()
    if len(parts) >= 3:
        _add(" ".join(parts[:-1]))

    return candidates

ISO_LANG_NAMES = {
    "en": "English",
    "hi": "Hindi",
    "ta": "Tamil",
    "te": "Telugu",
    "ml": "Malayalam",
    "kn": "Kannada",
    "bn": "Bengali",
    "mr": "Marathi",
    "pa": "Punjabi",
    "ko": "Korean",
    "ja": "Japanese",
    "es": "Spanish",
    "fr": "French",
    "de": "German",
    "zh": "Chinese",
    "tr": "Turkish",
}

INDIAN_LANG_CODES = {"hi", "ta", "te", "ml", "kn", "bn", "mr", "pa", "gu", "or"}

MOVIE_GENRES = {
    28: "Action",
    12: "Adventure",
    16: "Animation",
    35: "Comedy",
    80: "Crime",
    99: "Documentary",
    18: "Drama",
    10751: "Family",
    14: "Fantasy",
    36: "History",
    27: "Horror",
    10402: "Music",
    9648: "Mystery",
    10749: "Romance",
    878: "Sci-Fi",
    53: "Thriller",
    10752: "War",
    37: "Western",
}

TV_GENRES = {
    10759: "Action & Adventure",
    16: "Animation",
    35: "Comedy",
    80: "Crime",
    99: "Documentary",
    18: "Drama",
    10751: "Family",
    10762: "Kids",
    9648: "Mystery",
    10765: "Sci-Fi & Fantasy",
    10768: "War & Politics",
    37: "Western",
}


def create_http_session(timeout: aiohttp.ClientTimeout | None = None) -> aiohttp.ClientSession:
    """Use ThreadedResolver to avoid aiodns DNS issues on Windows and container hosts."""
    connector = aiohttp.TCPConnector(resolver=aiohttp.ThreadedResolver())
    return aiohttp.ClientSession(connector=connector, timeout=timeout or _REQUEST_TIMEOUT)


class TTLCache:
    def __init__(self, max_items: int = 500) -> None:
        self._store: dict[str, tuple[float, Any]] = {}
        self._max_items = max_items

    def get(self, key: str) -> Any | None:
        item = self._store.get(key)
        if not item:
            return None
        expires_at, value = item
        if time.time() > expires_at:
            self._store.pop(key, None)
            return None
        return value

    def set(self, key: str, value: Any, ttl_seconds: int = 1800) -> None:
        if len(self._store) >= self._max_items:
            now = time.time()
            expired = [k for k, (exp, _) in self._store.items() if now > exp]
            for k in expired:
                self._store.pop(k, None)
            if len(self._store) >= self._max_items:
                # Drop oldest entry
                oldest = next(iter(self._store))
                self._store.pop(oldest, None)
        self._store[key] = (time.time() + ttl_seconds, value)

    def stats(self) -> dict[str, int]:
        return {"entries": len(self._store)}


def _title_similarity(target: str, candidate: str) -> float:
    t = re.sub(r"[^\w\s]", "", target.lower()).strip()
    c = re.sub(r"[^\w\s]", "", candidate.lower()).strip()
    if not t or not c:
        return 0.0
    if t == c:
        return 1.0
    if re.search(r"\b" + re.escape(t) + r"\b", c):
        return 0.92
    return difflib.SequenceMatcher(None, t, c).ratio()


def _format_runtime(minutes: int | None) -> str:
    if not minutes or minutes <= 0:
        return ""
    h = minutes // 60
    m = minutes % 60
    return f"{h}h {m:02d}m" if h > 0 else f"{m}m"


def _extract_trailer_key(data: dict[str, Any]) -> str | None:
    videos = (data.get("videos") or {}).get("results") or []
    if not isinstance(videos, list):
        return None
    priorities = [
        lambda v: v.get("site") == "YouTube" and v.get("type") == "Trailer" and v.get("official"),
        lambda v: v.get("site") == "YouTube" and v.get("type") == "Trailer",
        lambda v: v.get("site") == "YouTube" and v.get("type") == "Teaser",
        lambda v: v.get("site") == "YouTube",
    ]
    for check in priorities:
        for v in videos:
            if check(v) and v.get("key"):
                return str(v["key"])
    return None


def serialize_card(item: dict[str, Any], media_type: str | None = None) -> dict[str, Any]:
    m_type = media_type or item.get("media_type") or ("tv" if item.get("first_air_date") and not item.get("release_date") else "movie")
    if m_type not in ("movie", "tv"):
        m_type = "movie"
    title = item.get("name") if m_type == "tv" else item.get("title")
    if not title:
        title = item.get("title") or item.get("name") or item.get("original_title") or item.get("original_name") or "Untitled"
    rel_date = (item.get("first_air_date") if m_type == "tv" else item.get("release_date")) or ""
    year = rel_date[:4] if len(rel_date) >= 4 else ""
    poster_path = item.get("poster_path")
    backdrop_path = item.get("backdrop_path")
    genre_ids = item.get("genre_ids") or []
    genre_map = TV_GENRES if m_type == "tv" else MOVIE_GENRES
    genres = [genre_map[g] for g in genre_ids if g in genre_map][:3]
    if not genres and item.get("genres"):
        genres = [g["name"] for g in item["genres"] if g.get("name")][:3]
    lang_code = item.get("original_language") or ""
    return {
        "id": item.get("id"),
        "media_type": m_type,
        "title": title,
        "year": year,
        "release_date": rel_date,
        "rating": round(float(item.get("vote_average") or 0.0), 1),
        "popularity": round(float(item.get("popularity") or 0.0), 2),
        "overview": (item.get("overview") or "").strip(),
        "poster": f"{IMG_POSTER_W500}{poster_path}" if poster_path else None,
        "poster_lg": f"{IMG_POSTER_W780}{poster_path}" if poster_path else None,
        "backdrop": f"{IMG_BACKDROP_W1280}{backdrop_path}" if backdrop_path else None,
        "genres": genres,
        "language": ISO_LANG_NAMES.get(lang_code, lang_code.upper() if lang_code else ""),
        "language_code": lang_code,
    }


def serialize_details(data: dict[str, Any], media_type: str, embed_base_url: str = "https://vegaplay.im") -> dict[str, Any]:
    is_tv = media_type == "tv"
    title = (data.get("name") if is_tv else data.get("title")) or data.get("original_title") or data.get("original_name") or "Untitled"
    rel_date = (data.get("first_air_date") if is_tv else data.get("release_date")) or ""
    year = rel_date[:4] if len(rel_date) >= 4 else ""
    poster_path = data.get("poster_path")
    backdrop_path = data.get("backdrop_path")

    external_ids = data.get("external_ids") or {}
    imdb_id = external_ids.get("imdb_id") or data.get("imdb_id") or ""
    imdb_id = str(imdb_id).strip() if imdb_id else ""

    genres = [g["name"] for g in (data.get("genres") or []) if g.get("name")]
    spoken = [
        lang.get("english_name") or lang.get("name")
        for lang in (data.get("spoken_languages") or [])
        if lang.get("english_name") or lang.get("name")
    ]
    if not spoken and data.get("original_language"):
        orig = data["original_language"]
        spoken = [ISO_LANG_NAMES.get(orig, orig.upper())]

    credits_data = data.get("credits") or {}
    cast = [
        {
            "name": m["name"],
            "character": m.get("character") or "",
            "photo": f"{IMG_POSTER_W500}{m['profile_path']}" if m.get("profile_path") else None,
        }
        for m in (credits_data.get("cast") or [])[:12]
        if m.get("name")
    ]

    duration = ""
    seasons_info: list[dict[str, Any]] = []
    if is_tv:
        runtimes = data.get("episode_run_time") or []
        duration = _format_runtime(runtimes[0]) if runtimes else ""
        for s in (data.get("seasons") or []):
            s_num = s.get("season_number")
            if s_num is None or s_num <= 0:
                continue
            seasons_info.append({
                "season_number": s_num,
                "name": s.get("name") or f"Season {s_num}",
                "episode_count": s.get("episode_count") or 0,
                "air_date": s.get("air_date") or "",
                "poster": f"{IMG_POSTER_W500}{s['poster_path']}" if s.get("poster_path") else None,
            })
    else:
        duration = _format_runtime(data.get("runtime"))

    similar_raw = (data.get("recommendations") or {}).get("results") or (data.get("similar") or {}).get("results") or []
    similar = [serialize_card(item, media_type) for item in similar_raw[:16] if item.get("poster_path") or item.get("backdrop_path")]

    trailer_key = _extract_trailer_key(data)
    embed_url = f"{embed_base_url.rstrip('/')}/{imdb_id}" if imdb_id else None

    return {
        "id": data.get("id"),
        "media_type": media_type,
        "title": title,
        "tagline": (data.get("tagline") or "").strip(),
        "year": year,
        "release_date": rel_date,
        "status": data.get("status") or "",
        "rating": round(float(data.get("vote_average") or 0.0), 1),
        "vote_count": int(data.get("vote_count") or 0),
        "overview": (data.get("overview") or "").strip(),
        "poster": f"{IMG_POSTER_W500}{poster_path}" if poster_path else None,
        "poster_lg": f"{IMG_POSTER_W780}{poster_path}" if poster_path else None,
        "backdrop": f"{IMG_BACKDROP_W1280}{backdrop_path}" if backdrop_path else None,
        "backdrop_orig": f"{IMG_BACKDROP_ORIG}{backdrop_path}" if backdrop_path else None,
        "genres": genres,
        "languages": spoken[:4],
        "duration": duration,
        "imdb_id": imdb_id or None,
        "embed_url": embed_url,
        "trailer_key": trailer_key,
        "trailer_url": f"https://www.youtube.com/watch?v={trailer_key}" if trailer_key else None,
        "cast": cast,
        "seasons": seasons_info,
        "number_of_seasons": data.get("number_of_seasons"),
        "number_of_episodes": data.get("number_of_episodes"),
        "similar": similar,
    }


class TMDBClient:
    def __init__(self, api_key: str, embed_base_url: str = "https://vegaplay.im") -> None:
        self.api_key = api_key
        self.embed_base_url = embed_base_url.rstrip("/")
        self.cache = TTLCache(max_items=600)

    async def _get(self, path: str, params: dict[str, Any] | None = None, ttl: int = 1800) -> dict[str, Any] | None:
        merged = {"api_key": self.api_key, "language": "en-US"}
        if params:
            merged.update(params)
        cache_key = f"GET:{path}:{sorted(merged.items())}"
        cached = self.cache.get(cache_key)
        if cached is not None:
            return cached

        try:
            async with create_http_session() as session:
                async with session.get(f"{TMDB_BASE_URL}{path}", params=merged) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        self.cache.set(cache_key, data, ttl_seconds=ttl)
                        return data
                    logger.warning("TMDB %s returned status %s", path, resp.status)
        except Exception as exc:
            logger.warning("TMDB request failed for %s: %s", path, exc)
        return None

    async def search_multi(self, query: str, page: int = 1, media_filter: str = "all") -> dict[str, Any]:
        clean = query.strip()
        if not clean:
            return {"results": [], "page": 1, "total_pages": 0, "total_results": 0}

        if media_filter in ("movie", "tv"):
            data = await self._get(
                f"/search/{media_filter}",
                {"query": clean, "include_adult": "false", "page": page},
                ttl=900,
            )
            raw_items = data.get("results", []) if data else []
            if not raw_items and page == 1:
                for cand in build_query_candidates(clean):
                    if cand.lower() == clean.lower():
                        continue
                    data = await self._get(
                        f"/search/{media_filter}",
                        {"query": cand, "include_adult": "false", "page": 1},
                        ttl=900,
                    )
                    raw_items = data.get("results", []) if data else []
                    if raw_items:
                        break
            results = [serialize_card(item, media_filter) for item in raw_items]
        else:
            target_year = _extract_year(clean)
            candidates = build_query_candidates(clean)
            if not candidates:
                candidates = [clean]

            # Try cleaned candidates in priority order; keep exact-title match if raw had language noise
            data = None
            raw_items: list[dict[str, Any]] = []
            matched_query = clean
            for cand in candidates:
                resp_data = await self._get(
                    "/search/multi",
                    {"query": cand, "include_adult": "false", "page": page},
                    ttl=900,
                )
                found = [
                    r for r in (resp_data.get("results", []) if resp_data else [])
                    if r.get("media_type") in ("movie", "tv")
                ]
                if found:
                    data = resp_data
                    raw_items = found
                    matched_query = cand
                    break

            # Fallback: try /search/movie & /search/tv separately if /search/multi returned empty
            if not raw_items and page == 1:
                best_cand = candidates[0]
                for m_type in ("movie", "tv"):
                    resp_data = await self._get(
                        f"/search/{m_type}",
                        {"query": best_cand, "include_adult": "false", "page": 1},
                        ttl=900,
                    )
                    for item in (resp_data.get("results", []) if resp_data else []):
                        item = dict(item)
                        item["media_type"] = m_type
                        raw_items.append(item)
                if raw_items:
                    matched_query = best_cand

            # Sort smartly by title similarity + year match + popularity + Indian language boost
            def _score(c: dict[str, Any]) -> float:
                c_title = c.get("title") or c.get("name") or ""
                c_orig = c.get("original_title") or c.get("original_name") or ""
                sim = max(_title_similarity(matched_query, c_title), _title_similarity(matched_query, c_orig))
                s = sim * 100.0
                s += min(25.0, float(c.get("popularity") or 0.0) / 8.0)
                if c.get("original_language") in INDIAN_LANG_CODES:
                    s += 12.0
                if "IN" in (c.get("origin_country") or []):
                    s += 4.0
                if target_year:
                    c_date = c.get("release_date") or c.get("first_air_date") or ""
                    if c_date.startswith(target_year):
                        s += 25.0
                return s

            raw_items.sort(key=_score, reverse=True)
            results = [serialize_card(item) for item in raw_items]

        return {
            "results": results,
            "page": int((data or {}).get("page") or page),
            "total_pages": int((data or {}).get("total_pages") or 0),
            "total_results": int((data or {}).get("total_results") or len(results)),
        }

    async def get_details(self, media_type: str, tmdb_id: int | str) -> dict[str, Any] | None:
        m_type = "tv" if str(media_type).lower() == "tv" else "movie"
        data = await self._get(
            f"/{m_type}/{tmdb_id}",
            {"append_to_response": "external_ids,credits,videos,recommendations,similar"},
            ttl=3600,
        )
        if not data:
            return None
        return serialize_details(data, m_type, self.embed_base_url)

    async def get_reviews(self, media_type: str, tmdb_id: int | str, limit: int = 3) -> list[dict[str, Any]]:
        m_type = "tv" if str(media_type).lower() == "tv" else "movie"
        data = await self._get(f"/{m_type}/{tmdb_id}/reviews", {"page": 1}, ttl=3600)
        if not data:
            return []
        reviews: list[dict[str, Any]] = []
        for r in (data.get("results") or [])[:limit]:
            author = r.get("author") or "Viewer"
            rating = (r.get("author_details") or {}).get("rating")
            content = (r.get("content") or "").strip()
            if not content:
                continue
            if len(content) > 280:
                content = content[:277].rstrip() + "..."
            reviews.append({
                "author": author,
                "rating": rating,
                "content": content,
            })
        return reviews

    async def get_season_episodes(self, tmdb_id: int | str, season_number: int) -> list[dict[str, Any]]:
        data = await self._get(f"/tv/{tmdb_id}/season/{season_number}", ttl=3600)
        if not data:
            return []
        out = []
        for ep in data.get("episodes") or []:
            still = ep.get("still_path")
            out.append({
                "episode_number": ep.get("episode_number"),
                "name": ep.get("name") or f"Episode {ep.get('episode_number')}",
                "overview": (ep.get("overview") or "").strip(),
                "air_date": ep.get("air_date") or "",
                "runtime": ep.get("runtime") or None,
                "rating": round(float(ep.get("vote_average") or 0.0), 1),
                "still": f"{IMG_POSTER_W500}{still}" if still else None,
            })
        return out

    async def find_by_imdb(self, imdb_id: str) -> dict[str, Any] | None:
        data = await self._get(f"/find/{imdb_id}", {"external_source": "imdb_id"}, ttl=3600)
        if not data:
            return None
        movies = data.get("movie_results") or []
        if movies:
            return await self.get_details("movie", movies[0]["id"])
        tvs = data.get("tv_results") or []
        if tvs:
            return await self.get_details("tv", tvs[0]["id"])
        return None

    async def get_trending(self, media_type: str = "all", window: str = "day") -> list[dict[str, Any]]:
        data = await self._get(f"/trending/{media_type}/{window}", ttl=1800)
        items = [r for r in ((data or {}).get("results") or []) if r.get("media_type", media_type) in ("movie", "tv")]
        return [serialize_card(i, None if media_type == "all" else media_type) for i in items if i.get("poster_path")]

    async def get_list(self, path: str, media_type: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        data = await self._get(path, params, ttl=1800)
        items = (data or {}).get("results") or []
        return [serialize_card(i, media_type) for i in items if i.get("poster_path")]

    async def get_home_feed(self) -> dict[str, Any]:
        cached = self.cache.get("HOME_FEED")
        if cached is not None:
            return cached

        (
            trending,
            popular_movies,
            top_rated,
            hindi_hits,
            action_movies,
            scifi_movies,
            popular_tv,
            now_playing,
        ) = await asyncio.gather(
            self.get_trending("all", "day"),
            self.get_list("/movie/popular", "movie"),
            self.get_list("/movie/top_rated", "movie"),
            self.get_list("/discover/movie", "movie", {"with_original_language": "hi", "sort_by": "popularity.desc"}),
            self.get_list("/discover/movie", "movie", {"with_genres": "28,53", "sort_by": "popularity.desc"}),
            self.get_list("/discover/movie", "movie", {"with_genres": "878,14", "sort_by": "popularity.desc"}),
            self.get_list("/tv/popular", "tv"),
            self.get_list("/movie/now_playing", "movie"),
        )

        # Pick hero items with backdrops
        hero_candidates = [item for item in trending if item.get("backdrop")] or [item for item in popular_movies if item.get("backdrop")]
        hero = hero_candidates[0] if hero_candidates else None
        hero_details = None
        if hero:
            hero_details = await self.get_details(hero["media_type"], hero["id"])

        rows = [
            {"id": "trending", "title": "Trending Now", "items": trending[:18]},
            {"id": "now_playing", "title": "Latest Releases", "items": now_playing[:18]},
            {"id": "hindi", "title": "Bollywood & Hindi Hits", "items": hindi_hits[:18]},
            {"id": "popular_movies", "title": "Popular Movies", "items": popular_movies[:18]},
            {"id": "action", "title": "Action & Thriller", "items": action_movies[:18]},
            {"id": "scifi", "title": "Sci-Fi & Fantasy", "items": scifi_movies[:18]},
            {"id": "popular_tv", "title": "Popular Web Series & TV", "items": popular_tv[:18]},
            {"id": "top_rated", "title": "Top Rated Classics", "items": top_rated[:18]},
        ]
        # Filter out empty rows
        rows = [r for r in rows if r["items"]]

        feed = {
            "hero": hero_details or hero,
            "rows": rows,
        }
        self.cache.set("HOME_FEED", feed, ttl_seconds=1200)
        return feed

    async def discover_by_genre(self, media_type: str, genre_id: int | str, page: int = 1) -> dict[str, Any]:
        m_type = "tv" if str(media_type).lower() == "tv" else "movie"
        data = await self._get(
            f"/discover/{m_type}",
            {"with_genres": genre_id, "sort_by": "popularity.desc", "page": page},
            ttl=1800,
        )
        raw = (data or {}).get("results") or []
        return {
            "results": [serialize_card(i, m_type) for i in raw if i.get("poster_path")],
            "page": int((data or {}).get("page") or page),
            "total_pages": int((data or {}).get("total_pages") or 0),
        }

    async def get_home_filter(self, filter_key: str, page: int = 1) -> dict[str, Any]:
        """Return filtered results for Home quick chips: hindi, south, english, series."""
        key = (filter_key or "").strip().lower()
        if key == "hindi":
            data = await self._get(
                "/discover/movie",
                {"with_original_language": "hi", "sort_by": "popularity.desc", "page": page},
                ttl=1800,
            )
            m_type = "movie"
        elif key == "south":
            data = await self._get(
                "/discover/movie",
                {"with_original_language": "ta|te|ml|kn", "sort_by": "popularity.desc", "page": page},
                ttl=1800,
            )
            m_type = "movie"
        elif key == "english":
            data = await self._get(
                "/discover/movie",
                {"with_original_language": "en", "sort_by": "popularity.desc", "page": page},
                ttl=1800,
            )
            m_type = "movie"
        elif key in ("series", "tv"):
            data = await self._get(
                "/tv/popular",
                {"page": page},
                ttl=1800,
            )
            m_type = "tv"
        else:
            return {"results": [], "page": 1, "total_pages": 0}
        raw = (data or {}).get("results") or []
        return {
            "results": [serialize_card(i, m_type) for i in raw if i.get("poster_path")],
            "page": int((data or {}).get("page") or page),
            "total_pages": int((data or {}).get("total_pages") or 0),
        }

    def cache_stats(self) -> dict[str, int]:
        return self.cache.stats()
