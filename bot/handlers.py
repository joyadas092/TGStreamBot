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
import logging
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
    Message,
    WebAppInfo,
)

LabeledPrice = getattr(pyrogram_types, "LabeledPrice", None)

from config import Config
from core.ads_config import (
    INAPP_CAPPING_CHOICES,
    INAPP_FREQ_CHOICES,
    REWARDED_MODES,
    REWARDED_MODE_LABELS,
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
    create_razorpay_link,
    format_expiry_ist,
    get_payment_config,
    is_razorpay_configured,
    update_payment_config,
    verify_razorpay_link,
)
from core.tmdb import TMDBClient

logger = logging.getLogger(__name__)

# Short-lived in-memory cache mapping callback token -> (query_text, results_list, owner_user_id, expires_at)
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


async def _schedule_delete(message: Message, delay: int) -> None:
    if delay <= 0:
        return
    await asyncio.sleep(delay)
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
        asyncio.create_task(_schedule_delete(sent, del_seconds))
        if not is_private and autodel.get("delete_user_query"):
            asyncio.create_task(_schedule_delete(target_msg, del_seconds))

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
        await message.reply_text(
            f"😔 No movies or series found for <b>{html.escape(clean_query)}</b>.\n"
            "Try checking the spelling or search inside the app!",
            parse_mode=ParseMode.HTML,
            quote=True,
        )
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
        kb = InlineKeyboardMarkup([
            [open_btn],
        ])

        name = html.escape(user.first_name) if user and user.first_name else "Friend"
        text = (
            f"🎬 <b>Welcome to {html.escape(config.app_brand_name)}, {name}!</b>\n\n"
            "Just send any movie or web series name here or in your group, "
            "and I'll give you an Rating , Reviews and Stream options 🍿.\n\n"
            "<b>Commands:</b>\n"
            "• <code>/search &lt;name&gt;</code> — Search movies &amp; series\n"
            "• <code>/help</code> — How to use"
        )
        await message.reply_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)

    # ------------------------------------------------------------------
    # /help
    # ------------------------------------------------------------------
    @app.on_message(filters.command("help"))
    async def cmd_help(client: Client, message: Message) -> None:
        text = (
            f"❓ <b>How to use {html.escape(config.app_brand_name)}</b>\n\n"
            "1️⃣ Type any movie or TV series name in PM or in a group.\n"
            "2️⃣ Pick the exact title (with year &amp; language tag like <code>[TA]</code>, <code>[HI]</code>, <code>[EN]</code>).\n"
            "3️⃣ Tap <b>▶️ Watch Now</b> to stream, <b>📝 Reviews</b> for viewer reviews, or <b>🎞 Trailer</b>!\n\n"
            "<b>Tips:</b>\n"
            "• Add me to your movie group so everyone can search instantly.\n"
            "• Inside the Web App you can search, browse by genre, and save to My List!"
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
    # /premium & Payments (69 Telegram Stars / ₹99 Razorpay per month)
    # ------------------------------------------------------------------
    @app.on_message(filters.command("premium"))
    async def cmd_premium(client: Client, message: Message) -> None:
        if message.from_user:
            await db.upsert_user(message.from_user.id, message.from_user.first_name or "", message.from_user.username)
        await _send_premium_menu(client, message, config, db)

    @app.on_callback_query(filters.regex(r"^prem:"))
    async def cb_premium(client: Client, query: CallbackQuery) -> None:
        user = query.from_user
        if not user:
            await query.answer()
            return
        pay_cfg = await get_payment_config(db)
        parts = query.data.split(":")
        action = parts[1] if len(parts) > 1 else ""

        if action == "stars":
            if not pay_cfg.get("enabled", True) or not pay_cfg.get("stars_enabled", True):
                await query.answer("Stars payment is currently disabled.", show_alert=True)
                return
            if LabeledPrice is None or not hasattr(client, "send_invoice"):
                await query.answer("Stars checkout unavailable on this runtime.", show_alert=True)
                return
            pay_ref = f"STR_{uuid.uuid4().hex[:10].upper()}"
            await db.create_payment_record({
                "pay_ref": pay_ref,
                "user_id": int(user.id),
                "username": user.username or "",
                "first_name": user.first_name or "",
                "gateway": "stars",
                "gateway_ref": pay_ref,
                "amount": float(config.premium_price_stars),
                "currency": "XTR",
                "days": int(config.premium_days),
                "status": "pending",
                "created_at": time.time(),
            })
            await query.answer("Opening Stars checkout...")
            try:
                await client.send_invoice(
                    chat_id=user.id,
                    title=f"{config.app_brand_name} Premium ({config.premium_days} Days)",
                    description=f"Unlock {config.premium_days} days of Ad-Free streaming inside {config.app_brand_name}!",
                    payload=f"prem:{pay_ref}",
                    currency="XTR",
                    prices=[LabeledPrice(f"{config.premium_days} Days Premium", int(config.premium_price_stars))],
                )
            except Exception as exc:
                logger.warning("Stars send_invoice failed: %s", exc)
                await query.message.reply_text("❌ Could not open Telegram Stars checkout. Please try again.")

        elif action == "rzp":
            if not pay_cfg.get("enabled", True) or not pay_cfg.get("razorpay_enabled", True):
                await query.answer("UPI/Card payment is currently disabled.", show_alert=True)
                return
            if not is_razorpay_configured(config):
                await query.answer("Razorpay is not configured.", show_alert=True)
                return
            await query.answer("Creating payment link...")
            link = await create_razorpay_link(config, db, user.id, user.first_name or "", user.username or "")
            if not link:
                await query.message.reply_text("❌ Could not create Razorpay payment link right now. Please try again.")
                return
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton(f"💳 Pay ₹{config.premium_price_inr} (UPI / GPay / Card)", url=link["short_url"])],
                [InlineKeyboardButton("🔄 I've Paid — Verify", callback_data=f"prem:rzp_chk:{link['pay_ref']}")],
            ])
            await query.message.reply_text(
                f"👑 <b>{html.escape(config.app_brand_name)} Premium — ₹{config.premium_price_inr} / {config.premium_days} Days</b>\n\n"
                "1️⃣ Tap <b>Pay ₹99</b> below to complete payment via UPI / GPay / PhonePe / Card.\n"
                "2️⃣ After paying, tap <b>🔄 I've Paid — Verify</b> to activate instantly!\n\n"
                f"🔖 Ref: <code>{link['pay_ref']}</code>",
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )

        elif action == "rzp_chk" and len(parts) >= 3:
            pay_ref = parts[2]
            rec = await db.get_payment_record(pay_ref)
            if not rec:
                await query.answer("Payment record not found.", show_alert=True)
                return
            if rec.get("status") == "paid":
                await query.answer("✅ Already activated!", show_alert=True)
                return
            res = await verify_razorpay_link(config, str(rec.get("gateway_ref") or ""))
            if not res.get("paid"):
                await query.answer(f"⏳ Payment not received yet (status: {res.get('status')}). Try again in a moment!", show_alert=True)
                return
            claimed = await db.claim_payment_record(pay_ref, str(res.get("payment_id") or pay_ref))
            if not claimed:
                await query.answer("✅ Already activated!", show_alert=True)
                return
            until_ts = await db.grant_premium(int(rec["user_id"]), int(rec.get("days") or config.premium_days), "razorpay", str(res.get("payment_id") or pay_ref))
            await query.answer("🎉 Premium Activated!", show_alert=True)
            msg = (
                f"🎉 <b>Welcome to {html.escape(config.app_brand_name)} Premium!</b>\n\n"
                f"• <b>Plan:</b> {rec.get('days', config.premium_days)} Days Ad-Free\n"
                f"• <b>Amount:</b> ₹{int(rec.get('amount', config.premium_price_inr))}\n"
                f"• <b>Valid Until:</b> {format_expiry_ist(until_ts)}\n\n"
                "Enjoy 100% ad-free streaming! 🍿"
            )
            try:
                await query.message.edit_text(msg, parse_mode=ParseMode.HTML)
            except RPCError:
                await query.message.reply_text(msg, parse_mode=ParseMode.HTML)
            for adm_id in config.admins:
                try:
                    await client.send_message(
                        int(adm_id),
                        f"💰 <b>New Premium Payment (Razorpay ₹{int(rec.get('amount', config.premium_price_inr))})</b>\n"
                        f"User: <code>{rec['user_id']}</code> (@{rec.get('username') or 'none'})\n"
                        f"Ref: <code>{pay_ref}</code>",
                        parse_mode=ParseMode.HTML,
                    )
                except Exception:
                    pass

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
        until_ts = await db.grant_premium(user.id, config.premium_days, "stars", charge_id)
        await message.reply_text(
            f"🎉 <b>Welcome to {html.escape(config.app_brand_name)} Premium!</b>\n\n"
            f"• <b>Plan:</b> {config.premium_days} Days Ad-Free\n"
            f"• <b>Paid:</b> {config.premium_price_stars} ⭐ Telegram Stars\n"
            f"• <b>Valid Until:</b> {format_expiry_ist(until_ts)}\n\n"
            "All ads inside the Web App are now disabled for you! 🍿",
            parse_mode=ParseMode.HTML,
        )
        for adm_id in config.admins:
            try:
                await client.send_message(
                    int(adm_id),
                    f"⭐ <b>New Premium Payment ({config.premium_price_stars} Stars)</b>\n"
                    f"User: <code>{user.id}</code> (@{user.username or 'none'})\n"
                    f"Ref: <code>{pay_ref}</code>",
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                pass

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
            f"   • Rewarded Interstitial: {rew_state}\n"
            f"   • In-App Interstitial: {inapp_state}\n"
            f"💳 <b>Payments:</b> {pay_state} ({config.premium_price_stars}⭐ / ₹{config.premium_price_inr})\n"
            f"🔒 <b>Force Sub:</b> {fsub_state}\n"
            f"🗑 <b>Auto-Delete:</b> Group {ad_grp} • PM {ad_pm}\n\n"
            "<b>Commands:</b> <code>/stats</code> • <code>/broadcast</code> • <code>/embed</code> • <code>/setembed</code> • <code>/setforce</code> • <code>/grantprem</code> • <code>/revokeprem</code>"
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
        text = (
            "📢 <b>Monetag Ads Settings (Telegram Mini App)</b>\n\n"
            f"• <b>Zone ID:</b> <code>{html.escape(str(ads['zone_id']))}</code>\n"
            f"• <b>Master Ads:</b> {'🟢 ON' if ads['enabled'] else '🔴 OFF'}\n"
            f"• <b>Rewarded Interstitial:</b> {'🟢 ON' if ads['rewarded_enabled'] else '🔴 OFF'}\n"
            f"• <b>Rewarded Frequency:</b> <b>{mode_lbl}</b>\n"
            f"• <b>In-App Interstitial:</b> {'🟢 ON' if ads['inapp_enabled'] else '🔴 OFF'}\n"
            f"• <b>In-App Cap / Freq:</b> {ads['inapp_frequency']} ads / {cap_lbl}\n\n"
            "<i>Note: Rewarded Popup is permanently disabled. Premium users skip all ads.</i>"
        )
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton(f"Master Ads: {'ON ✅' if ads['enabled'] else 'OFF ❌'}", callback_data="adm:ads_master")],
            [
                InlineKeyboardButton(f"Rewarded: {'ON ✅' if ads['rewarded_enabled'] else 'OFF ❌'}", callback_data="adm:ads_rew"),
                InlineKeyboardButton(f"Mode: {mode_lbl}", callback_data="adm:ads_rew_mode"),
            ],
            [
                InlineKeyboardButton(f"In-App: {'ON ✅' if ads['inapp_enabled'] else 'OFF ❌'}", callback_data="adm:ads_inapp"),
                InlineKeyboardButton(f"Cap: {cap_lbl}", callback_data="adm:ads_cap"),
            ],
            [
                InlineKeyboardButton(f"In-App Freq: {ads['inapp_frequency']}/cap", callback_data="adm:ads_freq"),
                InlineKeyboardButton("⬅️ Back to Admin", callback_data="adm:refresh"),
            ],
        ])
        return text, kb

    async def _build_pay_panel() -> tuple[str, InlineKeyboardMarkup]:
        pay_cfg = await get_payment_config(db)
        prem_count = await db.count_premium_users()
        text = (
            "💳 <b>Premium Payment Settings</b>\n\n"
            f"• <b>Plan Price:</b> {config.premium_price_stars} ⭐ or ₹{config.premium_price_inr} / {config.premium_days} Days\n"
            f"• <b>Active Premium Users:</b> {prem_count}\n"
            f"• <b>Payments Master:</b> {'🟢 ON' if pay_cfg['enabled'] else '🔴 OFF'}\n"
            f"• <b>Telegram Stars (XTR):</b> {'🟢 ON' if pay_cfg['stars_enabled'] else '🔴 OFF'}\n"
            f"• <b>Razorpay (UPI/Card):</b> {'🟢 ON' if pay_cfg['razorpay_enabled'] else '🔴 OFF'}\n"
            f"• <b>Razorpay Keys:</b> {'Configured ✅' if is_razorpay_configured(config) else 'Missing ❌'}\n\n"
            "Manual grant: <code>/grantprem &lt;user_id&gt; [days]</code>"
        )
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton(f"Payments: {'ON ✅' if pay_cfg['enabled'] else 'OFF ❌'}", callback_data="adm:pay_master")],
            [
                InlineKeyboardButton(f"Stars (69★): {'ON ✅' if pay_cfg['stars_enabled'] else 'OFF ❌'}", callback_data="adm:pay_stars"),
                InlineKeyboardButton(f"Razorpay (₹99): {'ON ✅' if pay_cfg['razorpay_enabled'] else 'OFF ❌'}", callback_data="adm:pay_rzp"),
            ],
            [InlineKeyboardButton("⬅️ Back to Admin", callback_data="adm:refresh")],
        ])
        return text, kb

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
        elif action == "pay_rzp":
            pc = await get_payment_config(db)
            await update_payment_config(db, {"razorpay_enabled": not pc["razorpay_enabled"]})
            await query.answer("Toggled Razorpay!")
            await _edit(*await _build_pay_panel())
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
                "📣 <b>How to Broadcast:</b>\nSend any text/photo/video to the bot, then <b>reply</b> to that message with <code>/broadcast</code>.",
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
            await message.reply_text("Reply to a message with <code>/broadcast</code> to send it to all users.", parse_mode=ParseMode.HTML)
            return
        user_ids = await db.get_all_user_ids()
        status_msg = await message.reply_text(f"📣 Broadcasting to {len(user_ids)} users...")
        sent = 0
        failed = 0
        for uid in user_ids:
            try:
                await message.reply_to_message.copy(uid)
                sent += 1
                await asyncio.sleep(0.05)
            except FloodWait as fw:
                await asyncio.sleep(float(getattr(fw, "value", 1)))
                try:
                    await message.reply_to_message.copy(uid)
                    sent += 1
                except Exception:
                    failed += 1
            except Exception:
                failed += 1
        await status_msg.edit_text(f"✅ Broadcast complete!\n• Sent: {sent}\n• Failed: {failed}")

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
    # Plain text movie search (PM + Groups)
    # ------------------------------------------------------------------
    @app.on_message(filters.text & ~filters.command(["start", "help", "search", "premium", "admin", "stats", "broadcast", "embed", "setembed", "setforce", "grantprem", "revokeprem"]))
    async def on_text_search(client: Client, message: Message) -> None:
        if not message.text:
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


