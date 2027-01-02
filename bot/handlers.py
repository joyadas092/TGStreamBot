"""Telegram bot handlers for StreamWebBot (PM + Groups).

Features:
- /start (including deep-link /start watch_<type>_<id>)
- /search <name> — explicit search command
- /help — instructions
- /stats, /broadcast, /embed, /setembed — admin tools
- Plain text movie/series search in both PM and Groups
- Force Subscribe gate with ChatJoinRequest & 'Refresh / Try Again'
- Uses WebAppInfo button in PM (when WEB_APP_URL is HTTPS) and safe URL/deep-link button in Groups
"""

from __future__ import annotations

import asyncio
import html
import io
import logging
import random
import re
import time
import uuid
from typing import Any

from pyrogram import Client, filters
from pyrogram import types as pyrogram_types
from pyrogram.enums import ChatMemberStatus, ChatType, ParseMode
from pyrogram.errors import FloodWait, RPCError
from pyrogram.types import (
    CallbackQuery,
    ChatJoinRequest,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQueryResultArticle,
    InputTextMessageContent,
    Message,
    WebAppInfo,
)

LabeledPrice = getattr(pyrogram_types, "LabeledPrice", None)

from config import Config
from core.ads_config import (
    INAPP_CAPPING_CHOICES,
    INAPP_FREQ_CHOICES,
    PLAYER_FIRST_AD_CHOICES,
    PLAYER_REPEAT_AD_CHOICES,
    REWARDED_MODES,
    REWARDED_MODE_LABELS,
    format_ad_timer_label,
    format_capping_label,
    get_monetag_config,
    update_monetag_config,
)
from core.database import Database
from core.embed_monitor import check_embed_available, check_embed_url, get_suggested_url, reset_monitor_state
from core.force_sub import (
    build_force_sub_keyboard,
    force_sub_text,
    get_fsub_config,
    get_missing_channels,
    get_target_title,
    update_fsub_config,
)
from core.premium import (
    PAYMENT_SESSION_TTL,
    create_paypal_order,
    create_razorpay_link,
    create_razorpay_upi_qr,
    format_expiry_ist,
    format_usd,
    get_payment_config,
    get_plan_by_id,
    get_premium_plans,
    is_paypal_configured,
    is_razorpay_configured,
    update_payment_config,
    update_premium_plan,
    verify_and_fulfill_gateway_payment,
)
from core.tmdb import TMDBClient

logger = logging.getLogger(__name__)

# Short-lived in-memory cache mapping callback token -> (query_text, results_list, owner_user_id, expires_at)
_START_PICS = (
    "https://telegra.ph/file/7e56d907542396289fee4.jpg",
    "https://telegra.ph/file/9aa8dd372f4739fe02d85.jpg",
    "https://telegra.ph/file/adffc5ce502f5578e2806.jpg",
    "https://telegra.ph/file/6937b60bc2617597b92fd.jpg",
    "https://telegra.ph/file/09a7abaab340143f9c7e7.jpg",
    "https://telegra.ph/file/5a82c4a59bd04d415af1c.jpg",
    "https://telegra.ph/file/323986d3bd9c4c1b3cb26.jpg",
    "https://telegra.ph/file/b8a82dcb89fb296f92ca0.jpg",
    "https://telegra.ph/file/31adab039a85ed88e2806.jpg",
)
_SEARCH_RESULTS_CACHE: dict[str, tuple[str, list[dict[str, Any]], int | None, float]] = {}
_IGNORE_PATTERNS = re.compile(r"^(hi|hii+|hello|hey|ok|okay|thanks?|thx|yo|hmm+|bye|gm|gn|help|yes|no|\W+)$", re.IGNORECASE)


def _store_search(query: str, results: list[dict[str, Any]], owner_user_id: int | None = None) -> str:
    now = time.time()
    # Prune stale entries
    if len(_SEARCH_RESULTS_CACHE) > 300:
        stale = [k for k, (_, _, _, exp) in _SEARCH_RESULTS_CACHE.items() if now > exp]
        for k in stale:
            _SEARCH_RESULTS_CACHE.pop(k, None)
    token = f"{int(now * 1000) % 10_000_000:x}"
    _SEARCH_RESULTS_CACHE[token] = (query, results[:8], owner_user_id, now + 1800)
    return token


def _make_watch_button(
    config: Config,
    label: str,
    url: str,
    is_private: bool,
    bot_username: str | None = None,
    media_type: str | None = None,
    tmdb_id: int | str | None = None,
) -> InlineKeyboardButton:
    """Build a safe Telegram button.
    - In PM with HTTPS WEB_APP_URL -> native Telegram Mini App (WebAppInfo)
    - In Group with HTTPS WEB_APP_URL -> deep-link to bot PM (opens Mini App there) or direct web URL
    - In HTTP/local dev -> standard url button (note: Telegram rejects http://localhost in buttons in some clients)
    """
    if is_private and config.is_https_webapp:
        return InlineKeyboardButton(label, web_app=WebAppInfo(url=url))
    if not is_private and config.is_https_webapp and bot_username and media_type and tmdb_id:
        return InlineKeyboardButton(
            label,
            url=f"https://t.me/{bot_username}?start=watch_{media_type}_{tmdb_id}",
        )
    return InlineKeyboardButton(label, url=url)


def _format_votes(count: int) -> str:
    if count >= 1_000_000:
        return f"{count / 1_000_000:.1f}M"
    if count >= 1_000:
        return f"{count / 1_000:.1f}K"
    return str(count)


def _format_movie_caption(
    details: dict[str, Any],
    brand_name: str,
    embed_available: bool,
    is_private: bool = True,
) -> str:
    title = html.escape(str(details.get("title") or "Untitled"))
    year = details.get("year") or ""
    media_type = "TV Series" if details.get("media_type") == "tv" else "Movie"
    rating = details.get("rating") or 0
    vote_count = int(details.get("vote_count") or 0)
    genres = ", ".join(details.get("genres") or [])
    duration = details.get("duration") or ""
    release_date = details.get("release_date") or ""
    languages = ", ".join(details.get("languages") or [])
    cast_names = [c.get("name") for c in (details.get("cast") or [])[:4] if c.get("name")]
    overview = html.escape(str(details.get("overview") or "").strip())
    if len(overview) > 300:
        overview = overview[:297].rstrip() + "..."

    title_line = f"🎬 <b>{title}</b> ({year})" if year else f"🎬 <b>{title}</b>"
    lines = [title_line]
    meta_parts = [media_type]
    if rating:
        vote_txt = f" ({_format_votes(vote_count)})" if vote_count else ""
        meta_parts.append(f"⭐️ {rating}/10{vote_txt}")
    if duration:
        meta_parts.append(f"⏱️ {duration}")
    lines.append(" • ".join(meta_parts))

    if genres:
        lines.append(f"🎭 <b>Genres:</b> {html.escape(genres)}")
    if languages:
        lines.append(f"🌐 <b>Audio:</b> {html.escape(languages)}")
    if release_date:
        lines.append(f"📅 <b>Release:</b> {html.escape(release_date)}")
    if cast_names:
        lines.append(f"👥 <b>Cast:</b> {html.escape(', '.join(cast_names))}")
    if details.get("imdb_id"):
        lines.append(f"🔖 <b>IMDb:</b> <code>{html.escape(str(details['imdb_id']))}</code>")

    if is_private and overview:
        lines.append(f"\n<i>{overview}</i>")

    if embed_available:
        lines.append(f"\n▶️ <i>Tap below to stream in {html.escape(brand_name)}!</i>")
    else:
        lines.append("\n⚠️ <i>Stream not available on server yet — check Rating, Reviews &amp; Trailer!</i>")

    return "\n".join(lines)


def _build_movie_keyboard(
    config: Config,
    details: dict[str, Any],
    is_private: bool,
    bot_username: str | None = None,
    search_token: str | None = None,
    other_results: list[dict[str, Any]] | None = None,
    selected_idx: int = 0,
    embed_available: bool = True,
) -> InlineKeyboardMarkup:
    m_type = details.get("media_type", "movie")
    tmdb_id = details.get("id")
    watch_url = config.watch_url(m_type, tmdb_id)

    rows: list[list[InlineKeyboardButton]] = []

    if embed_available:
        if is_private:
            # In PM: direct Watch Now Web App button
            if config.is_https_webapp or watch_url.startswith("http"):
                watch_btn = _make_watch_button(
                    config,
                    label="▶️ Watch Now",
                    url=watch_url,
                    is_private=True,
                    bot_username=bot_username,
                    media_type=m_type,
                    tmdb_id=tmdb_id,
                )
                rows.append([watch_btn])
        else:
            # In Group: NO direct Watch Now / Browser link — send user to Bot PM where
            # Force-Sub check + native Stream Web App button will be shown.
            if bot_username:
                rows.append([
                    InlineKeyboardButton(
                        "🎬 Get Stream in Bot PM",
                        url=f"https://t.me/{bot_username}?start=watch_{m_type}_{tmdb_id}",
                    )
                ])

    review_btn = InlineKeyboardButton("📝 Reviews", callback_data=f"rev:{m_type}:{tmdb_id}")
    if is_private:
        if details.get("trailer_url"):
            rows.append([
                InlineKeyboardButton("🎞 Trailer", url=details["trailer_url"]),
                review_btn,
            ])
            rows.append([
                _make_watch_button(
                    config,
                    label=f"🍿 Open {config.app_brand_name}",
                    url=config.web_app_url,
                    is_private=True,
                    bot_username=bot_username,
                )
            ])
        else:
            rows.append([
                review_btn,
                _make_watch_button(
                    config,
                    label=f"🍿 Browse {config.app_brand_name}",
                    url=config.web_app_url,
                    is_private=True,
                    bot_username=bot_username,
                ),
            ])
    else:
        # In Group: NO Reviews button, only Trailer (if available)
        if details.get("trailer_url"):
            rows.append([InlineKeyboardButton("🎞 Trailer", url=details["trailer_url"])])

    # Other matching results selector (shows language code so same-name movies like Leo [TA] vs Leo [EN] are clear)
    if search_token and other_results and len(other_results) > 1:
        switch_row: list[InlineKeyboardButton] = []
        for idx, item in enumerate(other_results[:8]):
            label_title = str(item.get("title") or "Title")[:13]
            yr = item.get("year") or ""
            lang = str(item.get("language_code") or "").upper()
            type_icon = "📺" if item.get("media_type") == "tv" else ""
            prefix = "✅ " if idx == selected_idx else type_icon
            tag = f" [{lang}]" if lang else ""
            yr_txt = f" ({yr})" if yr else ""
            text = f"{prefix}{label_title}{yr_txt}{tag}"
            switch_row.append(InlineKeyboardButton(text, callback_data=f"pick:{search_token}:{idx}"))
            if len(switch_row) == 2:
                rows.append(switch_row)
                switch_row = []
        if switch_row:
            rows.append(switch_row)

    return InlineKeyboardMarkup(rows)


# Auto-delete runtime settings (stored in MongoDB settings under "auto_delete_config")
_AUTODEL_SETTINGS_KEY = "auto_delete_config"
_AUTODEL_CHOICES = (0, 300, 600, 1800)  # OFF, 5m, 10m, 30m


def _fmt_delay(seconds: int) -> str:
    s = int(seconds or 0)
    if s <= 0:
        return "OFF"
    if s < 60:
        return f"{s}s"
    return f"{s // 60}m"


async def _get_autodel_config(db: Database, config: Config) -> dict[str, Any]:
    default_grp = int(config.auto_delete_seconds or 0) or 300
    defaults = {
        "group_seconds": default_grp,
        "pm_seconds": 0,
        "delete_user_query": False,
    }
    stored = await db.get_setting(_AUTODEL_SETTINGS_KEY)
    if not isinstance(stored, dict):
        return defaults
    return {**defaults, **stored}


async def _update_autodel_config(db: Database, config: Config, updates: dict[str, Any]) -> dict[str, Any]:
    cur = await _get_autodel_config(db, config)
    cur.update(updates)
    await db.set_setting(_AUTODEL_SETTINGS_KEY, cur)
    return cur


async def _schedule_delete(message: Message, delay: int, show_deleted_notice: bool = False) -> None:
    if delay <= 0:
        return
    await asyncio.sleep(delay)
    notice = "🗑 <i>This query has been deleted. Send a movie or series name to search again!</i>"
    if show_deleted_notice:
        try:
            if message.photo or message.video or message.document:
                chat_id = message.chat.id
                await message.delete()
                await message._client.send_message(
                    chat_id=chat_id,
                    text=notice,
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                )
            else:
                await message.edit_text(
                    text=notice,
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                )
            return
        except Exception:
            pass
    try:
        await message.delete()
    except Exception:
        pass


async def _send_movie_card(
    client: Client,
    target_msg: Message,
    config: Config,
    db: Database,
    tmdb: TMDBClient,
    media_type: str,
    tmdb_id: int | str,
    search_token: str | None = None,
    other_results: list[dict[str, Any]] | None = None,
    selected_idx: int = 0,
    edit_message: bool = False,
) -> Message | None:
    details = await tmdb.get_details(media_type, tmdb_id)
    if not details:
        if not edit_message:
            return await target_msg.reply_text("❌ Could not load movie details right now. Please try again.")
        return None

    is_private = target_msg.chat.type == ChatType.PRIVATE
    bot_username = getattr(client, "me", None).username if getattr(client, "me", None) else None
    imdb_id = details.get("imdb_id")
    if imdb_id:
        embed_status = await check_embed_available(tmdb.embed_base_url, imdb_id)
        embed_available = embed_status is not False  # Treat True or None (unknown/timeout) as available
    else:
        embed_available = False
    caption = _format_movie_caption(
        details,
        config.app_brand_name,
        embed_available,
        is_private=is_private,
    )
    keyboard = _build_movie_keyboard(
        config=config,
        details=details,
        is_private=is_private,
        bot_username=bot_username,
        search_token=search_token,
        other_results=other_results,
        selected_idx=selected_idx,
        embed_available=embed_available,
    )

    autodel = await _get_autodel_config(db, config)
    del_seconds = int(autodel.get("pm_seconds") or 0) if is_private else int(autodel.get("group_seconds") or 0)
    if del_seconds > 0:
        caption += f"\n\n⏳ <i>Auto-deletes in {_fmt_delay(del_seconds)}</i>"

    poster = details.get("backdrop") or details.get("poster_lg") or details.get("poster")

    if edit_message:
        try:
            if target_msg.photo:
                return await target_msg.edit_caption(caption=caption, reply_markup=keyboard, parse_mode=ParseMode.HTML)
            return await target_msg.edit_text(text=caption, reply_markup=keyboard, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
        except RPCError:
            pass

    sent: Message | None = None
    if poster:
        try:
            sent = await target_msg.reply_photo(
                photo=poster,
                caption=caption,
                reply_markup=keyboard,
                parse_mode=ParseMode.HTML,
                quote=True,
            )
        except RPCError as exc:
            logger.debug("reply_photo failed (%s), falling back to text", exc)

    if sent is None:
        sent = await target_msg.reply_text(
            text=caption,
            reply_markup=keyboard,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            quote=True,
        )

    if sent and del_seconds > 0:
        # In PM: replace with no-thumbnail 'query deleted' notice. In Group: direct delete (no clutter).
        asyncio.create_task(_schedule_delete(sent, del_seconds, show_deleted_notice=is_private))
        if not is_private and autodel.get("delete_user_query"):
            asyncio.create_task(_schedule_delete(target_msg, del_seconds, show_deleted_notice=False))

    return sent


async def _handle_search_query(
    client: Client,
    message: Message,
    query: str,
    config: Config,
    db: Database,
    tmdb: TMDBClient,
    skip_fsub: bool = False,
) -> None:
    user = message.from_user
    if user:
        await db.upsert_user(user.id, user.first_name or "", user.username)

    # Check Force-Sub ONLY in Private Chat (PM). In groups, never nag users to subscribe;
    # they'll be asked in Bot PM / Web App when they tap 'Get Stream in Bot PM'.
    is_private = message.chat.type == ChatType.PRIVATE
    if user and is_private and not skip_fsub:
        missing = await get_missing_channels(client, user.id, config, db)
        if missing:
            kb = await build_force_sub_keyboard(client, missing, retry_payload=f"q:{query[:40]}")
            await message.reply_text(
                force_sub_text(user.first_name or "Friend"),
                reply_markup=kb,
                parse_mode=ParseMode.MARKDOWN,
                quote=True,
            )
            return

    clean_query = query.strip()
    if len(clean_query) < 2:
        return

    data = await tmdb.search_multi(clean_query, page=1)
    results = data.get("results") or []
    if not results:
        nf_msg = await message.reply_text(
            f"😔 No movies or series found for <b>{html.escape(clean_query)}</b>.\n"
            "Try checking the spelling or search inside the app!",
            parse_mode=ParseMode.HTML,
            quote=True,
        )
        if nf_msg:
            asyncio.create_task(_schedule_delete(nf_msg, 30, show_deleted_notice=False))
        return

    top = results[0]
    token = _store_search(clean_query, results, owner_user_id=user.id if user else None)
    await _send_movie_card(
        client=client,
        target_msg=message,
        config=config,
        db=db,
        tmdb=tmdb,
        media_type=top["media_type"],
        tmdb_id=top["id"],
        search_token=token,
        other_results=results,
        selected_idx=0,
    )


def register_handlers(app: Client, config: Config, db: Database, tmdb: TMDBClient) -> None:
    # ------------------------------------------------------------------
    # Force Sub listeners
    # ------------------------------------------------------------------
    @app.on_chat_join_request()
    async def on_join_request(client: Client, join_request: ChatJoinRequest) -> None:
        try:
            user = getattr(join_request, "from_user", None)
            chat = getattr(join_request, "chat", None)
            if user and chat:
                await db.save_join_request(user.id, chat.id)
                logger.info("Saved join request: user=%s chat=%s", user.id, chat.id)
        except Exception as exc:
            logger.warning("on_join_request error: %s", exc)

    @app.on_chat_member_updated()
    async def on_member_update(client: Client, update) -> None:
        try:
            new_m = getattr(update, "new_chat_member", None)
            old_m = getattr(update, "old_chat_member", None)
            new_s = getattr(new_m, "status", None)
            old_s = getattr(old_m, "status", None)
            should_purge = (
                new_s == ChatMemberStatus.BANNED
                or new_s not in (None, ChatMemberStatus.LEFT, ChatMemberStatus.BANNED)
                or (old_s not in (None, ChatMemberStatus.LEFT, ChatMemberStatus.BANNED) and new_s == ChatMemberStatus.LEFT)
            )
            if not should_purge:
                return
            user_id = getattr(getattr(new_m, "user", None), "id", None)
            chat = getattr(update, "chat", None)
            if user_id and chat:
                await db.delete_join_request(int(user_id), int(chat.id))
        except Exception as exc:
            logger.debug("on_member_update error: %s", exc)

    # ------------------------------------------------------------------
    # /start (with deep-link support)
    # ------------------------------------------------------------------
    @app.on_message(filters.command("start"))
    async def cmd_start(client: Client, message: Message) -> None:
        user = message.from_user
        if user:
            await db.upsert_user(user.id, user.first_name or "", user.username)

        args = message.command[1:] if message.command and len(message.command) > 1 else []
        payload = args[0].strip() if args else ""

        # Deep-link: /start premium
        if payload == "premium":
            await _send_premium_menu(client, message, config, db)
            return

        # Deep-link: /start watch_movie_12345 or /start watch_tv_12345
        if payload.startswith("watch_"):
            parts = payload.split("_")
            if len(parts) >= 3 and parts[1] in ("movie", "tv"):
                if user:
                    missing = await get_missing_channels(client, user.id, config, db)
                    if missing:
                        kb = await build_force_sub_keyboard(client, missing, retry_payload=payload[:45])
                        await message.reply_text(force_sub_text(user.first_name or "Friend"), reply_markup=kb)
                        return
                await _send_movie_card(client, message, config, db, tmdb, parts[1], parts[2])
                return

        # Normal welcome — do NOT check force-sub on initial /start.
        # Force-sub is checked when the user sends a movie/series query or opens the Web App.
        is_private = message.chat.type == ChatType.PRIVATE
        bot_username = getattr(client, "me", None).username if getattr(client, "me", None) else None
        open_btn = _make_watch_button(
            config,
            label=f"🍿 Open {config.app_brand_name}",
            url=config.web_app_url,
            is_private=is_private,
            bot_username=bot_username,
        )
        rows: list[list[InlineKeyboardButton]] = [[open_btn]]
        if bot_username:
            rows.append([
                InlineKeyboardButton(
                    "➕ Add Me To Your Group",
                    url=f"https://t.me/{bot_username}?startgroup=true",
                )
            ])
        rows.extend([
            [
                InlineKeyboardButton("📢 Official Channel", url="https://t.me/imoviesmagic"),
                InlineKeyboardButton("🎬 Movie Updates", url="https://t.me/+cQxPLyBRxm0wNzM9"),
            ],
            [
                InlineKeyboardButton("👥 Join Group", url="https://t.me/+t6AsfQHAiqM2NDM1"),
                InlineKeyboardButton("🤖 Bot Updates Channel", url="https://t.me/botsxp"),
            ],
        ])
        if is_private:
            rows.append([InlineKeyboardButton("👑 Go Premium (Ad-Free)", callback_data="prem:open")])
        kb = InlineKeyboardMarkup(rows)

        name = html.escape(user.first_name) if user and user.first_name else "Friend"
        inline_hint = f"@{bot_username} leo" if bot_username else "@bot leo"
        text = (
            f"🎬 <b>Welcome to {html.escape(config.app_brand_name)}, {name}!</b>\n\n"
            "Just send any movie or web series name here or in your group, "
            "and I'll give you an Rating , Reviews and Stream options 🍿.\n\n"
            f"🔎 <b>Inline Mode:</b> Type <code>{inline_hint}</code> in any chat to share movies instantly!\n\n"
            "<b>Commands:</b>\n"
            "• <code>/search &lt;name&gt;</code> — Search movies &amp; series\n"
            "• <code>/premium</code> — Go Ad-Free\n"
            "• <code>/status</code> — Check your plan\n"
            "• <code>/help</code> — How to use"
        )
        pic = random.choice(_START_PICS)
        try:
            await message.reply_photo(
                photo=pic,
                caption=text,
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
            )
        except RPCError:
            await message.reply_text(text, reply_markup=kb, parse_mode=ParseMode.HTML, disable_web_page_preview=True)

    # ------------------------------------------------------------------
    # /help
    # ------------------------------------------------------------------
    @app.on_message(filters.command("help"))
    async def cmd_help(client: Client, message: Message) -> None:
        bot_username = getattr(client, "me", None).username if getattr(client, "me", None) else ""
        inline_hint = f"@{bot_username} leo" if bot_username else "@bot leo"
        text = (
            f"❓ <b>How to use {html.escape(config.app_brand_name)}</b>\n\n"
            "1️⃣ Type any movie or TV series name in PM or in a group.\n"
            "2️⃣ Pick the exact title (with year &amp; language tag like <code>[TA]</code>, <code>[HI]</code>, <code>[EN]</code>).\n"
            "3️⃣ Tap <b>▶️ Watch Now</b> to stream, <b>📝 Reviews</b> for viewer reviews, or <b>🎞 Trailer</b>!\n\n"
            f"🔎 <b>Inline Search (Any Chat):</b>\n"
            f"Type <code>{inline_hint}</code> in any chat or group to search &amp; share movie cards directly!\n\n"
            "<b>Tips:</b>\n"
            "• Add me to your movie group so everyone can search instantly.\n"
            "• Inside the Web App you can search, filter by language, and save to My List!"
        )
        await message.reply_text(text, parse_mode=ParseMode.HTML)

    # ------------------------------------------------------------------
    # /search <query>
    # ------------------------------------------------------------------
    @app.on_message(filters.command("search"))
    async def cmd_search(client: Client, message: Message) -> None:
        query = " ".join(message.command[1:]).strip() if message.command else ""
        if not query:
            await message.reply_text("Usage: <code>/search Avengers</code>", parse_mode=ParseMode.HTML)
            return
        await _handle_search_query(client, message, query, config, db, tmdb)

    # ------------------------------------------------------------------
    # /premium & Multi-Plan Payments (1m / 3m / 6m — Stars, Razorpay, PayPal)
    # ------------------------------------------------------------------
    _bg_pay_tasks: set[asyncio.Task[Any]] = set()

    def _track_bg_task(coro: Any) -> None:
        task = asyncio.create_task(coro)
        _bg_pay_tasks.add(task)
        task.add_done_callback(_bg_pay_tasks.discard)

    async def _delete_checkout_post(rec: dict[str, Any] | None) -> None:
        meta = (rec or {}).get("metadata") or {}
        cid, mid = meta.get("post_chat_id"), meta.get("post_message_id")
        if cid and mid:
            try:
                await app.delete_messages(int(cid), int(mid))
            except Exception:
                pass

    async def _notify_activation(rec: dict[str, Any], until_ts: float) -> None:
        uid = int(rec["user_id"])
        days = int(rec.get("days") or config.premium_days)
        plan_lbl = str(rec.get("plan_label") or f"{days} Days")
        gw = str(rec.get("gateway") or "payment").lower()
        amt = float(rec.get("amount") or 0)
        if gw == "paypal":
            amt_str = f"${format_usd(amt)} USD (PayPal)"
            gw_badge = f"PayPal ${format_usd(amt)}"
        elif gw == "stars":
            amt_str = f"{int(amt)} ⭐ Telegram Stars"
            gw_badge = f"{int(amt)} Stars"
        elif gw in ("razorpay_qr", "razorpay_upiqr"):
            amt_str = f"₹{int(amt)} (Razorpay UPI QR)"
            gw_badge = f"Razorpay QR ₹{int(amt)}"
        else:
            amt_str = f"₹{int(amt)} (Razorpay Link)"
            gw_badge = f"Razorpay ₹{int(amt)}"

        msg_txt = (
            f"🎉 <b>Welcome to {html.escape(config.app_brand_name)} Premium!</b>\n\n"
            f"• <b>Plan:</b> {html.escape(plan_lbl)} ({days} Days Ad-Free)\n"
            f"• <b>Paid:</b> {amt_str}\n"
            f"• <b>Valid Until:</b> {format_expiry_ist(until_ts)}\n\n"
            "All ads inside the Web App are now disabled for you! 🍿"
        )
        try:
            await app.send_message(uid, msg_txt, parse_mode=ParseMode.HTML)
        except Exception:
            pass
        for adm_id in config.admins:
            try:
                await app.send_message(
                    int(adm_id),
                    f"💰 <b>New Premium Payment ({gw_badge} • {html.escape(plan_lbl)})</b>\n"
                    f"User: <code>{uid}</code> (@{rec.get('username') or 'none'})\n"
                    f"Ref: <code>{rec.get('pay_ref')}</code>",
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                pass

    def _start_gateway_poller_and_cleanup(pay_ref: str, chat_id: int, message_id: int) -> None:
        async def _poll() -> None:
            checks = max(1, PAYMENT_SESSION_TTL // 10)
            for _ in range(checks):
                await asyncio.sleep(10)
                rec = await db.get_payment_record(pay_ref)
                if not rec or rec.get("status") != "pending":
                    return
                res = await verify_and_fulfill_gateway_payment(config, db, pay_ref, ignore_expiry=True)
                out = res.get("outcome")
                if out == "paid":
                    await _delete_checkout_post(res.get("record"))
                    await _notify_activation(res["record"], float(res["until_ts"]))
                    return
                if out in ("already_paid", "duplicate", "cancelled", "not_found"):
                    return
            rec = await db.get_payment_record(pay_ref)
            if rec and rec.get("status") == "pending":
                await db.cancel_payment_record(pay_ref)
                await _delete_checkout_post(rec)
                try:
                    await app.send_message(
                        int(chat_id),
                        "⌛ <b>Payment session expired (15 min).</b>\nTap /premium anytime to start a new checkout.",
                        parse_mode=ParseMode.HTML,
                    )
                except Exception:
                    pass

        _track_bg_task(_poll())

    def _build_plan_gateway_kb(plan: dict[str, Any], pay_cfg: dict[str, Any]) -> InlineKeyboardMarkup:
        pid = plan["plan_id"]
        rows: list[list[InlineKeyboardButton]] = []
        rzp_master = pay_cfg.get("razorpay_enabled", True) and is_razorpay_configured(config)
        if rzp_master and pay_cfg.get("rzp_qr_enabled", True):
            rows.append([InlineKeyboardButton(
                f"📱 Instant UPI QR (Scan & Pay ₹{int(plan['price_inr'])})",
                callback_data=f"prem:pay:rzp_qr:{pid}",
            )])
        if rzp_master and pay_cfg.get("rzp_link_enabled", True):
            rows.append([InlineKeyboardButton(
                f"💳 Cards / GPay / NetBanking Link (₹{int(plan['price_inr'])})",
                callback_data=f"prem:pay:rzp:{pid}",
            )])
        row_intl: list[InlineKeyboardButton] = []
        if pay_cfg.get("paypal_enabled", True) and is_paypal_configured(config):
            row_intl.append(InlineKeyboardButton(
                f"🅿️ PayPal (${format_usd(plan['price_usd'])})",
                callback_data=f"prem:pay:paypal:{pid}",
            ))
        if pay_cfg.get("stars_enabled", True):
            row_intl.append(InlineKeyboardButton(
                f"⭐ {int(plan['stars'])} Stars",
                callback_data=f"prem:pay:stars:{pid}",
            ))
        if row_intl:
            rows.append(row_intl)
        rows.append([InlineKeyboardButton("🔙 Back to Plans", callback_data="prem:home")])
        return InlineKeyboardMarkup(rows)

    @app.on_message(filters.command("premium"))
    async def cmd_premium(client: Client, message: Message) -> None:
        if message.from_user:
            await db.upsert_user(message.from_user.id, message.from_user.first_name or "", message.from_user.username)
        await _send_premium_menu(client, message, config, db)

    @app.on_message(filters.command("status"))
    async def cmd_status(client: Client, message: Message) -> None:
        user = message.from_user
        if not user:
            return
        await db.upsert_user(user.id, user.first_name or "", user.username)
        is_prem = await db.is_user_premium(user.id)
        profile = await db.get_user_profile(user.id) or {}
        if is_prem:
            until_txt = format_expiry_ist(profile.get("premium_until"))
            text = (
                f"👑 <b>Account Status: PREMIUM</b>\n\n"
                f"• <b>User ID:</b> <code>{user.id}</code>\n"
                f"• <b>Ads:</b> Disabled (100% Ad-Free ✅)\n"
                f"• <b>Valid Until:</b> <b>{until_txt}</b>"
            )
            await message.reply_text(text, parse_mode=ParseMode.HTML)
        else:
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("👑 Upgrade to Premium", callback_data="prem:open")],
            ])
            text = (
                f"⚪ <b>Account Status: FREE</b>\n\n"
                f"• <b>User ID:</b> <code>{user.id}</code>\n"
                f"• <b>Plan:</b> Free (with ads)\n\n"
                "Upgrade anytime for 100% ad-free streaming!"
            )
            await message.reply_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)

    @app.on_callback_query(filters.regex(r"^prem:"))
    async def cb_premium(client: Client, query: CallbackQuery) -> None:
        user = query.from_user
        if not user:
            await query.answer()
            return
        pay_cfg = await get_payment_config(db)
        parts = query.data.split(":")
        action = parts[1] if len(parts) > 1 else ""

        if action == "open":
            await query.answer()
            await _send_premium_menu(client, query.message, config, db, user=user)
            return

        if action == "home":
            await query.answer()
            await _send_premium_menu(client, query.message, config, db, user=user, edit_message=True)
            return

        if action == "plan" and len(parts) >= 3:
            if not pay_cfg.get("enabled", True):
                await query.answer("Payments are temporarily paused by admin.", show_alert=True)
                return
            plan = await get_plan_by_id(db, config, parts[2], enabled_only=True)
            if not plan:
                await query.answer("This plan is currently unavailable.", show_alert=True)
                return
            kb = _build_plan_gateway_kb(plan, pay_cfg)
            if len(kb.inline_keyboard) <= 1:
                await query.answer("No payment gateway is enabled/configured right now.", show_alert=True)
                return
            price_parts = []
            if pay_cfg.get("razorpay_enabled", True) and is_razorpay_configured(config):
                price_parts.append(f"<b>₹{int(plan['price_inr'])}</b>")
            if pay_cfg.get("stars_enabled", True):
                price_parts.append(f"<b>{int(plan['stars'])} ⭐</b>")
            if pay_cfg.get("paypal_enabled", True) and is_paypal_configured(config):
                price_parts.append(f"<b>${format_usd(plan['price_usd'])} USD</b>")
            txt = (
                f"👑 <b>{html.escape(config.app_brand_name)} — {html.escape(plan['label'])} Plan</b>\n\n"
                f"• <b>Duration:</b> {int(plan['days'])} Days Ad-Free\n"
                f"• <b>Price:</b> {' / '.join(price_parts) or 'Select below'}\n\n"
                "👇 <b>Choose your Payment Method:</b>"
            )
            await query.answer()
            try:
                await query.message.edit_text(txt, reply_markup=kb, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
            except RPCError:
                await query.message.reply_text(txt, reply_markup=kb, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
            return

        # Support both new prem:pay:<gw>:<pid> and legacy prem:stars / prem:rzp / prem:rzp_qr buttons
        gw = ""
        pid = "1m"
        if action == "pay" and len(parts) >= 4:
            gw, pid = parts[2], parts[3]
        elif action in ("stars", "rzp", "rzp_qr"):
            gw, pid = action, "1m"

        if gw in ("stars", "rzp", "rzp_qr", "paypal"):
            if not pay_cfg.get("enabled", True):
                await query.answer("Payments are currently disabled.", show_alert=True)
                return
            plan = await get_plan_by_id(db, config, pid, enabled_only=True)
            if not plan:
                await query.answer("This plan is unavailable.", show_alert=True)
                return

            if gw == "stars":
                if not pay_cfg.get("stars_enabled", True):
                    await query.answer("Stars payment is currently disabled.", show_alert=True)
                    return
                if LabeledPrice is None or not hasattr(client, "send_invoice"):
                    await query.answer("Stars checkout unavailable on this runtime.", show_alert=True)
                    return
                stars_amt = int(plan["stars"])
                days = int(plan["days"])
                pay_ref = f"STR_{uuid.uuid4().hex[:10].upper()}"
                await db.create_payment_record({
                    "pay_ref": pay_ref,
                    "user_id": int(user.id),
                    "username": user.username or "",
                    "first_name": user.first_name or "",
                    "gateway": "stars",
                    "gateway_ref": pay_ref,
                    "plan_id": plan["plan_id"],
                    "plan_label": plan["label"],
                    "amount": float(stars_amt),
                    "currency": "XTR",
                    "days": days,
                    "status": "pending",
                    "created_at": time.time(),
                })
                await query.answer("Opening Stars checkout...")
                try:
                    await client.send_invoice(
                        chat_id=user.id,
                        title=f"{config.app_brand_name} {plan['label']} ({days} Days)",
                        description=f"Unlock {days} days of Ad-Free streaming inside {config.app_brand_name}!",
                        payload=f"prem:{pay_ref}",
                        currency="XTR",
                        prices=[LabeledPrice(f"{plan['label']} Premium", stars_amt)],
                    )
                except Exception as exc:
                    logger.warning("Stars send_invoice failed: %s", exc)
                    await query.message.reply_text("❌ Could not open Telegram Stars checkout. Please try again.")
                return

            sup_line = f"\n💬 <b>Support:</b> @{config.support_username}" if config.support_username else ""

            if gw == "rzp_qr":
                if not pay_cfg.get("razorpay_enabled", True) or not pay_cfg.get("rzp_qr_enabled", True):
                    await query.answer("UPI QR payment is currently disabled.", show_alert=True)
                    return
                if not is_razorpay_configured(config):
                    await query.answer("Razorpay is not configured.", show_alert=True)
                    return
                await query.answer("⏳ Generating Instant UPI QR...")
                wait_msg = await query.message.reply_text("⏳ <i>Creating Instant UPI QR code...</i>", parse_mode=ParseMode.HTML)
                qr = await create_razorpay_upi_qr(config, db, user.id, user.first_name or "", user.username or "", plan=plan)
                if not qr:
                    try:
                        await wait_msg.edit_text("❌ Could not generate UPI QR right now. Please try Card/Link or retry.")
                    except RPCError:
                        pass
                    return
                qr_bio = io.BytesIO(qr["qr_bytes"])
                qr_bio.name = f"upi_qr_{qr['pay_ref']}.png"
                qr_bio.seek(0)
                nav_rows = [
                    [InlineKeyboardButton("✅ I Have Paid — Verify", callback_data=f"prem:chk:{qr['pay_ref']}")],
                ]
                footer_row = [InlineKeyboardButton("❌ Cancel", callback_data=f"prem:cancel:{qr['pay_ref']}")]
                if config.support_username:
                    footer_row.insert(0, InlineKeyboardButton("💬 Support", url=f"https://t.me/{config.support_username}"))
                nav_rows.append(footer_row)
                caption = (
                    f"👑 <b>{html.escape(config.app_brand_name)} — {html.escape(plan['label'])} ({int(plan['days'])} Days)</b>\n"
                    f"💰 <b>Amount:</b> <code>₹{int(plan['price_inr'])}</code>\n"
                    f"🔑 <b>Ref:</b> <code>{qr['pay_ref']}</code>\n\n"
                    "<b>➡️ Pay using UPI QR (Scan &amp; Pay)</b>\n"
                    "1️⃣ Save / Screenshot this QR code.\n"
                    f"2️⃣ Open GPay / PhonePe / Paytm / BHIM &amp; pay exact <b>₹{int(plan['price_inr'])}</b>.\n"
                    "3️⃣ Premium activates <b>automatically in ~10s</b> (or tap <b>✅ I Have Paid — Verify</b>).\n\n"
                    f"⏳ <i>QR auto-expires &amp; deletes in 15 minutes.</i>{sup_line}"
                )
                try:
                    await wait_msg.delete()
                except Exception:
                    pass
                post = await query.message.reply_photo(
                    photo=qr_bio,
                    caption=caption,
                    reply_markup=InlineKeyboardMarkup(nav_rows),
                    parse_mode=ParseMode.HTML,
                )
                await db.update_payment_metadata(qr["pay_ref"], {"post_chat_id": post.chat.id, "post_message_id": post.id})
                _start_gateway_poller_and_cleanup(qr["pay_ref"], post.chat.id, post.id)
                return

            if gw == "rzp":
                if not pay_cfg.get("razorpay_enabled", True):
                    await query.answer("UPI/Card payment is currently disabled.", show_alert=True)
                    return
                if not is_razorpay_configured(config):
                    await query.answer("Razorpay is not configured.", show_alert=True)
                    return
                await query.answer("Creating Razorpay link...")
                link = await create_razorpay_link(config, db, user.id, user.first_name or "", user.username or "", plan=plan)
                if not link:
                    await query.message.reply_text("❌ Could not create Razorpay payment link right now. Please try again.")
                    return
                nav_rows: list[list[InlineKeyboardButton]] = [
                    [InlineKeyboardButton(f"💳 Pay ₹{int(plan['price_inr'])} (UPI / GPay / Card)", url=link["short_url"])],
                    [InlineKeyboardButton("🔄 I've Paid — Verify", callback_data=f"prem:chk:{link['pay_ref']}")],
                ]
                footer_row = [InlineKeyboardButton("❌ Cancel", callback_data=f"prem:cancel:{link['pay_ref']}")]
                if config.support_username:
                    footer_row.insert(0, InlineKeyboardButton("💬 Support", url=f"https://t.me/{config.support_username}"))
                nav_rows.append(footer_row)
                post = await query.message.reply_text(
                    f"👑 <b>{html.escape(config.app_brand_name)} — {html.escape(plan['label'])} (₹{int(plan['price_inr'])})</b>\n\n"
                    f"1️⃣ Tap <b>Pay ₹{int(plan['price_inr'])}</b> to pay via UPI / GPay / PhonePe / Card.\n"
                    "2️⃣ Premium activates automatically (or tap <b>🔄 I've Paid — Verify</b>).\n\n"
                    f"⏳ <i>Valid for 15 minutes.</i> • 🔖 Ref: <code>{link['pay_ref']}</code>{sup_line}",
                    reply_markup=InlineKeyboardMarkup(nav_rows),
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                )
                await db.update_payment_metadata(link["pay_ref"], {"post_chat_id": post.chat.id, "post_message_id": post.id})
                _start_gateway_poller_and_cleanup(link["pay_ref"], post.chat.id, post.id)
                return

            if gw == "paypal":
                if not pay_cfg.get("paypal_enabled", True):
                    await query.answer("PayPal payment is currently disabled.", show_alert=True)
                    return
                if not is_paypal_configured(config):
                    await query.answer("PayPal is not configured.", show_alert=True)
                    return
                await query.answer("Creating PayPal checkout...")
                wait_msg = await query.message.reply_text("⏳ <i>Generating PayPal checkout link... Please wait.</i>", parse_mode=ParseMode.HTML)
                order = await create_paypal_order(config, db, user.id, user.first_name or "", user.username or "", plan=plan)
                if not order:
                    try:
                        await wait_msg.edit_text("❌ Could not create PayPal order right now. Please try again.")
                    except RPCError:
                        pass
                    return
                usd_str = format_usd(plan["price_usd"])
                nav_rows = [
                    [InlineKeyboardButton(f"🅿️ Open PayPal to Pay (${usd_str} USD)", url=order["approve_url"])],
                    [InlineKeyboardButton("🔄 I've Paid — Verify", callback_data=f"prem:chk:{order['pay_ref']}")],
                ]
                footer_row = [InlineKeyboardButton("❌ Cancel", callback_data=f"prem:cancel:{order['pay_ref']}")]
                if config.support_username:
                    footer_row.insert(0, InlineKeyboardButton("💬 Support", url=f"https://t.me/{config.support_username}"))
                nav_rows.append(footer_row)
                try:
                    await wait_msg.delete()
                except Exception:
                    pass
                post = await query.message.reply_text(
                    f"🅿️ <b>Pay with PayPal — {html.escape(config.app_brand_name)} {html.escape(plan['label'])}</b>\n\n"
                    f"• <b>Plan:</b> {html.escape(plan['label'])} ({int(plan['days'])} Days)\n"
                    f"• <b>Amount:</b> <code>${usd_str} USD</code>\n"
                    f"• <b>Ref:</b> <code>{order['pay_ref']}</code>\n\n"
                    "1️⃣ Tap <b>🅿️ Open PayPal to Pay</b> and approve in browser.\n"
                    "2️⃣ Premium activates automatically (or tap <b>🔄 I've Paid — Verify</b>).\n\n"
                    f"⏳ <i>Valid for 15 minutes.</i>{sup_line}",
                    reply_markup=InlineKeyboardMarkup(nav_rows),
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                )
                await db.update_payment_metadata(order["pay_ref"], {"post_chat_id": post.chat.id, "post_message_id": post.id})
                _start_gateway_poller_and_cleanup(order["pay_ref"], post.chat.id, post.id)
                return

        elif action in ("chk", "rzp_chk") and len(parts) >= 3:
            pay_ref = parts[2].strip()
            res = await verify_and_fulfill_gateway_payment(config, db, pay_ref)
            out = res.get("outcome")
            if out == "not_found":
                await query.answer("Payment record not found.", show_alert=True)
            elif out == "in_flight":
                await query.answer("⏳ Verification already in progress...", show_alert=True)
            elif out in ("already_paid", "duplicate"):
                await _delete_checkout_post(res.get("record"))
                await query.answer("✅ Payment already confirmed!", show_alert=True)
            elif out == "cancelled":
                await query.answer("Payment session was cancelled.", show_alert=True)
            elif out == "expired":
                await _delete_checkout_post(res.get("record"))
                await query.answer("⌛ Payment session expired. Run /premium again.", show_alert=True)
            elif out == "paid":
                await _delete_checkout_post(res.get("record"))
                await query.answer("🎉 Premium Activated!", show_alert=True)
                await _notify_activation(res["record"], float(res["until_ts"]))
            else:
                await query.answer(
                    f"⏳ Payment not received yet (status: {res.get('status', 'pending')}). Complete payment & retry!",
                    show_alert=True,
                )
            return

        elif action == "cancel" and len(parts) >= 3:
            pay_ref = parts[2].strip()
            rec = await db.get_payment_record(pay_ref)
            if not rec:
                await query.answer("Session not found.", show_alert=True)
                return
            if int(rec.get("user_id") or 0) != int(user.id):
                await query.answer("Not your checkout session.", show_alert=True)
                return
            await db.cancel_payment_record(pay_ref)
            await query.answer("Checkout cancelled.")
            if getattr(query.message, "photo", None):
                try:
                    await query.message.delete()
                except Exception:
                    pass
                await query.message.reply_text("❌ Payment cancelled. Use /premium anytime to subscribe.")
            else:
                try:
                    await query.message.edit_text("❌ Payment cancelled. Use /premium anytime to subscribe.")
                except RPCError:
                    pass
            return

    @app.on_pre_checkout_query()
    async def on_pre_checkout(client: Client, pre_checkout_query) -> None:
        try:
            payload = str(getattr(pre_checkout_query, "invoice_payload", "") or "")
            if payload.startswith("prem:"):
                await pre_checkout_query.answer(ok=True)
            else:
                await pre_checkout_query.answer(ok=False, error_message="Invalid invoice payload.")
        except Exception as exc:
            logger.warning("on_pre_checkout error: %s", exc)

    @app.on_message(filters.successful_payment)
    async def on_successful_payment(client: Client, message: Message) -> None:
        sp = getattr(message, "successful_payment", None)
        user = message.from_user
        if not sp or not user:
            return
        payload = str(getattr(sp, "invoice_payload", "") or "")
        if not payload.startswith("prem:"):
            return
        pay_ref = payload.split(":", 1)[1].strip()
        charge_id = str(getattr(sp, "telegram_payment_charge_id", "") or pay_ref)
        claimed = await db.claim_payment_record(pay_ref, charge_id)
        if not claimed:
            return
        rec = await db.get_payment_record(pay_ref) or {}
        plan_days = int(rec.get("days") or config.premium_days)
        until_ts = await db.grant_premium(user.id, plan_days, "stars", charge_id)
        rec_full = {
            **rec,
            "pay_ref": pay_ref,
            "user_id": int(user.id),
            "username": user.username or rec.get("username") or "",
            "gateway": "stars",
            "days": plan_days,
            "amount": rec.get("amount") or config.premium_price_stars,
        }
        await _notify_activation(rec_full, until_ts)

    # ------------------------------------------------------------------
    # Admin: /admin, /stats, /broadcast, /embed, /setembed, /grantprem
    # ------------------------------------------------------------------
    @app.on_message(filters.command("grantprem"))
    async def cmd_grantprem(client: Client, message: Message) -> None:
        user = message.from_user
        if not user or user.id not in config.admins:
            return
        args = message.command[1:] if message.command and len(message.command) > 1 else []
        if not args or not args[0].isdigit():
            await message.reply_text("Usage: <code>/grantprem &lt;user_id&gt; [days]</code>", parse_mode=ParseMode.HTML)
            return
        target_uid = int(args[0])
        days = int(args[1]) if len(args) > 1 and args[1].isdigit() else config.premium_days
        until_ts = await db.grant_premium(target_uid, days=days, source="admin", payment_id=f"ADM_{user.id}")
        await message.reply_text(
            f"✅ Granted <b>{days} days</b> Premium to <code>{target_uid}</code>\n"
            f"Valid until: <b>{format_expiry_ist(until_ts)}</b>",
            parse_mode=ParseMode.HTML,
        )

    @app.on_message(filters.command("revokeprem"))
    async def cmd_revokeprem(client: Client, message: Message) -> None:
        user = message.from_user
        if not user or user.id not in config.admins:
            return
        args = message.command[1:] if message.command and len(message.command) > 1 else []
        if not args or not args[0].isdigit():
            await message.reply_text("Usage: <code>/revokeprem &lt;user_id&gt;</code>", parse_mode=ParseMode.HTML)
            return
        target_uid = int(args[0])
        if db._db is not None:
            await db._db.users.update_one(
                {"user_id": target_uid},
                {"$set": {"is_premium": False, "premium_until": 0}},
            )
        if target_uid in db._users_mem:
            db._users_mem[target_uid]["is_premium"] = False
            db._users_mem[target_uid]["premium_until"] = 0
        await message.reply_text(f"✅ Revoked Premium from <code>{target_uid}</code>.", parse_mode=ParseMode.HTML)

    @app.on_message(filters.command("setplan"))
    async def cmd_setplan(client: Client, message: Message) -> None:
        user = message.from_user
        if not user or user.id not in config.admins:
            return
        args = message.command[1:] if message.command and len(message.command) > 1 else []
        if len(args) < 4 or args[0].lower() not in ("1m", "3m", "6m"):
            await message.reply_text(
                "Usage: <code>/setplan &lt;1m|3m|6m&gt; &lt;inr&gt; &lt;stars&gt; &lt;usd&gt; [days]</code>\n"
                "Example: <code>/setplan 1m 99 69 2.0 30</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        pid = args[0].lower()
        try:
            updates: dict[str, Any] = {
                "price_inr": max(1, int(args[1])),
                "stars": max(1, int(args[2])),
                "price_usd": max(0.5, float(args[3])),
            }
            if len(args) >= 5:
                updates["days"] = max(1, int(args[4]))
        except ValueError:
            await message.reply_text("❌ Invalid numbers. Example: <code>/setplan 3m 249 179 5.0 90</code>", parse_mode=ParseMode.HTML)
            return
        updated = await update_premium_plan(db, config, pid, updates)
        if not updated:
            await message.reply_text("❌ Plan not found.")
            return
        await message.reply_text(
            f"✅ <b>Plan {html.escape(updated['label'])} Updated!</b>\n"
            f"• <b>Days:</b> {int(updated['days'])}\n"
            f"• <b>Price:</b> ₹{int(updated['price_inr'])} | {int(updated['stars'])} ⭐ | ${format_usd(updated['price_usd'])} USD",
            parse_mode=ParseMode.HTML,
        )

    @app.on_message(filters.command("setadtimer"))
    async def cmd_setadtimer(client: Client, message: Message) -> None:
        user = message.from_user
        if not user or user.id not in config.admins:
            return
        args = message.command[1:] if message.command and len(message.command) > 1 else []
        if len(args) < 2:
            await message.reply_text(
                "Usage: <code>/setadtimer &lt;first_min&gt; &lt;repeat_min&gt;</code>\n"
                "Example: <code>/setadtimer 5 15</code> (1st ad 5m after opening player, repeat every 15m)",
                parse_mode=ParseMode.HTML,
            )
            return
        try:
            first_sec = max(30, int(round(float(args[0]) * 60)))
            repeat_sec = max(60, int(round(float(args[1]) * 60)))
        except ValueError:
            await message.reply_text("❌ Invalid numbers. Example: <code>/setadtimer 5 15</code>", parse_mode=ParseMode.HTML)
            return
        await update_monetag_config(db, config, {
            "player_timer_enabled": True,
            "player_first_ad_seconds": first_sec,
            "player_repeat_ad_seconds": repeat_sec,
        })
        await message.reply_text(
            "✅ <b>Player Ad Timer Updated!</b>\n"
            f"• <b>1st Ad After Video Opens:</b> {format_ad_timer_label(first_sec)}\n"
            f"• <b>Repeat Interval:</b> {format_ad_timer_label(repeat_sec)}",
            parse_mode=ParseMode.HTML,
        )

    @app.on_message(filters.command("setforce"))
    async def cmd_setforce(client: Client, message: Message) -> None:
        user = message.from_user
        if not user or user.id not in config.admins:
            return
        args = message.command[1:] if message.command and len(message.command) > 1 else []
        if not args:
            await message.reply_text(
                "Usage: <code>/setforce -1001234567890 https://t.me/+invite</code>\n"
                "Or public: <code>/setforce @channelname</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        ch = args[0].strip()
        inv = args[1].strip() if len(args) > 1 else ""
        await update_fsub_config(db, config, {"channels": [ch], "invite_urls": [inv] if inv else []})
        await message.reply_text(
            f"✅ <b>Force-Sub Channel Updated Live!</b>\n• Channel: <code>{html.escape(ch)}</code>\n• Invite: <code>{html.escape(inv or 'Auto')}</code>",
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )

    async def _build_admin_panel() -> tuple[str, InlineKeyboardMarkup]:
        users_count = await db.count_users()
        prem_count = await db.count_premium_users()
        ads = await get_monetag_config(db, config)
        pay_cfg = await get_payment_config(db)
        fsub = await get_fsub_config(db, config)
        cache = tmdb.cache_stats()
        mongo_status = "Connected" if db.is_mongo_connected else "In-Memory Fallback"
        ads_state = "ON" if ads["enabled"] else "OFF"
        rew_state = f"ON ({REWARDED_MODE_LABELS.get(ads['rewarded_mode'], ads['rewarded_mode'])})" if ads["rewarded_enabled"] else "OFF"
        pt_on = bool(ads.get("player_timer_enabled", True))
        pt_first = format_ad_timer_label(int(ads.get("player_first_ad_seconds") or 300))
        pt_rep = format_ad_timer_label(int(ads.get("player_repeat_ad_seconds") or 900))
        pt_state = f"ON ({pt_first} → {pt_rep})" if pt_on else "OFF"
        inapp_state = f"ON (cap {format_capping_label(ads['inapp_capping'])})" if ads["inapp_enabled"] else "OFF"
        pay_state = "ON" if pay_cfg["enabled"] else "OFF"
        fsub_state = f"ON ({len(fsub.get('channels') or [])} ch)" if fsub.get("enabled", True) else "OFF"
        autodel = await _get_autodel_config(db, config)
        ad_grp = _fmt_delay(autodel.get("group_seconds", 0))
        ad_pm = _fmt_delay(autodel.get("pm_seconds", 0))
        text = (
            f"🛠 <b>{html.escape(config.app_brand_name)} Admin Panel</b>\n\n"
            f"👥 <b>Total Users:</b> {users_count} • 👑 <b>Premium:</b> {prem_count}\n"
            f"🗄 <b>Database:</b> {mongo_status}\n"
            f"⚡ <b>TMDB Cache:</b> {cache['entries']} entries\n"
            f"🔗 <b>Embed URL:</b> <code>{html.escape(tmdb.embed_base_url)}</code>\n\n"
            f"📢 <b>Monetag Ads:</b> {ads_state}\n"
            f"   • Play Gate (Rewarded): {rew_state}\n"
            f"   • Player Watch Timer: {pt_state}\n"
            f"   • In-App Interstitial: {inapp_state}\n"
            f"💳 <b>Payments:</b> {pay_state} ({config.premium_price_stars}⭐ / ₹{config.premium_price_inr} / ${format_usd(config.premium_price_usd)} • 1m/3m/6m)\n"
            f"🔒 <b>Force Sub:</b> {fsub_state}\n"
            f"🗑 <b>Auto-Delete:</b> Group {ad_grp} • PM {ad_pm}\n\n"
            "<b>Commands:</b> <code>/stats</code> • <code>/broadcast</code> • <code>/embed</code> • <code>/setembed</code> • <code>/setforce</code> • <code>/setadtimer</code> • <code>/setplan</code> • <code>/grantprem</code> • <code>/revokeprem</code>"
        )
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("📢 Monetag Ads", callback_data="adm:ads"),
                InlineKeyboardButton("💳 Payments", callback_data="adm:pay"),
            ],
            [
                InlineKeyboardButton("🔒 Force Sub", callback_data="adm:fsub"),
                InlineKeyboardButton("🔗 Embed URL", callback_data="adm:embed_menu"),
            ],
            [
                InlineKeyboardButton("🗑 Auto-Delete", callback_data="adm:autodel"),
                InlineKeyboardButton("🔄 Refresh", callback_data="adm:refresh"),
            ],
            [
                InlineKeyboardButton("📣 Broadcast Guide", callback_data="adm:bc_help"),
            ],
        ])
        return text, kb

    async def _build_autodel_panel() -> tuple[str, InlineKeyboardMarkup]:
        ad = await _get_autodel_config(db, config)
        grp_lbl = _fmt_delay(ad.get("group_seconds", 0))
        pm_lbl = _fmt_delay(ad.get("pm_seconds", 0))
        uq_on = bool(ad.get("delete_user_query", False))
        text = (
            "🗑 <b>Auto-Delete Settings</b>\n\n"
            f"• <b>Group Replies:</b> <b>{grp_lbl}</b>\n"
            f"• <b>PM Replies:</b> <b>{pm_lbl}</b>\n"
            f"• <b>Delete User Query (Group):</b> {'🟢 ON' if uq_on else '🔴 OFF'}\n\n"
            "<i>Note: Bot needs 'Delete Messages' admin permission in groups to delete user queries.</i>"
        )
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton(f"Group: {grp_lbl}", callback_data="adm:ad_grp"),
                InlineKeyboardButton(f"PM: {pm_lbl}", callback_data="adm:ad_pm"),
            ],
            [InlineKeyboardButton(f"Delete User Query: {'ON ✅' if uq_on else 'OFF ❌'}", callback_data="adm:ad_uq")],
            [InlineKeyboardButton("⬅️ Back to Admin", callback_data="adm:refresh")],
        ])
        return text, kb

    async def _build_fsub_panel() -> tuple[str, InlineKeyboardMarkup]:
        fsub = await get_fsub_config(db, config)
        ch_list = fsub.get("channels") or []
        ch_txt = "\n".join(f"   • <code>{html.escape(str(c))}</code>" for c in ch_list) if ch_list else "   • <i>None configured</i>"
        text = (
            "🔒 <b>Force Subscribe Settings</b>\n\n"
            f"• <b>Status:</b> {'🟢 ON' if fsub.get('enabled', True) else '🔴 OFF'}\n"
            f"• <b>Check Admins Too:</b> {'🟢 YES' if fsub.get('check_admins', True) else '🔴 NO (Admins Bypass)'}\n"
            f"• <b>Channels:</b>\n{ch_txt}\n\n"
            "Change channel live:\n<code>/setforce -100xxxx https://t.me/+invite</code>"
        )
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton(f"Force Sub: {'ON ✅' if fsub.get('enabled', True) else 'OFF ❌'}", callback_data="adm:fsub_toggle")],
            [InlineKeyboardButton(f"Check Admins: {'ON ✅' if fsub.get('check_admins', True) else 'OFF ❌'}", callback_data="adm:fsub_adm")],
            [InlineKeyboardButton("⬅️ Back to Admin", callback_data="adm:refresh")],
        ])
        return text, kb

    async def _build_embed_panel() -> tuple[str, InlineKeyboardMarkup]:
        text = (
            "🔗 <b>Embed Player URL Settings</b>\n\n"
            f"• <b>Active URL:</b> <code>{html.escape(tmdb.embed_base_url)}</code>\n"
            f"• <b>Auto-Monitor Interval:</b> every {config.embed_check_interval_minutes} min\n"
            f"• <b>Test IMDb ID:</b> <code>{html.escape(config.embed_monitor_test_id)}</code>\n\n"
            "To update URL live (no redeploy needed):\n"
            "<code>/setembed https://new-domain.com</code>"
        )
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🔍 Check URL Now", callback_data="adm:check_embed")],
            [InlineKeyboardButton("⬅️ Back to Admin", callback_data="adm:refresh")],
        ])
        return text, kb

    async def _build_ads_panel() -> tuple[str, InlineKeyboardMarkup]:
        ads = await get_monetag_config(db, config)
        mode_lbl = REWARDED_MODE_LABELS.get(ads["rewarded_mode"], ads["rewarded_mode"])
        cap_lbl = format_capping_label(ads["inapp_capping"])
        pt_on = bool(ads.get("player_timer_enabled", True))
        first_lbl = format_ad_timer_label(int(ads.get("player_first_ad_seconds") or 300))
        rep_lbl = format_ad_timer_label(int(ads.get("player_repeat_ad_seconds") or 900))
        text = (
            "📢 <b>Monetag Ads Settings (Telegram Mini App)</b>\n\n"
            f"• <b>Zone ID:</b> <code>{html.escape(str(ads['zone_id']))}</code>\n"
            f"• <b>Master Ads:</b> {'🟢 ON' if ads['enabled'] else '🔴 OFF'}\n"
            f"• <b>Play Gate (Rewarded):</b> {'🟢 ON' if ads['rewarded_enabled'] else '🔴 OFF'} (<b>{mode_lbl}</b>)\n"
            f"• <b>Player Watch Timer:</b> {'🟢 ON' if pt_on else '🔴 OFF'}\n"
            f"   ↳ <b>1st Ad After Open:</b> <b>{first_lbl}</b> • <b>Repeat:</b> <b>{rep_lbl}</b>\n"
            f"• <b>Legacy In-App SDK:</b> {'🟢 ON' if ads['inapp_enabled'] else '🔴 OFF'} ({ads['inapp_frequency']} ads / {cap_lbl})\n\n"
            "<i>Custom timer:</i> <code>/setadtimer &lt;first_min&gt; &lt;repeat_min&gt;</code>\n"
            "<i>Note: Rewarded Popup is permanently disabled. Premium users skip all ads.</i>"
        )
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton(f"Master Ads: {'ON ✅' if ads['enabled'] else 'OFF ❌'}", callback_data="adm:ads_master")],
            [
                InlineKeyboardButton(f"Play Gate: {'ON ✅' if ads['rewarded_enabled'] else 'OFF ❌'}", callback_data="adm:ads_rew"),
                InlineKeyboardButton(f"Gate Mode: {mode_lbl}", callback_data="adm:ads_rew_mode"),
            ],
            [
                InlineKeyboardButton(f"Player Timer: {'ON ✅' if pt_on else 'OFF ❌'}", callback_data="adm:ads_ptimer"),
                InlineKeyboardButton(f"1st Ad: {first_lbl}", callback_data="adm:ads_pfirst"),
            ],
            [
                InlineKeyboardButton(f"Repeat: {rep_lbl}", callback_data="adm:ads_prepeat"),
                InlineKeyboardButton(f"In-App SDK: {'ON ✅' if ads['inapp_enabled'] else 'OFF ❌'}", callback_data="adm:ads_inapp"),
            ],
            [
                InlineKeyboardButton(f"Cap: {cap_lbl} ({ads['inapp_frequency']}/cap)", callback_data="adm:ads_cap"),
                InlineKeyboardButton(f"Freq: {ads['inapp_frequency']}", callback_data="adm:ads_freq"),
            ],
            [InlineKeyboardButton("⬅️ Back to Admin", callback_data="adm:refresh")],
        ])
        return text, kb

    async def _build_pay_panel() -> tuple[str, InlineKeyboardMarkup]:
        pay_cfg = await get_payment_config(db)
        plans = await get_premium_plans(db, config, enabled_only=False)
        prem_count = await db.count_premium_users()
        plan_lines = "\n".join(
            f"   {'🟢' if p.get('enabled', True) else '🔴'} <b>{html.escape(p['label'])} ({int(p['days'])}d):</b> "
            f"₹{int(p['price_inr'])} | {int(p['stars'])}⭐ | ${format_usd(p['price_usd'])}"
            for p in plans
        )
        pp_on = pay_cfg.get("paypal_enabled", True)
        qr_on = pay_cfg.get("razorpay_enabled", True) and pay_cfg.get("rzp_qr_enabled", True)
        lnk_on = pay_cfg.get("razorpay_enabled", True) and pay_cfg.get("rzp_link_enabled", True)
        text = (
            "💳 <b>Premium Payment Settings</b>\n\n"
            f"• <b>Active Premium Users:</b> {prem_count}\n"
            f"• <b>Payments Master:</b> {'🟢 ON' if pay_cfg['enabled'] else '🔴 OFF'}\n"
            f"• <b>Telegram Stars (XTR):</b> {'🟢 ON' if pay_cfg['stars_enabled'] else '🔴 OFF'}\n"
            f"• <b>Razorpay UPI QR:</b> {'🟢 ON' if qr_on else '🔴 OFF'} ({'Keys ✅' if is_razorpay_configured(config) else 'Keys ❌'})\n"
            f"• <b>Razorpay Link:</b> {'🟢 ON' if lnk_on else '🔴 OFF'}\n"
            f"• <b>PayPal (USD):</b> {'🟢 ON' if pp_on else '🔴 OFF'} ({'Keys ✅' if is_paypal_configured(config) else 'Keys ❌'})\n\n"
            f"<b>Plans:</b>\n{plan_lines}\n\n"
            "Manual grant: <code>/grantprem &lt;user_id&gt; [days]</code>"
        )
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton(f"Payments: {'ON ✅' if pay_cfg['enabled'] else 'OFF ❌'}", callback_data="adm:pay_master")],
            [
                InlineKeyboardButton(f"UPI QR: {'ON ✅' if qr_on else 'OFF ❌'}", callback_data="adm:pay_qr"),
                InlineKeyboardButton(f"RZP Link: {'ON ✅' if lnk_on else 'OFF ❌'}", callback_data="adm:pay_link"),
            ],
            [
                InlineKeyboardButton(f"Stars: {'ON ✅' if pay_cfg['stars_enabled'] else 'OFF ❌'}", callback_data="adm:pay_stars"),
                InlineKeyboardButton(f"PayPal: {'ON ✅' if pp_on else 'OFF ❌'}", callback_data="adm:pay_paypal"),
            ],
            [InlineKeyboardButton("📋 Manage Plans (1m/3m/6m)", callback_data="adm:pay_plans")],
            [InlineKeyboardButton("⬅️ Back to Admin", callback_data="adm:refresh")],
        ])
        return text, kb

    async def _build_plans_panel() -> tuple[str, InlineKeyboardMarkup]:
        plans = await get_premium_plans(db, config, enabled_only=False)
        lines = ["📋 <b>Manage Premium Plans (1m / 3m / 6m)</b>\n"]
        btns: list[list[InlineKeyboardButton]] = []
        for p in plans:
            st = "🟢 ON" if p.get("enabled", True) else "🔴 OFF"
            lines.append(
                f"• <b>{html.escape(p['label'])}</b> (<code>{p['plan_id']}</code>, {int(p['days'])}d) — {st}\n"
                f"  ₹{int(p['price_inr'])} | {int(p['stars'])}⭐ | ${format_usd(p['price_usd'])} USD"
            )
            btns.append([InlineKeyboardButton(
                f"{p['label']}: {'ON ✅' if p.get('enabled', True) else 'OFF ❌'}",
                callback_data=f"adm:plan_toggle:{p['plan_id']}",
            )])
        lines.append("\nEdit pricing live:\n<code>/setplan 1m 99 69 2.0 30</code>")
        btns.append([InlineKeyboardButton("⬅️ Back to Payments", callback_data="adm:pay")])
        return "\n".join(lines), InlineKeyboardMarkup(btns)

    @app.on_message(filters.command("admin"))
    async def cmd_admin(client: Client, message: Message) -> None:
        user = message.from_user
        if not user or user.id not in config.admins:
            await message.reply_text("⛔ Admin only command.")
            return
        text, kb = await _build_admin_panel()
        await message.reply_text(text, reply_markup=kb, parse_mode=ParseMode.HTML, disable_web_page_preview=True)

    @app.on_callback_query(filters.regex(r"^adm:"))
    async def cb_admin(client: Client, query: CallbackQuery) -> None:
        user = query.from_user
        if not user or user.id not in config.admins:
            await query.answer("Admin only.", show_alert=True)
            return
        action = query.data.split(":", 1)[1]

        async def _edit(t: str, k: InlineKeyboardMarkup) -> None:
            try:
                await query.message.edit_text(t, reply_markup=k, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
            except RPCError:
                pass

        if action == "refresh":
            await query.answer("Refreshed!")
            await _edit(*await _build_admin_panel())
        elif action == "ads":
            await query.answer()
            await _edit(*await _build_ads_panel())
        elif action == "ads_master":
            ads = await get_monetag_config(db, config)
            await update_monetag_config(db, config, {"enabled": not ads["enabled"]})
            await query.answer("Toggled Master Ads!")
            await _edit(*await _build_ads_panel())
        elif action == "ads_rew":
            ads = await get_monetag_config(db, config)
            await update_monetag_config(db, config, {"rewarded_enabled": not ads["rewarded_enabled"]})
            await query.answer("Toggled Rewarded Interstitial!")
            await _edit(*await _build_ads_panel())
        elif action == "ads_rew_mode":
            ads = await get_monetag_config(db, config)
            cur = ads["rewarded_mode"]
            nxt = REWARDED_MODES[(REWARDED_MODES.index(cur) + 1) % len(REWARDED_MODES)] if cur in REWARDED_MODES else "6h"
            await update_monetag_config(db, config, {"rewarded_mode": nxt})
            await query.answer(f"Mode: {REWARDED_MODE_LABELS[nxt]}")
            await _edit(*await _build_ads_panel())
        elif action == "ads_ptimer":
            ads = await get_monetag_config(db, config)
            await update_monetag_config(db, config, {"player_timer_enabled": not bool(ads.get("player_timer_enabled", True))})
            await query.answer("Toggled Player Watch Timer!")
            await _edit(*await _build_ads_panel())
        elif action == "ads_pfirst":
            ads = await get_monetag_config(db, config)
            cur = int(ads.get("player_first_ad_seconds") or 300)
            idx = min(range(len(PLAYER_FIRST_AD_CHOICES)), key=lambda i: abs(PLAYER_FIRST_AD_CHOICES[i] - cur))
            nxt = PLAYER_FIRST_AD_CHOICES[(idx + 1) % len(PLAYER_FIRST_AD_CHOICES)]
            await update_monetag_config(db, config, {"player_first_ad_seconds": nxt})
            await query.answer(f"1st Ad: {format_ad_timer_label(nxt)}")
            await _edit(*await _build_ads_panel())
        elif action == "ads_prepeat":
            ads = await get_monetag_config(db, config)
            cur = int(ads.get("player_repeat_ad_seconds") or 900)
            idx = min(range(len(PLAYER_REPEAT_AD_CHOICES)), key=lambda i: abs(PLAYER_REPEAT_AD_CHOICES[i] - cur))
            nxt = PLAYER_REPEAT_AD_CHOICES[(idx + 1) % len(PLAYER_REPEAT_AD_CHOICES)]
            await update_monetag_config(db, config, {"player_repeat_ad_seconds": nxt})
            await query.answer(f"Repeat: {format_ad_timer_label(nxt)}")
            await _edit(*await _build_ads_panel())
        elif action == "ads_inapp":
            ads = await get_monetag_config(db, config)
            await update_monetag_config(db, config, {"inapp_enabled": not ads["inapp_enabled"]})
            await query.answer("Toggled In-App Interstitial!")
            await _edit(*await _build_ads_panel())
        elif action == "ads_cap":
            ads = await get_monetag_config(db, config)
            cur = float(ads.get("inapp_capping") or 0.5)
            idx = min(range(len(INAPP_CAPPING_CHOICES)), key=lambda i: abs(INAPP_CAPPING_CHOICES[i] - cur))
            nxt = INAPP_CAPPING_CHOICES[(idx + 1) % len(INAPP_CAPPING_CHOICES)]
            await update_monetag_config(db, config, {"inapp_capping": nxt})
            await query.answer(f"In-App Cap: {format_capping_label(nxt)}")
            await _edit(*await _build_ads_panel())
        elif action == "ads_freq":
            ads = await get_monetag_config(db, config)
            cur = int(ads.get("inapp_frequency") or 2)
            nxt = INAPP_FREQ_CHOICES[(INAPP_FREQ_CHOICES.index(cur) + 1) % len(INAPP_FREQ_CHOICES)] if cur in INAPP_FREQ_CHOICES else 2
            await update_monetag_config(db, config, {"inapp_frequency": nxt})
            await query.answer(f"In-App Freq: {nxt}")
            await _edit(*await _build_ads_panel())
        elif action == "pay":
            await query.answer()
            await _edit(*await _build_pay_panel())
        elif action == "pay_master":
            pc = await get_payment_config(db)
            await update_payment_config(db, {"enabled": not pc["enabled"]})
            await query.answer("Toggled Payments!")
            await _edit(*await _build_pay_panel())
        elif action == "pay_stars":
            pc = await get_payment_config(db)
            await update_payment_config(db, {"stars_enabled": not pc["stars_enabled"]})
            await query.answer("Toggled Stars!")
            await _edit(*await _build_pay_panel())
        elif action == "pay_qr":
            pc = await get_payment_config(db)
            await update_payment_config(db, {"razorpay_enabled": True, "rzp_qr_enabled": not pc.get("rzp_qr_enabled", True)})
            await query.answer("Toggled Razorpay UPI QR!")
            await _edit(*await _build_pay_panel())
        elif action == "pay_link":
            pc = await get_payment_config(db)
            await update_payment_config(db, {"razorpay_enabled": True, "rzp_link_enabled": not pc.get("rzp_link_enabled", True)})
            await query.answer("Toggled Razorpay Link!")
            await _edit(*await _build_pay_panel())
        elif action == "pay_rzp":
            pc = await get_payment_config(db)
            await update_payment_config(db, {"razorpay_enabled": not pc["razorpay_enabled"]})
            await query.answer("Toggled Razorpay!")
            await _edit(*await _build_pay_panel())
        elif action == "pay_paypal":
            pc = await get_payment_config(db)
            await update_payment_config(db, {"paypal_enabled": not pc.get("paypal_enabled", True)})
            await query.answer("Toggled PayPal!")
            await _edit(*await _build_pay_panel())
        elif action == "pay_plans":
            await query.answer()
            await _edit(*await _build_plans_panel())
        elif action.startswith("plan_toggle:"):
            pid = action.split(":", 1)[1].strip()
            pl = await get_plan_by_id(db, config, pid, enabled_only=False)
            if not pl:
                await query.answer("Plan not found.", show_alert=True)
                return
            await update_premium_plan(db, config, pid, {"enabled": not pl.get("enabled", True)})
            await query.answer(f"Toggled {pl['label']}!")
            await _edit(*await _build_plans_panel())
        elif action == "fsub":
            await query.answer()
            await _edit(*await _build_fsub_panel())
        elif action == "fsub_toggle":
            fs = await get_fsub_config(db, config)
            await update_fsub_config(db, config, {"enabled": not fs.get("enabled", True)})
            await query.answer("Toggled Force Sub!")
            await _edit(*await _build_fsub_panel())
        elif action == "fsub_adm":
            fs = await get_fsub_config(db, config)
            await update_fsub_config(db, config, {"check_admins": not fs.get("check_admins", True)})
            await query.answer("Toggled Admin Check!")
            await _edit(*await _build_fsub_panel())
        elif action == "embed_menu":
            await query.answer()
            await _edit(*await _build_embed_panel())
        elif action == "autodel":
            await query.answer()
            await _edit(*await _build_autodel_panel())
        elif action == "ad_grp":
            ad = await _get_autodel_config(db, config)
            cur = int(ad.get("group_seconds", 0))
            nxt = _AUTODEL_CHOICES[(_AUTODEL_CHOICES.index(cur) + 1) % len(_AUTODEL_CHOICES)] if cur in _AUTODEL_CHOICES else 300
            await _update_autodel_config(db, config, {"group_seconds": nxt})
            await query.answer(f"Group Auto-Delete: {_fmt_delay(nxt)}")
            await _edit(*await _build_autodel_panel())
        elif action == "ad_pm":
            ad = await _get_autodel_config(db, config)
            cur = int(ad.get("pm_seconds", 0))
            nxt = _AUTODEL_CHOICES[(_AUTODEL_CHOICES.index(cur) + 1) % len(_AUTODEL_CHOICES)] if cur in _AUTODEL_CHOICES else 300
            await _update_autodel_config(db, config, {"pm_seconds": nxt})
            await query.answer(f"PM Auto-Delete: {_fmt_delay(nxt)}")
            await _edit(*await _build_autodel_panel())
        elif action == "ad_uq":
            ad = await _get_autodel_config(db, config)
            await _update_autodel_config(db, config, {"delete_user_query": not ad.get("delete_user_query", False)})
            await query.answer("Toggled Delete User Query!")
            await _edit(*await _build_autodel_panel())
        elif action == "check_embed":
            await query.answer("Checking embed URL...")
            res = await check_embed_url(tmdb.embed_base_url, config.embed_monitor_test_id)
            icon = "✅" if res["state"] == "ok" else ("🚨" if res["state"] == "redirected" else "⚠️")
            msg = (
                f"{icon} <b>Embed Check Result</b>\n\n"
                f"• <b>URL:</b> <code>{html.escape(tmdb.embed_base_url)}</code>\n"
                f"• <b>Status:</b> {html.escape(res['message'])}"
            )
            if res.get("new_base"):
                msg += f"\n• <b>Redirected To:</b> <code>{html.escape(res['new_base'])}</code>\nUse: <code>/setembed {html.escape(res['new_base'])}</code>"
            await query.message.reply_text(msg, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
        elif action == "bc_help":
            await query.answer()
            await query.message.reply_text(
                "📣 <b>How to Broadcast:</b>\n"
                "Send any text/photo/video to the bot, then <b>reply</b> to that message with:\n"
                "• <code>/broadcast</code> — No buttons\n"
                "• <code>/broadcast app</code> — Adds <b>🍿 Open App</b> button\n"
                "• <code>/broadcast premium</code> — Adds <b>👑 Go Premium</b> button\n"
                "• <code>/broadcast both</code> — Adds both buttons",
                parse_mode=ParseMode.HTML,
            )

    @app.on_message(filters.command("stats"))
    async def cmd_stats(client: Client, message: Message) -> None:
        user = message.from_user
        if not user or user.id not in config.admins:
            return
        users_count = await db.count_users()
        cache = tmdb.cache_stats()
        mongo_status = "Connected" if db.is_mongo_connected else "In-Memory Fallback"
        text = (
            f"📊 <b>{html.escape(config.app_brand_name)} Stats</b>\n\n"
            f"👥 <b>Total Users:</b> {users_count}\n"
            f"🗄 <b>Database:</b> {mongo_status}\n"
            f"⚡ <b>TMDB Cache Entries:</b> {cache['entries']}\n"
            f"🌐 <b>Web App URL:</b> <code>{html.escape(config.web_app_url)}</code>\n"
            f"🔒 <b>HTTPS Mini App Mode:</b> {'Enabled' if config.is_https_webapp else 'Dev/HTTP Mode'}"
        )
        await message.reply_text(text, parse_mode=ParseMode.HTML)

    @app.on_message(filters.command("broadcast"))
    async def cmd_broadcast(client: Client, message: Message) -> None:
        user = message.from_user
        if not user or user.id not in config.admins:
            return
        if not message.reply_to_message:
            await message.reply_text(
                "Reply to a message with:\n"
                "• <code>/broadcast</code> — Plain copy\n"
                "• <code>/broadcast app</code> — With <b>🍿 Open App</b> button\n"
                "• <code>/broadcast premium</code> — With <b>👑 Go Premium</b> button\n"
                "• <code>/broadcast both</code> — With both buttons",
                parse_mode=ParseMode.HTML,
            )
            return

        mode = (message.command[1].strip().lower() if message.command and len(message.command) > 1 else "")
        bot_username = getattr(client, "me", None).username if getattr(client, "me", None) else ""
        btn_rows: list[list[InlineKeyboardButton]] = []
        if mode in ("app", "both") and config.web_app_url:
            btn_rows.append([
                _make_watch_button(
                    config,
                    label=f"🍿 Open {config.app_brand_name}",
                    url=config.web_app_url,
                    is_private=True,
                    bot_username=bot_username,
                )
            ])
        if mode in ("premium", "both"):
            btn_rows.append([
                InlineKeyboardButton("👑 Go Premium (Ad-Free)", callback_data="prem:open")
            ])
        reply_markup = InlineKeyboardMarkup(btn_rows) if btn_rows else None

        user_ids = await db.get_all_user_ids()
        total = len(user_ids)
        if total == 0:
            await message.reply_text("⚠️ No users found to broadcast to.")
            return

        def _progress_bar(done: int) -> str:
            pct = (done / total) * 100
            filled = int(round(pct / 10))
            return "█" * filled + "░" * (10 - filled) + f" {pct:.0f}%"

        start_ts = time.time()
        status_msg = await message.reply_text(
            f"📣 <b>Broadcasting...</b>\n"
            f"[{_progress_bar(0)}] (0/{total})\n"
            f"• Sent: 0 • Failed: 0",
            parse_mode=ParseMode.HTML,
        )
        sent = 0
        failed = 0
        for idx, uid in enumerate(user_ids, start=1):
            try:
                await message.reply_to_message.copy(uid, reply_markup=reply_markup)
                sent += 1
                await asyncio.sleep(0.05)
            except FloodWait as fw:
                await asyncio.sleep(float(getattr(fw, "value", 1)))
                try:
                    await message.reply_to_message.copy(uid, reply_markup=reply_markup)
                    sent += 1
                except Exception:
                    failed += 1
            except Exception:
                failed += 1

            if idx % 20 == 0 or idx == total:
                elapsed = max(0.1, time.time() - start_ts)
                try:
                    await status_msg.edit_text(
                        f"📣 <b>Broadcasting...</b>\n"
                        f"[{_progress_bar(idx)}] ({idx}/{total})\n"
                        f"• ✅ Sent: {sent} • ❌ Failed: {failed} • ⏱ {elapsed:.1f}s",
                        parse_mode=ParseMode.HTML,
                    )
                except RPCError:
                    pass

        elapsed = max(0.1, time.time() - start_ts)
        btn_label = {"app": "Open App", "premium": "Go Premium", "both": "App + Premium"}.get(mode, "None")
        try:
            await status_msg.edit_text(
                f"✅ <b>Broadcast Complete!</b>\n\n"
                f"• Total Users: <b>{total}</b>\n"
                f"• ✅ Sent: <b>{sent}</b>\n"
                f"• ❌ Failed: <b>{failed}</b>\n"
                f"• 🔘 Buttons: {btn_label}\n"
                f"• ⏱ Time: {elapsed:.1f}s",
                parse_mode=ParseMode.HTML,
            )
        except RPCError:
            pass

    @app.on_message(filters.command("embed"))
    async def cmd_embed(client: Client, message: Message) -> None:
        user = message.from_user
        if not user or user.id not in config.admins:
            return
        status_msg = await message.reply_text("🔍 Checking current embed URL...")
        res = await check_embed_url(tmdb.embed_base_url, config.embed_monitor_test_id)
        icon = "✅" if res["state"] == "ok" else ("🚨" if res["state"] == "redirected" else "⚠️")
        lines = [
            f"{icon} <b>Embed URL Status</b>\n",
            f"• <b>Active URL:</b> <code>{html.escape(tmdb.embed_base_url)}</code>",
            f"• <b>Check:</b> {html.escape(res['message'])}",
            f"• <b>Monitor Interval:</b> every {config.embed_check_interval_minutes} min",
        ]
        if res.get("new_base"):
            lines.append(f"\n➡️ <b>Redirected To:</b> <code>{html.escape(res['new_base'])}</code>")
            lines.append(f"Update with: <code>/setembed {html.escape(res['new_base'])}</code>")
        else:
            lines.append("\nChange anytime with: <code>/setembed https://new-domain.com</code>")
        await status_msg.edit_text("\n".join(lines), parse_mode=ParseMode.HTML, disable_web_page_preview=True)

    @app.on_message(filters.command("setembed"))
    async def cmd_setembed(client: Client, message: Message) -> None:
        user = message.from_user
        if not user or user.id not in config.admins:
            return
        new_url = " ".join(message.command[1:]).strip().rstrip("/") if message.command and len(message.command) > 1 else ""
        if not new_url.startswith(("http://", "https://")):
            await message.reply_text(
                "Usage: <code>/setembed https://new-domain.com</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        old_url = tmdb.embed_base_url
        tmdb.embed_base_url = new_url
        tmdb.cache.set("HOME_FEED", None, ttl_seconds=1)
        await db.set_setting("embed_base_url", new_url)
        reset_monitor_state()
        await message.reply_text(
            "✅ <b>Embed URL Updated Live!</b>\n\n"
            f"• <b>Old:</b> <code>{html.escape(old_url)}</code>\n"
            f"• <b>New:</b> <code>{html.escape(new_url)}</code>\n\n"
            "No redeploy needed — Web App will immediately use the new URL.",
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )

    # ------------------------------------------------------------------
    # Callback queries
    # ------------------------------------------------------------------
    @app.on_callback_query(filters.regex(r"^setembed:"))
    async def cb_setembed(client: Client, query: CallbackQuery) -> None:
        user = query.from_user
        if not user or user.id not in config.admins:
            await query.answer("Admin only.", show_alert=True)
            return
        token = query.data.split(":", 1)[1].strip()
        new_url = get_suggested_url(token)
        if not new_url:
            await query.answer("Alert expired. Use /setembed <url>.", show_alert=True)
            return
        old_url = tmdb.embed_base_url
        tmdb.embed_base_url = new_url.rstrip("/")
        await db.set_setting("embed_base_url", tmdb.embed_base_url)
        reset_monitor_state()
        await query.answer("Embed URL updated!", show_alert=True)
        try:
            await query.message.edit_text(
                "✅ <b>Embed URL Updated Live!</b>\n\n"
                f"• <b>Old:</b> <code>{html.escape(old_url)}</code>\n"
                f"• <b>New:</b> <code>{html.escape(tmdb.embed_base_url)}</code>",
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
        except RPCError:
            pass
    @app.on_callback_query(filters.regex(r"^fsub_try:"))
    async def cb_fsub_try(client: Client, query: CallbackQuery) -> None:
        user = query.from_user
        if not user:
            return
        missing = await get_missing_channels(client, user.id, config, db)
        if missing:
            names = ", ".join([await get_target_title(client, t) for t in missing])
            await query.answer(f"❌ Please join first: {names}", show_alert=True)
            return
        await query.answer("✅ Verified!", show_alert=False)
        payload = query.data.split(":", 1)[1] if ":" in query.data else "home"
        if payload.startswith("q:"):
            await _handle_search_query(client, query.message, payload[2:], config, db, tmdb, skip_fsub=True)
        elif payload.startswith("watch_"):
            parts = payload.split("_")
            if len(parts) >= 3 and parts[1] in ("movie", "tv"):
                await _send_movie_card(client, query.message, config, db, tmdb, parts[1], parts[2])
        else:
            is_private = query.message.chat.type == ChatType.PRIVATE
            bot_username = getattr(client, "me", None).username if getattr(client, "me", None) else None
            kb = InlineKeyboardMarkup([
                [_make_watch_button(config, f"🍿 Open {config.app_brand_name}", config.web_app_url, is_private, bot_username)]
            ])
            await query.message.edit_text(
                "🎉 <b>You're verified!</b>\nSend any movie or series name to get its stream link!",
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
            )

    @app.on_callback_query(filters.regex(r"^pick:"))
    async def cb_pick(client: Client, query: CallbackQuery) -> None:
        parts = query.data.split(":")
        if len(parts) != 3:
            await query.answer()
            return
        token, idx_str = parts[1], parts[2]
        entry = _SEARCH_RESULTS_CACHE.get(token)
        if not entry:
            await query.answer("Search expired — please search again.", show_alert=True)
            return
        _, results, owner_user_id, _ = entry
        if owner_user_id is None:
            reply_msg = getattr(query.message, "reply_to_message", None)
            reply_user = getattr(reply_msg, "from_user", None)
            if reply_user and getattr(reply_user, "id", None):
                owner_user_id = int(reply_user.id)
        if owner_user_id is not None and query.from_user and query.from_user.id != owner_user_id:
            await query.answer("⛔ Only the user who requested this movie can switch results!", show_alert=True)
            return
        idx = int(idx_str)
        if idx < 0 or idx >= len(results):
            await query.answer()
            return
        await query.answer("Loading...")
        item = results[idx]
        await _send_movie_card(
            client=client,
            target_msg=query.message,
            config=config,
            db=db,
            tmdb=tmdb,
            media_type=item["media_type"],
            tmdb_id=item["id"],
            search_token=token,
            other_results=results,
            selected_idx=idx,
            edit_message=True,
        )

    @app.on_callback_query(filters.regex(r"^rev:"))
    async def cb_reviews(client: Client, query: CallbackQuery) -> None:
        parts = query.data.split(":")
        if len(parts) != 3:
            await query.answer()
            return
        m_type, tmdb_id = parts[1], parts[2]
        await query.answer("Loading reviews...")
        reviews = await tmdb.get_reviews(m_type, tmdb_id, limit=3)
        if not reviews:
            await query.message.reply_text("📝 No viewer reviews found on TMDB for this title yet.", quote=True)
            return
        lines = ["📝 <b>Top Viewer Reviews (TMDB)</b>\n"]
        for r in reviews:
            author = html.escape(str(r.get("author") or "Viewer"))
            rating = r.get("rating")
            r_badge = f" • ⭐️ {rating}/10" if rating is not None else ""
            content = html.escape(str(r.get("content") or ""))
            lines.append(f"👤 <b>{author}</b>{r_badge}\n<i>{content}</i>\n")
        await query.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML, quote=True)

    # ------------------------------------------------------------------
    # Inline Mode (@bot <movie name>)
    # ------------------------------------------------------------------
    @app.on_inline_query()
    async def on_inline_search(client: Client, inline_query) -> None:
        query_text = (getattr(inline_query, "query", "") or "").strip()
        bot_username = getattr(client, "me", None).username if getattr(client, "me", None) else ""
        if len(query_text) < 2:
            items = await tmdb.get_trending("all", "day")
            items = items[:10]
        else:
            data = await tmdb.search_multi(query_text, page=1)
            items = (data.get("results") or [])[:12]

        articles: list[InlineQueryResultArticle] = []
        for item in items:
            m_type = item.get("media_type", "movie")
            tmdb_id = item.get("id")
            if not tmdb_id:
                continue
            title = str(item.get("title") or "Untitled")
            year = item.get("year") or ""
            lang = str(item.get("language_code") or "").upper()
            rating = item.get("rating") or 0
            kind_lbl = "TV Series" if m_type == "tv" else "Movie"
            display_title = f"{title} ({year})" if year else title
            desc_parts = [kind_lbl]
            if lang:
                desc_parts.append(lang)
            if rating:
                desc_parts.append(f"⭐ {rating}/10")
            overview = str(item.get("overview") or "").strip()
            short_ov = (overview[:220].rstrip() + "...") if len(overview) > 220 else overview

            msg_lines = [
                f"🎬 <b>{html.escape(display_title)}</b>",
                " • ".join(desc_parts),
            ]
            if short_ov:
                msg_lines.append(f"\n<i>{html.escape(short_ov)}</i>")
            msg_lines.append(f"\n▶️ <i>Stream on {html.escape(config.app_brand_name)}!</i>")

            btn_rows: list[list[InlineKeyboardButton]] = []
            if bot_username:
                btn_rows.append([
                    InlineKeyboardButton(
                        "🎬 Get Stream in Bot PM",
                        url=f"https://t.me/{bot_username}?start=watch_{m_type}_{tmdb_id}",
                    )
                ])
            thumb = item.get("poster") or item.get("backdrop") or None
            articles.append(
                InlineQueryResultArticle(
                    id=f"{m_type}_{tmdb_id}",
                    title=display_title,
                    description=" • ".join(desc_parts),
                    thumb_url=thumb,
                    input_message_content=InputTextMessageContent(
                        message_text="\n".join(msg_lines),
                        parse_mode=ParseMode.HTML,
                        disable_web_page_preview=True,
                    ),
                    reply_markup=InlineKeyboardMarkup(btn_rows) if btn_rows else None,
                )
            )
        try:
            await inline_query.answer(results=articles, cache_time=60, is_personal=False)
        except Exception as exc:
            logger.debug("inline_query answer failed: %s", exc)

    # ------------------------------------------------------------------
    # Plain text movie search (PM + Groups)
    # ------------------------------------------------------------------
    @app.on_message(
        (filters.private | filters.group)
        & filters.text
        & ~filters.channel
        & ~filters.me
        & ~filters.bot
        & ~filters.command(["start", "help", "search", "premium", "status", "admin", "stats", "broadcast", "embed", "setembed", "setforce", "setadtimer", "setplan", "grantprem", "revokeprem"])
    )
    async def on_text_search(client: Client, message: Message) -> None:
        if not message.text:
            return
        # Only respond in Private Chats and Groups — never Channels or auto-forwarded channel posts
        if message.chat.type not in (ChatType.PRIVATE, ChatType.GROUP, ChatType.SUPERGROUP):
            return
        if getattr(message, "is_automatic_forward", False):
            return
        # Double-guard: never reply to self, outgoing messages, anonymous channel posts, or any other bot
        if getattr(message, "outgoing", False):
            return
        sender = message.from_user
        if not sender:
            if getattr(message, "sender_chat", None):
                return
        else:
            if getattr(sender, "is_self", False) or getattr(sender, "is_bot", False):
                return
            bot_id = getattr(getattr(client, "me", None), "id", None)
            if bot_id and int(sender.id) == int(bot_id):
                return
        text = message.text.strip()
        if text.startswith("/") or len(text) < 2 or len(text) > 100:
            return
        if _IGNORE_PATTERNS.match(text):
            return
        # Ignore URLs
        if "http://" in text or "https://" in text or "t.me/" in text:
            return
        await _handle_search_query(client, message, text, config, db, tmdb)


async def _send_premium_menu(
    client: Client,
    message: Message,
    config: Config,
    db: Database,
    *,
    user: Any = None,
    edit_message: bool = False,
) -> None:
    actor = user or message.from_user
    if not actor:
        return
    pay_cfg = await get_payment_config(db)
    plans = await get_premium_plans(db, config, enabled_only=True)
    is_prem = await db.is_user_premium(actor.id)
    profile = await db.get_user_profile(actor.id) or {}
    until_txt = format_expiry_ist(profile.get("premium_until")) if is_prem else "Not Active"

    lines = [
        f"👑 <b>{html.escape(config.app_brand_name)} Premium Membership</b>\n",
        f"• <b>Status:</b> {'🟢 Active' if is_prem else '⚪ Free Plan'}",
    ]
    if is_prem:
        lines.append(f"• <b>Valid Until:</b> {until_txt}")
    lines.extend([
        "",
        "<b>Premium Benefits:</b>",
        "✅ 100% Ad-Free Streaming (no Rewarded / In-App ads)",
        "✅ Instant Play on every movie &amp; series",
        "✅ Priority access &amp; Premium badge on Profile",
        "",
        "<b>Available Plans:</b>",
    ])

    rzp_on = pay_cfg.get("razorpay_enabled", True) and is_razorpay_configured(config)
    stars_on = pay_cfg.get("stars_enabled", True)
    pp_on = pay_cfg.get("paypal_enabled", True) and is_paypal_configured(config)

    rows: list[list[InlineKeyboardButton]] = []
    if pay_cfg.get("enabled", True) and plans:
        for p in plans:
            price_bits: list[str] = []
            if rzp_on:
                price_bits.append(f"₹{int(p['price_inr'])}")
            if stars_on:
                price_bits.append(f"{int(p['stars'])}⭐")
            if pp_on:
                price_bits.append(f"${format_usd(p['price_usd'])}")
            summary = " | ".join(price_bits) if price_bits else f"₹{int(p['price_inr'])}"
            lines.append(f"• <b>{html.escape(p['label'])} ({int(p['days'])}d):</b> {summary}")
            rows.append([InlineKeyboardButton(
                f"👑 {p['label']} — {summary}",
                callback_data=f"prem:plan:{p['plan_id']}",
            )])
        lines.append("\n👇 <i>Select a plan below to pay via UPI / Stars / PayPal:</i>")
    else:
        lines.append("\n⚠️ <i>Payments are temporarily paused by admin.</i>")

    text = "\n".join(lines)
    kb = InlineKeyboardMarkup(rows) if rows else None
    if edit_message:
        try:
            await message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
            return
        except RPCError:
            pass
    await message.reply_text(
        text,
        reply_markup=kb,
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )
