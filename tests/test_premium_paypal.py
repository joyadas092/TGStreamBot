"""Unit tests for StreamWebBot 1m/3m/6m premium plans and PayPal REST v2 checkout."""

from __future__ import annotations

import asyncio
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from aiohttp.test_utils import make_mocked_request
from config import Config
from core import premium
from core.database import Database
from core.tmdb import TMDBClient
from web.server import create_web_app


def _make_config(**overrides) -> Config:
    base = dict(
        bot_token="123:test",
        api_id=12345,
        api_hash="hash",
        tmdb_api_key="tmdb",
        admins=frozenset({849188964}),
        auth_channels=(),
        auth_channel_invite_urls=(),
        force_sub_check_admins=True,
        database_uri="",
        database_name="StreamWebBot",
        port=8080,
        host="127.0.0.1",
        web_app_url="https://example.koyeb.app",
        embed_base_url="https://vegaplay.im",
        app_brand_name="StreamFlix",
        auto_delete_seconds=0,
        force_sub_request_ttl_seconds=0,
        premium_days=30,
        premium_price_inr=99,
        premium_price_stars=69,
        premium_price_usd=2.0,
        razorpay_key_id="rzp_test_123",
        razorpay_key_secret="rzp_secret_123",
        paypal_client_id="pp_cid_test",
        paypal_client_secret="pp_sec_test",
        paypal_mode="live",
        support_username="imovies_contact_bot",
    )
    base.update(overrides)
    return Config(**base)


class _FakeHttpResp:
    def __init__(self, status: int, body: dict):
        self.status = status
        self._raw = json.dumps(body)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def text(self) -> str:
        return self._raw

    async def json(self, content_type=None):
        return json.loads(self._raw)


class _FakeSession:
    def __init__(self, handler):
        self._handler = handler

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def post(self, url, **kwargs):
        return self._handler("POST", url, kwargs)

    def get(self, url, **kwargs):
        return self._handler("GET", url, kwargs)


class _FakeBot:
    def __init__(self):
        self.me = SimpleNamespace(username="StreamFlixTestBot")
        self.messages_handlers = []
        self.callback_handlers = []
        self.sent_messages = []
        self.sent_invoices = []
        self.deleted_messages = []

    def on_message(self, *args, **kwargs):
        def deco(fn):
            self.messages_handlers.append(fn)
            return fn
        return deco

    def on_callback_query(self, *args, **kwargs):
        def deco(fn):
            self.callback_handlers.append(fn)
            return fn
        return deco

    def on_chat_join_request(self, *args, **kwargs):
        return lambda fn: fn

    def on_chat_member_updated(self, *args, **kwargs):
        return lambda fn: fn

    def on_pre_checkout_query(self, *args, **kwargs):
        return lambda fn: fn

    async def send_message(self, chat_id, text, **kwargs):
        self.sent_messages.append((chat_id, text, kwargs))
        return SimpleNamespace(chat=SimpleNamespace(id=chat_id), id=len(self.sent_messages) + 10)

    async def send_invoice(self, **kwargs):
        self.sent_invoices.append(kwargs)
        return SimpleNamespace(id=99)

    async def delete_messages(self, chat_id, message_ids):
        self.deleted_messages.append((chat_id, message_ids))