async def _send_premium_menu(client: Client, message: Message, config: Config, db: Database) -> None:
    user = message.from_user
    if not user:
        return
    pay_cfg = await get_payment_config(db)
    is_prem = await db.is_user_premium(user.id)
    profile = await db.get_user_profile(user.id) or {}
    until_txt = format_expiry_ist(profile.get("premium_until")) if is_prem else "Not Active"

    lines = [
        f"👑 <b>{html.escape(config.app_brand_name)} Premium Membership</b>\n",
        f"• <b>Status:</b> {'🟢 Active' if is_prem else '⚪ Free Plan'}",
    ]
    if is_prem:
        lines.append(f"• <b>Valid Until:</b> {until_txt}")
    lines.extend([
        f"• <b>Price:</b> <b>{config.premium_price_stars} ⭐ Stars</b> or <b>₹{config.premium_price_inr} / {config.premium_days} Days</b>\n",
        "<b>Premium Benefits:</b>",
        "✅ 100% Ad-Free Streaming (no Rewarded / In-App ads)",
        "✅ Instant Play on every movie &amp; series",
        "✅ Priority access &amp; Premium badge on Profile",
    ])

    rows: list[list[InlineKeyboardButton]] = []
    if pay_cfg.get("enabled", True):
        if pay_cfg.get("stars_enabled", True):
            rows.append([InlineKeyboardButton(f"⭐ Pay {config.premium_price_stars} Stars ({config.premium_days} Days)", callback_data="prem:stars")])
        if pay_cfg.get("razorpay_enabled", True) and is_razorpay_configured(config):
            rows.append([InlineKeyboardButton(f"💳 Pay ₹{config.premium_price_inr} (UPI / GPay / Card)", callback_data="prem:rzp")])
    else:
        lines.append("\n⚠️ <i>Payments are temporarily paused by admin.</i>")

    await message.reply_text(
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(rows) if rows else None,
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )
