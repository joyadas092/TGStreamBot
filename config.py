"""Configuration loader for standalone StreamWebBot."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent / ".env")


def _parse_bool(raw: str | None, default: bool = False) -> bool:
    if raw is None:
        return default
    val = raw.strip().lower()
    if val in ("true", "yes", "1", "enable", "on", "y"):
        return True
    if val in ("false", "no", "0", "disable", "off", "n"):
        return False
    return default


def _parse_int(raw: str | None, default: int) -> int:
    try:
        return int(str(raw).strip()) if raw is not None and str(raw).strip() else default
    except ValueError:
        return default


def _parse_float(raw: str | None, default: float) -> float:
    try:
        return float(str(raw).strip()) if raw is not None and str(raw).strip() else default
    except ValueError:
        return default


def _parse_id_set(raw: str) -> frozenset[int]:
    ids: set[int] = set()
    for part in raw.replace(",", " ").split():
        part = part.strip()
        if not part:
            continue
        try:
            ids.add(int(part))
        except ValueError:
            pass
    return frozenset(ids)


def _parse_list(raw: str) -> tuple[str, ...]:
    items: list[str] = []
    for part in raw.replace("\n", ",").split(","):
        part = part.strip()
        if part and part not in items:
            items.append(part)
    return tuple(items)


@dataclass(frozen=True)
class Config:
    bot_token: str
    api_id: int
    api_hash: str
    tmdb_api_key: str
    admins: frozenset[int]
    auth_channels: tuple[str, ...]
    auth_channel_invite_urls: tuple[str, ...]
    force_sub_check_admins: bool
    database_uri: str
    database_name: str
    port: int
    host: str
    web_app_url: str
    embed_base_url: str
    app_brand_name: str
    auto_delete_seconds: int
    force_sub_request_ttl_seconds: int
    embed_check_interval_minutes: int = 30
    embed_monitor_test_id: str = "tt33044571"
    monetag_zone_id: str = "12582571"
    monetag_sdk_func: str = "show_12582571"
    premium_days: int = 30
    premium_price_inr: int = 99
    premium_price_stars: int = 69
    premium_price_usd: float = 2.0
    razorpay_key_id: str = ""
    razorpay_key_secret: str = ""
    razorpay_clean_qr_only: bool = True
    paypal_client_id: str = ""
    paypal_client_secret: str = ""
    paypal_mode: str = "live"
    support_username: str = ""

    @property
    def is_https_webapp(self) -> bool:
        return self.web_app_url.lower().startswith("https://")

    def watch_url(self, media_type: str, tmdb_id: int | str) -> str:
        base = self.web_app_url.rstrip("/")
        return f"{base}/watch/{media_type}/{tmdb_id}"

    def embed_url(self, imdb_id: str) -> str:
        base = self.embed_base_url.rstrip("/")
        return f"{base}/{imdb_id}"


def load_config() -> Config:
    bot_token = os.getenv("BOT_TOKEN", "").strip()
    if not bot_token:
        raise ValueError("BOT_TOKEN is required in .env")

    api_id = _parse_int(os.getenv("API_ID"), 0)
    api_hash = os.getenv("API_HASH", "").strip()
    if not api_id or not api_hash:
        raise ValueError("API_ID and API_HASH are required in .env")

    tmdb_api_key = os.getenv("TMDB_API_KEY", "").strip()
    if not tmdb_api_key:
        raise ValueError("TMDB_API_KEY is required in .env")

    port = _parse_int(os.getenv("PORT"), 8080)
    host = os.getenv("WEB_SERVER_BIND_ADDRESS", "0.0.0.0").strip() or "0.0.0.0"

    web_app_url = (
        os.getenv("WEB_APP_URL", "").strip()
        or os.getenv("FQDN", "").strip()
        or f"http://localhost:{port}"
    )
    if web_app_url and not web_app_url.startswith(("http://", "https://")):
        web_app_url = f"https://{web_app_url}"
    web_app_url = web_app_url.rstrip("/")

    embed_base_url = (os.getenv("EMBED_BASE_URL", "https://vegaplay.im").strip() or "https://vegaplay.im").rstrip("/")
    app_brand_name = os.getenv("APP_BRAND_NAME", "StreamFlix").strip() or "StreamFlix"

    ttl_hours = 0.0
    try:
        ttl_hours = float(os.getenv("FORCE_SUB_REQUEST_TTL_HOURS", "0") or "0")
    except ValueError:
        ttl_hours = 0.0

    return Config(
        bot_token=bot_token,
        api_id=api_id,
        api_hash=api_hash,
        tmdb_api_key=tmdb_api_key,
        admins=_parse_id_set(os.getenv("ADMINS", "")),
        auth_channels=_parse_list(
            os.getenv("AUTH_CHANNELS") or os.getenv("FORCE_SUB_CHANNELS") or os.getenv("AUTH_CHANNEL") or ""
        ),
        auth_channel_invite_urls=_parse_list(
            os.getenv("AUTH_CHANNEL_INVITE_URLS")
            or os.getenv("FORCE_SUB_INVITE_URLS")
            or os.getenv("AUTH_CHANNEL_INVITE_URL")
            or ""
        ),
        force_sub_check_admins=_parse_bool(os.getenv("FORCE_SUB_CHECK_ADMINS"), True),
        database_uri=os.getenv("DATABASE_URI", "").strip(),
        database_name=os.getenv("DATABASE_NAME", "StreamWebBot").strip() or "StreamWebBot",
        port=port,
        host=host,
        web_app_url=web_app_url,
        embed_base_url=embed_base_url,
        app_brand_name=app_brand_name,
        auto_delete_seconds=_parse_int(os.getenv("AUTO_DELETE_SECONDS"), 0),
        force_sub_request_ttl_seconds=max(0, int(ttl_hours * 3600)),
        embed_check_interval_minutes=max(5, _parse_int(os.getenv("EMBED_CHECK_INTERVAL_MINUTES"), 30)),
        embed_monitor_test_id=(os.getenv("EMBED_MONITOR_TEST_ID", "tt33044571").strip() or "tt33044571"),
        monetag_zone_id=(os.getenv("MONETAG_ZONE_ID", "12582571").strip() or "12582571"),
        monetag_sdk_func=(os.getenv("MONETAG_SDK_FUNC", "show_12582571").strip() or "show_12582571"),
        premium_days=max(1, _parse_int(os.getenv("PREMIUM_DAYS"), 30)),
        premium_price_inr=max(1, _parse_int(os.getenv("PREMIUM_PRICE_INR"), 99)),
        premium_price_stars=max(1, _parse_int(os.getenv("PREMIUM_PRICE_STARS"), 69)),
        premium_price_usd=max(0.5, _parse_float(os.getenv("PREMIUM_PRICE_USD"), 2.0)),
        razorpay_key_id=os.getenv("RAZORPAY_KEY_ID", "").strip(),
        razorpay_key_secret=os.getenv("RAZORPAY_KEY_SECRET", "").strip(),
        razorpay_clean_qr_only=_parse_bool(os.getenv("RAZORPAY_CLEAN_QR_ONLY"), True),
        paypal_client_id=os.getenv("PAYPAL_CLIENT_ID", "").strip(),
        paypal_client_secret=os.getenv("PAYPAL_CLIENT_SECRET", "").strip(),
        paypal_mode=(os.getenv("PAYPAL_MODE", "live").strip().lower() or "live"),
        support_username=os.getenv("SUPPORT_USERNAME", "").strip().lstrip("@"),
    )