class TestStreamWebBotPayPalMultiPlan(unittest.TestCase):
    def setUp(self) -> None:
        premium._PAYPAL_TOKEN_CACHE.update({"token": "", "expires_at": 0.0, "client_id": ""})
        premium._IN_FLIGHT_VERIFICATIONS.clear()

    def test_plans_catalog_and_paypal_capture_flow(self):
        cfg = _make_config()
        db = Database()

        async def _run():
            plans = await premium.get_premium_plans(db, cfg, enabled_only=True)
            self.assertEqual([p["plan_id"] for p in plans], ["1m", "3m", "6m"])
            self.assertEqual([p["days"] for p in plans], [30, 90, 180])
            self.assertEqual(plans[0]["price_usd"], 2.0)
            self.assertEqual(plans[1]["price_usd"], 5.0)
            self.assertEqual(plans[2]["price_usd"], 9.0)

            updated = await premium.update_premium_plan(db, cfg, "3m", {"price_inr": 229, "price_usd": 4.5})
            self.assertEqual(updated["price_inr"], 229)
            self.assertEqual(updated["price_usd"], 4.5)

            seen_requests = []

            def _http(method, url, kwargs):
                seen_requests.append((method, url, kwargs.get("json")))
                if url.endswith("/v1/oauth2/token"):
                    return _FakeHttpResp(200, {"access_token": "tok_live_abc", "expires_in": 3600})
                if url.endswith("/v2/checkout/orders"):
                    return _FakeHttpResp(201, {
                        "id": "ORD_1M_001",
                        "links": [{"rel": "approve", "href": "https://www.paypal.com/checkoutnow?token=ORD_1M_001"}],
                    })
                if url.endswith("/v2/checkout/orders/ORD_1M_001"):
                    return _FakeHttpResp(200, {"id": "ORD_1M_001", "status": "APPROVED"})
                if url.endswith("/v2/checkout/orders/ORD_1M_001/capture"):
                    # Verify 422 edge-case retry falls back cleanly OR returns COMPLETED
                    return _FakeHttpResp(201, {
                        "id": "ORD_1M_001",
                        "status": "COMPLETED",
                        "purchase_units": [{"payments": {"captures": [{"id": "CAP_LIVE_777"}]}}],
                    })
                raise AssertionError(f"Unexpected PayPal call: {method} {url}")

            with patch.object(premium, "create_http_session", side_effect=lambda **kw: _FakeSession(_http)):
                plan_1m = await premium.get_plan_by_id(db, cfg, "1m")
                order = await premium.create_paypal_order(cfg, db, 1001, "Shashwat", "shashwat", plan=plan_1m)
                self.assertIsNotNone(order)
                self.assertEqual(order["order_id"], "ORD_1M_001")
                self.assertIn("checkoutnow", order["approve_url"])
                order_payload = next(p for m, u, p in seen_requests if u.endswith("/v2/checkout/orders"))
                self.assertEqual(order_payload["purchase_units"][0]["amount"]["value"], "2.00")

                fulfill = await premium.verify_and_fulfill_gateway_payment(cfg, db, order["pay_ref"])
                self.assertEqual(fulfill["outcome"], "paid")
                self.assertEqual(fulfill["payment_id"], "CAP_LIVE_777")
                self.assertTrue(await db.is_user_premium(1001))

                # Duplicate payment_id on a second pending order must be blocked
                order_dup = await premium.create_paypal_order(cfg, db, 1002, "Other", "other", plan=plan_1m)
                dup_res = await premium.verify_and_fulfill_gateway_payment(cfg, db, order_dup["pay_ref"])
                self.assertEqual(dup_res["outcome"], "duplicate")
                self.assertFalse(await db.is_user_premium(1002))

        asyncio.run(_run())

    def test_handlers_web_config_and_admin_multiplan(self):
        from bot.handlers import register_handlers

        cfg = _make_config()
        db = Database()
        tmdb = TMDBClient(api_key="tmdb")
        fake_bot = _FakeBot()
        register_handlers(fake_bot, cfg, db, tmdb)

        cb_map = {fn.__name__: fn for fn in fake_bot.callback_handlers}
        msg_map = {fn.__name__: fn for fn in fake_bot.messages_handlers}

        async def _exercise():
            user = SimpleNamespace(id=5555, first_name="Tester", username="tester")
            replies = []

            async def _reply_text(text, **kwargs):
                msg = SimpleNamespace(chat=SimpleNamespace(id=5555), id=50 + len(replies), text=text, kwargs=kwargs)
                msg.edit_text = AsyncMock()
                msg.reply_text = _reply_text
                msg.delete = AsyncMock()
                replies.append((text, kwargs))
                return msg

            msg = SimpleNamespace(
                from_user=user,
                chat=SimpleNamespace(id=5555),
                command=["premium"],
                reply_text=_reply_text,
            )
            await msg_map["cmd_premium"](fake_bot, msg)
            prem_text, prem_kw = replies[-1]
            self.assertIn("1 Month", prem_text)
            self.assertIn("3 Months", prem_text)
            self.assertIn("6 Months", prem_text)
            self.assertIn("$2", prem_text)
            flat_cbs = [btn.callback_data for row in prem_kw["reply_markup"].inline_keyboard for btn in row]
            self.assertEqual(flat_cbs, ["prem:plan:1m", "prem:plan:3m", "prem:plan:6m"])

            # Select 6 Months plan -> see INR ₹449, PayPal $9, 329 Stars
            q_plan = SimpleNamespace(
                from_user=user,
                data="prem:plan:6m",
                answer=AsyncMock(),
                message=SimpleNamespace(chat=SimpleNamespace(id=5555), id=77, edit_text=AsyncMock(), reply_text=_reply_text),
            )
            await cb_map["cb_premium"](fake_bot, q_plan)
            plan_txt = q_plan.message.edit_text.call_args.args[0]
            plan_kb = q_plan.message.edit_text.call_args.kwargs["reply_markup"]
            plan_cbs = [b.callback_data for r in plan_kb.inline_keyboard for b in r]
            self.assertIn("₹449", plan_txt)
            self.assertIn("$9 USD", plan_txt)
            self.assertEqual(plan_cbs[0], "prem:pay:rzp_qr:6m")
            self.assertIn("prem:pay:rzp:6m", plan_cbs)
            self.assertIn("prem:pay:paypal:6m", plan_cbs)
            self.assertIn("prem:pay:stars:6m", plan_cbs)

            # Admin /setplan & /admin -> Payments / Plans panels
            admin_user = SimpleNamespace(id=849188964, first_name="Admin", username="admin")
            set_msg = SimpleNamespace(
                from_user=admin_user,
                chat=SimpleNamespace(id=849188964),
                command=["setplan", "1m", "99", "69", "2.0", "30"],
                reply_text=_reply_text,
            )
            await msg_map["cmd_setplan"](fake_bot, set_msg)
            self.assertIn("$2 USD", replies[-1][0])

            # Stars 6m checkout -> on_successful_payment grants 180 days (not 30!)
            q_stars = SimpleNamespace(
                from_user=user,
                data="prem:pay:stars:6m",
                answer=AsyncMock(),
                message=SimpleNamespace(chat=SimpleNamespace(id=5555), id=78, reply_text=_reply_text),
            )
            await cb_map["cb_premium"](fake_bot, q_stars)
            inv = fake_bot.sent_invoices[-1]
            await msg_map["on_successful_payment"](
                fake_bot,
                SimpleNamespace(
                    from_user=user,
                    successful_payment=SimpleNamespace(invoice_payload=inv["payload"], telegram_payment_charge_id="tg_6m_ok"),
                ),
            )
            prof = await db.get_user_profile(5555)
            self.assertTrue(prof["is_premium"])
            # 180 days granted (>= 179 days ahead)
            self.assertGreater(prof["premium_until"] - inv.get("now", prof["last_seen"]), 170 * 86400)

            # Admin /admin -> Payments & Manage Plans toggles
            q_adm = SimpleNamespace(
                from_user=admin_user,
                data="adm:pay",
                answer=AsyncMock(),
                message=SimpleNamespace(chat=SimpleNamespace(id=849188964), id=79, edit_text=AsyncMock(), reply_text=_reply_text),
            )
            await cb_map["cb_admin"](fake_bot, q_adm)
            pay_panel_txt = q_adm.message.edit_text.call_args.args[0]
            self.assertIn("PayPal (USD):", pay_panel_txt)
            self.assertIn("Keys ✅", pay_panel_txt)

            q_adm.data = "adm:pay_plans"
            await cb_map["cb_admin"](fake_bot, q_adm)
            plans_txt = q_adm.message.edit_text.call_args.args[0]
            self.assertIn("Manage Premium Plans", plans_txt)

            q_adm.data = "adm:plan_toggle:3m"
            await cb_map["cb_admin"](fake_bot, q_adm)
            self.assertFalse((await premium.get_plan_by_id(db, cfg, "3m", enabled_only=False))["enabled"])
            await cb_map["cb_admin"](fake_bot, q_adm)  # toggle back ON

            # PayPal 1m callback checkout -> Verify callback activates Premium for user 7777
            pp_user = SimpleNamespace(id=7777, first_name="Intl", username="intluser")

            def _pp_http(method, url, kwargs):
                if url.endswith("/v1/oauth2/token"):
                    return _FakeHttpResp(200, {"access_token": "tok_cb", "expires_in": 3600})
                if url.endswith("/v2/checkout/orders"):
                    return _FakeHttpResp(201, {
                        "id": "ORD_CB_01",
                        "links": [{"rel": "approve", "href": "https://www.paypal.com/checkoutnow?token=ORD_CB_01"}],
                    })
                if url.endswith("/v2/checkout/orders/ORD_CB_01"):
                    return _FakeHttpResp(200, {
                        "id": "ORD_CB_01",
                        "status": "COMPLETED",
                        "purchase_units": [{"payments": {"captures": [{"id": "CAP_CB_01"}]}}],
                    })
                raise AssertionError(f"Unexpected PayPal URL: {url}")

            with patch.object(premium, "create_http_session", side_effect=lambda **kw: _FakeSession(_pp_http)):
                q_pp = SimpleNamespace(
                    from_user=pp_user,
                    data="prem:pay:paypal:1m",
                    answer=AsyncMock(),
                    message=SimpleNamespace(chat=SimpleNamespace(id=7777), id=80, reply_text=_reply_text),
                )
                await cb_map["cb_premium"](fake_bot, q_pp)
                pp_post_txt, pp_post_kw = replies[-1]
                self.assertIn("$2 USD", pp_post_txt)
                pp_btns = [b for r in pp_post_kw["reply_markup"].inline_keyboard for b in r]
                self.assertEqual(pp_btns[0].url, "https://www.paypal.com/checkoutnow?token=ORD_CB_01")
                chk_cb = next(b.callback_data for b in pp_btns if b.callback_data and b.callback_data.startswith("prem:chk:"))

                q_chk = SimpleNamespace(
                    from_user=pp_user,
                    data=chk_cb,
                    answer=AsyncMock(),
                    message=SimpleNamespace(chat=SimpleNamespace(id=7777), id=81, reply_text=_reply_text),
                )
                await cb_map["cb_premium"](fake_bot, q_chk)
                self.assertTrue(await db.is_user_premium(7777))

            # Clean up any background poller tasks created during handler test
            for task in list(asyncio.all_tasks()):
                if task is not asyncio.current_task() and not task.done():
                    task.cancel()

            # Web /api/config exposes 1m/3m/6m + paypal_enabled + price_usd + player ad timer
            app = create_web_app(cfg, tmdb, db=db)
            cfg_handler = next(
                r.handler for r in app.router.routes()
                if getattr(r.resource, "canonical", "") == "/api/config"
            )
            resp = await cfg_handler(make_mocked_request("GET", "/api/config", app=app))
            data = json.loads(resp.text)
            self.assertTrue(data["premium"]["paypal_enabled"])
            self.assertEqual(data["premium"]["price_usd"], 2.0)
            self.assertEqual(len(data["premium"]["plans"]), 3)
            self.assertTrue(data["monetag"]["player_timer_enabled"])
            self.assertEqual(data["monetag"]["player_first_ad_seconds"], 300)
            self.assertEqual(data["monetag"]["player_repeat_ad_seconds"], 900)

            # Admin Monetag Player Timer controls & /setadtimer command
            q_ads = SimpleNamespace(
                from_user=admin_user,
                data="adm:ads",
                answer=AsyncMock(),
                message=SimpleNamespace(chat=SimpleNamespace(id=849188964), id=82, edit_text=AsyncMock(), reply_text=_reply_text),
            )
            await cb_map["cb_admin"](fake_bot, q_ads)
            ads_txt = q_ads.message.edit_text.call_args.args[0]
            self.assertIn("Player Watch Timer:", ads_txt)
            self.assertIn("1st Ad After Open:", ads_txt)

            q_ads.data = "adm:ads_pfirst"
            await cb_map["cb_admin"](fake_bot, q_ads)
            q_ads.data = "adm:ads_prepeat"
            await cb_map["cb_admin"](fake_bot, q_ads)
            q_ads.data = "adm:ads_ptimer"
            await cb_map["cb_admin"](fake_bot, q_ads)
            from core.ads_config import get_monetag_config
            mc = await get_monetag_config(db, cfg)
            self.assertFalse(mc["player_timer_enabled"])

            set_ad_msg = SimpleNamespace(
                from_user=admin_user,
                chat=SimpleNamespace(id=849188964),
                command=["setadtimer", "3", "12"],
                reply_text=_reply_text,
            )
            await msg_map["cmd_setadtimer"](fake_bot, set_ad_msg)
            mc2 = await get_monetag_config(db, cfg)
            self.assertTrue(mc2["player_timer_enabled"])
            self.assertEqual(mc2["player_first_ad_seconds"], 180)
            self.assertEqual(mc2["player_repeat_ad_seconds"], 720)

            # Static HTML/CSS/JS check for Rotate + Landscape CSS + Top Next-Ad Countdown
            html_src = (ROOT / "web" / "static" / "index.html").read_text(encoding="utf-8")
            css_src = (ROOT / "web" / "static" / "styles.css").read_text(encoding="utf-8")
            js_src = (ROOT / "web" / "static" / "app.js").read_text(encoding="utf-8")
            self.assertIn("playerRotateBtn", html_src)
            self.assertIn("playerAdCountdownPill", html_src)
            self.assertIn("fsAdCountdownPill", html_src)
            self.assertIn(".player-frame-container.pseudo-rotated", css_src)
            self.assertIn("rotate(90deg)", css_src)
            self.assertIn("startPlayerAdTimer", js_src)
            self.assertIn("enterMobileLandscape", js_src)

        asyncio.run(_exercise())

    def test_razorpay_upi_qr_and_clean_crop(self):
        import io
        from PIL import Image, ImageDraw
        from bot.handlers import register_handlers

        # Build synthetic 300x500 Razorpay poster PNG with header bar + middle dark QR square
        poster = Image.new("RGB", (300, 500), "white")
        draw = ImageDraw.Draw(poster)
        draw.rectangle([20, 20, 280, 60], fill=(10, 10, 10))     # top header (<20%)
        draw.rectangle([70, 140, 230, 300], fill=(5, 5, 5))     # QR area (20%..70%)
        draw.rectangle([50, 390, 250, 460], fill=(15, 15, 15))  # bottom text (>70%)
        raw_buf = io.BytesIO()
        poster.save(raw_buf, format="PNG")
        poster_bytes = raw_buf.getvalue()

        cropped_bytes = premium.crop_clean_qr(poster_bytes)
        cropped_img = Image.open(io.BytesIO(cropped_bytes))
        self.assertEqual(cropped_img.size[0], cropped_img.size[1])
        self.assertLess(cropped_img.size[1], 300)

        cfg = _make_config()
        db = Database()
        tmdb = TMDBClient(api_key="tmdb")
        fake_bot = _FakeBot()
        register_handlers(fake_bot, cfg, db, tmdb)
        cb_map = {fn.__name__: fn for fn in fake_bot.callback_handlers}

        class _BinaryResp:
            status = 200

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def read(self):
                return poster_bytes

            async def text(self):
                return ""

        qr_api_calls = []

        def _rzp_qr_http(method, url, kwargs):
            qr_api_calls.append((method, url, kwargs.get("json")))
            if url == "https://api.razorpay.com/v1/payments/qr_codes":
                pl = kwargs.get("json") or {}
                # Exercise close_by retry fallback on first call, succeed on retry!
                if "close_by" in pl:
                    return _FakeHttpResp(400, {"error": {"description": "close_by is not allowed"}})
                return _FakeHttpResp(201, {"id": "qr_RZP_001", "image_url": "https://rzp.io/i/qr001.png"})
            if url == "https://rzp.io/i/qr001.png":
                return _BinaryResp()
            if url == "https://api.razorpay.com/v1/payments/qr_codes/qr_RZP_001":
                return _FakeHttpResp(200, {
                    "id": "qr_RZP_001",
                    "status": "closed",
                    "payments_amount_received": 9900,
                    "payments_count_received": 1,
                    "payments": [{"id": "pay_UPI_9900"}],
                })
            raise AssertionError(f"Unexpected QR URL: {method} {url}")

        async def _run_qr():
            user = SimpleNamespace(id=8888, first_name="QRUser", username="qruser")
            photo_posts = []

            async def _reply_photo(photo, caption="", **kwargs):
                msg = SimpleNamespace(
                    chat=SimpleNamespace(id=8888),
                    id=200 + len(photo_posts),
                    photo=[SimpleNamespace(file_id="f1")],
                    caption=caption,
                    kwargs=kwargs,
                )
                msg.delete = AsyncMock()
                msg.reply_text = AsyncMock()
                photo_posts.append((photo, caption, kwargs))
                return msg

            async def _reply_text(text, **kwargs):
                m = SimpleNamespace(chat=SimpleNamespace(id=8888), id=300, text=text)
                m.edit_text = AsyncMock()
                m.delete = AsyncMock()
                return m

            with patch.object(premium, "create_http_session", side_effect=lambda **kw: _FakeSession(_rzp_qr_http)):
                q_qr = SimpleNamespace(
                    from_user=user,
                    data="prem:pay:rzp_qr:1m",
                    answer=AsyncMock(),
                    message=SimpleNamespace(chat=SimpleNamespace(id=8888), id=90, reply_text=_reply_text, reply_photo=_reply_photo),
                )
                await cb_map["cb_premium"](fake_bot, q_qr)
                self.assertEqual(len(photo_posts), 1)
                photo_bio, qr_cap, qr_kw = photo_posts[0]
                self.assertGreater(len(photo_bio.getvalue()), 100)
                self.assertIn("UPI QR (Scan &amp; Pay)", qr_cap)
                self.assertIn("₹99", qr_cap)
                chk_cb = qr_kw["reply_markup"].inline_keyboard[0][0].callback_data
                self.assertTrue(chk_cb.startswith("prem:chk:QR_"))

                # Verify payment -> activates 30 days Premium cleanly
                q_chk = SimpleNamespace(
                    from_user=user,
                    data=chk_cb,
                    answer=AsyncMock(),
                    message=SimpleNamespace(chat=SimpleNamespace(id=8888), id=91, reply_text=_reply_text),
                )
                await cb_map["cb_premium"](fake_bot, q_chk)
                self.assertTrue(await db.is_user_premium(8888))

                # Ensure close_by retry succeeded cleanly
                post_qr_calls = [u for m, u, _ in qr_api_calls if m == "POST" and u.endswith("/qr_codes")]
                self.assertEqual(len(post_qr_calls), 2)

                # Test cancelling a QR photo message deletes cleanly instead of edit_text error
                q_qr2 = SimpleNamespace(
                    from_user=user,
                    data="prem:pay:rzp_qr:1m",
                    answer=AsyncMock(),
                    message=SimpleNamespace(chat=SimpleNamespace(id=8888), id=92, reply_text=_reply_text, reply_photo=_reply_photo),
                )
                await cb_map["cb_premium"](fake_bot, q_qr2)
                cancel_cb = photo_posts[1][2]["reply_markup"].inline_keyboard[1][1].callback_data
                qr_msg_mock = SimpleNamespace(
                    chat=SimpleNamespace(id=8888),
                    id=201,
                    photo=[SimpleNamespace(file_id="f2")],
                    delete=AsyncMock(),
                    reply_text=AsyncMock(),
                )
                q_cancel = SimpleNamespace(from_user=user, data=cancel_cb, answer=AsyncMock(), message=qr_msg_mock)
                await cb_map["cb_premium"](fake_bot, q_cancel)
                qr_msg_mock.delete.assert_awaited_once()
                qr_msg_mock.reply_text.assert_awaited_once()

            # Toggle UPI QR & Link controls in /admin -> Payments
            admin_user = SimpleNamespace(id=849188964, first_name="Admin", username="admin")
            q_adm = SimpleNamespace(
                from_user=admin_user,
                data="adm:pay",
                answer=AsyncMock(),
                message=SimpleNamespace(chat=SimpleNamespace(id=849188964), id=95, edit_text=AsyncMock(), reply_text=_reply_text),
            )
            await cb_map["cb_admin"](fake_bot, q_adm)
            self.assertIn("Razorpay UPI QR:", q_adm.message.edit_text.call_args.args[0])
            q_adm.data = "adm:pay_qr"
            await cb_map["cb_admin"](fake_bot, q_adm)
            self.assertFalse((await premium.get_payment_config(db))["rzp_qr_enabled"])
            await cb_map["cb_admin"](fake_bot, q_adm)

            for task in list(asyncio.all_tasks()):
                if task is not asyncio.current_task() and not task.done():
                    task.cancel()

        asyncio.run(_run_qr())


if __name__ == "__main__":
    unittest.main()
