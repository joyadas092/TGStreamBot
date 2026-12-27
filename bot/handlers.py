"""Telegram bot handlers for StreamWebBot (PM + Groups).

Features:
- /start (including deep-link /start watch_<type>_<id>)
- /trending — quick trending picks
- /search <name> — explicit search command
- /help — instructions
- /stats & /broadcast — admin tools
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
from typing import Any

from pyrogram import Client, filters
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

from config import Config
from core.database import Database
from core.embed_monitor import check_embed_url, get_suggested_url, reset_monitor_state
from core.force_sub import (
    build_force_sub_keyboard,
    force_sub_text,
    get_missing_channels,
    get_target_title,
)
from core.tmdb import TMDBClient

logger = logging.getLogger(__name__)

# Short-lived in-memory cache mapping callback token -> (query_text, results_list, expires_at)
_SEARCH_RESULTS_CACHE: dict[str, tuple[str, list[dict[str, Any]], float]] = {}
_IGNORE_PATTERNS = re.compile(r"^(hi|hii+|hello|hey|ok|okay|thanks?|thx|yo|hmm+|bye|gm|gn|help|yes|no|\W+)$", re.IGNORECASE)


def _store_search(query: str, results: list[dict[str, Any]]) -> str:
    now = time.time()
    # Prune stale entries
    if len(_SEARCH_RESULTS_CACHE) > 300:
        stale = [k for k, (_, _, exp) in _SEARCH_RESULTS_CACHE.items() if now > exp]
        for k in stale:
            _SEARCH_RESULTS_CACHE.pop(k, None)
    token = f"{int(now * 1000) % 10_000_000:x}"
    _SEARCH_RESULTS_CACHE[token] = (query, results[:6], now + 1800)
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


def _format_movie_caption(details: dict[str, Any], brand_name: str, embed_available: bool) -> str:
    title = html.escape(str(details.get("title") or "Untitled"))
    year = details.get("year") or ""
    media_type = "TV Series" if details.get("media_type") == "tv" else "Movie"
    rating = details.get("rating") or 0
    genres = ", ".join(details.get("genres") or [])
    duration = details.get("duration") or ""
    languages = ", ".join(details.get("languages") or [])
    overview = html.escape(str(details.get("overview") or "").strip())
    if len(overview) > 320:
        overview = overview[:317].rstrip() + "..."

    title_line = f"🎬 <b>{title}</b> ({year})" if year else f"🎬 <b>{title}</b>"
    lines = [title_line]
    meta_parts = [media_type]
    if rating:
        meta_parts.append(f"⭐ {rating}/10")
    if duration:
        meta_parts.append(f"⏱ {duration}")
    lines.append(" • ".join(meta_parts))

    if genres:
        lines.append(f"🎭 <b>Genres:</b> {html.escape(genres)}")
    if languages:
        lines.append(f"🌐 <b>Audio:</b> {html.escape(languages)}")
    if details.get("imdb_id"):
        lines.append(f"🔖 <b>IMDb:</b> <code>{html.escape(str(details['imdb_id']))}</code>")

    if overview:
        lines.append(f"\n<i>{overview}</i>")

    if embed_available:
        lines.append(f"\n▶️ <i>Tap below to stream in {html.escape(brand_name)}!</i>")
    else:
        lines.append("\n⚠️ <i>IMDb ID not listed on TMDB — player may not be available yet.</i>")

    return "\n".join(lines)


def _build_movie_keyboard(
    config: Config,
    details: dict[str, Any],
    is_private: bool,
    bot_username: str | None = None,
    search_token: str | None = None,
    other_results: list[dict[str, Any]] | None = None,
    selected_idx: int = 0,
) -> InlineKeyboardMarkup:
    m_type = details.get("media_type", "movie")
    tmdb_id = details.get("id")
    watch_url = config.watch_url(m_type, tmdb_id)

    rows: list[list[InlineKeyboardButton]] = []

    if config.is_https_webapp or watch_url.startswith("http"):
        watch_btn = _make_watch_button(
            config,
            label="▶️ Watch Now",
            url=watch_url,
            is_private=is_private,
            bot_username=bot_username,
            media_type=m_type,
            tmdb_id=tmdb_id,
        )
        direct_btn = InlineKeyboardButton("🌐 Open in Browser", url=watch_url)
        if not is_private and config.is_https_webapp and bot_username:
            rows.append([watch_btn, direct_btn])
        else:
            rows.append([watch_btn])

    if details.get("trailer_url"):
        rows.append([
            InlineKeyboardButton("🎞 Trailer", url=details["trailer_url"]),
            _make_watch_button(
                config,
                label=f"🍿 Open {config.app_brand_name}",
                url=config.web_app_url,
                is_private=is_private,
                bot_username=bot_username,
            ),
        ])
    else:
        rows.append([
            _make_watch_button(
                config,
                label=f"🍿 Browse {config.app_brand_name}",
                url=config.web_app_url,
                is_private=is_private,
                bot_username=bot_username,
            )
        ])

    # Other matching results selector (compact buttons)
    if search_token and other_results and len(other_results) > 1:
        switch_row: list[InlineKeyboardButton] = []
        for idx, item in enumerate(other_results[:5]):
            label_title = str(item.get("title") or "Title")[:16]
            yr = item.get("year")
            prefix = "✅ " if idx == selected_idx else ""
            text = f"{prefix}{label_title} ({yr})" if yr else f"{prefix}{label_title}"
            switch_row.append(InlineKeyboardButton(text, callback_data=f"pick:{search_token}:{idx}"))
            if len(switch_row) == 2:
                rows.append(switch_row)
                switch_row = []
        if switch_row:
            rows.append(switch_row)

    return InlineKeyboardMarkup(rows)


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
    caption = _format_movie_caption(details, config.app_brand_name, bool(details.get("imdb_id")))
    keyboard = _build_movie_keyboard(
        config=config,
        details=details,
        is_private=is_private,
        bot_username=bot_username,
        search_token=search_token,
        other_results=other_results,
        selected_idx=selected_idx,
    )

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

    if sent and not is_private and config.auto_delete_seconds > 0:
        asyncio.create_task(_schedule_delete(sent, config.auto_delete_seconds))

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

    if user and not skip_fsub:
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
    token = _store_search(clean_query, results)
    await _send_movie_card(
        client=client,
        target_msg=message,
        config=config,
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
                await _send_movie_card(client, message, config, tmdb, parts[1], parts[2])
                return

        # Normal welcome
        if user and message.chat.type == ChatType.PRIVATE:
            missing = await get_missing_channels(client, user.id, config, db)
            if missing:
                kb = await build_force_sub_keyboard(client, missing, retry_payload="home")
                await message.reply_text(force_sub_text(user.first_name or "Friend"), reply_markup=kb)
                return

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
            [InlineKeyboardButton("🔥 Trending Now", callback_data="show_trending")],
        ])

        name = html.escape(user.first_name) if user and user.first_name else "Friend"
        text = (
            f"🎬 <b>Welcome to {html.escape(config.app_brand_name)}, {name}!</b>\n\n"
            "Just send any <b>movie or web series name</b> here or in your group, "
            "and I'll give you an instant stream link in our <b>Netflix-style Web App</b>! 🍿\n\n"
            "<b>Commands:</b>\n"
            "• <code>/search &lt;name&gt;</code> — Search movies &amp; series\n"
            "• <code>/trending</code> — Today's trending picks\n"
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
            "2️⃣ Pick the title you want from the instant result card.\n"
            "3️⃣ Tap <b>▶️ Watch Now</b> to stream inside our Netflix-style Web App!\n\n"
            "<b>Tips:</b>\n"
            "• Add me to your movie group so everyone can search instantly.\n"
            "• Use <code>/trending</code> to discover what's popular today.\n"
            "• Inside the Web App you can search, browse by genre, and save to My List!"
        )
        await message.reply_text(text, parse_mode=ParseMode.HTML)

    # ------------------------------------------------------------------
    # /trending
    # ------------------------------------------------------------------
    @app.on_message(filters.command("trending"))
    async def cmd_trending(client: Client, message: Message) -> None:
        user = message.from_user
        if user:
            missing = await get_missing_channels(client, user.id, config, db)
            if missing:
                kb = await build_force_sub_keyboard(client, missing, retry_payload="trending")
                await message.reply_text(force_sub_text(user.first_name or "Friend"), reply_markup=kb)
                return
        await _send_trending(client, message, config, tmdb)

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
    # Admin: /stats & /broadcast
    # ------------------------------------------------------------------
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
                await _send_movie_card(client, query.message, config, tmdb, parts[1], parts[2])
        elif payload == "trending":
            await _send_trending(client, query.message, config, tmdb)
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
        _, results, _ = entry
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
            tmdb=tmdb,
            media_type=item["media_type"],
            tmdb_id=item["id"],
            search_token=token,
            other_results=results,
            selected_idx=idx,
            edit_message=True,
        )

    @app.on_callback_query(filters.regex(r"^show_trending$"))
    async def cb_trending(client: Client, query: CallbackQuery) -> None:
        await query.answer()
        await _send_trending(client, query.message, config, tmdb)

    # ------------------------------------------------------------------
    # Plain text movie search (PM + Groups)
    # ------------------------------------------------------------------
    @app.on_message(filters.text & ~filters.command(["start", "help", "search", "trending", "stats", "broadcast", "embed", "setembed"]))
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


async def _send_trending(client: Client, message: Message, config: Config, tmdb: TMDBClient) -> None:
    items = await tmdb.get_trending("all", "day")
    if not items:
        await message.reply_text("❌ Could not fetch trending titles right now.")
        return

    is_private = message.chat.type == ChatType.PRIVATE
    bot_username = getattr(client, "me", None).username if getattr(client, "me", None) else None
    lines = ["🔥 <b>Trending Today</b>\n"]
    rows: list[list[InlineKeyboardButton]] = []
    for idx, item in enumerate(items[:8], start=1):
        title = html.escape(str(item.get("title") or "Untitled"))
        yr = f" ({item['year']})" if item.get("year") else ""
        rating = f" ⭐ {item['rating']}" if item.get("rating") else ""
        kind = "📺" if item.get("media_type") == "tv" else "🎬"
        lines.append(f"{idx}. {kind} <b>{title}</b>{yr}{rating}")
        btn_label = f"▶️ {str(item.get('title') or '')[:22]}"
        rows.append([
            _make_watch_button(
                config,
                label=btn_label,
                url=config.watch_url(item["media_type"], item["id"]),
                is_private=is_private,
                bot_username=bot_username,
                media_type=item["media_type"],
                tmdb_id=item["id"],
            )
        ])

    rows.append([
        _make_watch_button(
            config,
            label=f"🍿 Open {config.app_brand_name}",
            url=config.web_app_url,
            is_private=is_private,
            bot_username=bot_username,
        )
    ])

    await message.reply_text(
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(rows),
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )
