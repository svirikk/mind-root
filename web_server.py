# -*- coding: utf-8 -*-
"""
Web server for the Mind Root site.
"""
import html
import logging
import os
import secrets
import time
from collections import defaultdict, deque
from pathlib import Path

from aiohttp import web
from aiogram import Bot

import storage
from keyboards import admin_order_keyboard
from order_validation import OrderError, validate_order

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("web_server")

ADMIN_WEB_BOT_TOKEN = os.environ.get("ADMIN_WEB_BOT_TOKEN", "")
_chat = os.environ.get("ADMIN_WEB_CHAT_ID") or os.environ.get("ADMIN_TG_CHAT_ID") or ""
ADMIN_WEB_CHAT_ID = int(_chat) if _chat.lstrip("-").isdigit() else None
PAYMENT_REQUISITES = os.environ.get("PAYMENT_REQUISITES", "")
BUYER_BOT_USERNAME = os.environ.get("BUYER_BOT_USERNAME", "").lstrip("@")
OWNER_TELEGRAM = os.environ.get("OWNER_TELEGRAM", "").lstrip("@")
PORT = int(os.environ.get("PORT", "8080"))

PUBLIC_DIR = Path(__file__).parent / "public"

ITEM_NAMES = {
    "mane": "Lion's Mane",
    "cord": "Cordyceps",
    "dual": "Dual Complex (Lion's Mane + Cordyceps)",
}

_hits: dict[str, deque] = defaultdict(deque)


def rate_limited(ip: str, limit: int = 5, window: int = 600) -> bool:
    now = time.time()
    q = _hits[ip]
    while q and now - q[0] > window:
        q.popleft()
    if len(q) >= limit:
        return True
    q.append(now)
    return False


def client_ip(request: web.Request) -> str:
    fwd = request.headers.get("X-Forwarded-For")
    return fwd.split(",")[0].strip() if fwd else (request.remote or "unknown")


@web.middleware
async def security_headers(request: web.Request, handler):
    resp = await handler(request)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    if request.path.startswith("/assets/"):
        resp.headers.setdefault("Cache-Control", "public, max-age=604800")
    elif request.path.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-store"
    return resp


async def handle_index(request):
    return web.FileResponse(PUBLIC_DIR / "index.html")


async def handle_legal(request):
    return web.FileResponse(PUBLIC_DIR / "legal.html")


async def handle_health(request):
    return web.Response(text="ok")


def esc(value) -> str:
    return html.escape(str(value), quote=False)


def build_card(order_id: str, o: dict) -> str:
    t = o["totals"]
    lines = "\n".join(f"• {esc(ITEM_NAMES[i['id']])} × {i['qty']}" for i in o["items"])
    contact = ""
    if o["contact_method"] or o["contact_handle"]:
        contact = f"\n💬 {esc(o['contact_method'] or '-')}: {esc(o['contact_handle'] or '-')}"
    discount = f"\nDiscount (20%): −{t['discount']} ₾" if t["discount"] else ""
    return (
        f"🌐 <b>Order #{esc(order_id)}</b> (website)\n\n{lines}\n\n"
        f"Subtotal: {t['subtotal']} ₾{discount}\n<b>Total: {t['total']} ₾</b>\n\n"
        f"👤 {esc(o['name'])}\n📞 {esc(o['phone'])}\n✉️ {esc(o['email'])}\n"
        f"🏙 {esc(o['city'])}\n🏠 {esc(o['address'])}{contact}\n"
        f"Lang: {o['lang']}\n\nStatus: <i>awaiting payment (in bot)</i>"
    )


async def handle_order(request: web.Request) -> web.Response:
    try:
        payload = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "bad json"}, status=400)

    if isinstance(payload, dict) and payload.get("website"):
        return web.json_response({"ok": True, "order_id": "MR-0000", "notified": False, "totals": {},
                                  "requisites": "", "bot_link": "", "owner_telegram": ""})

    if rate_limited(client_ip(request)):
        return web.json_response({"ok": False, "error": "too many requests"}, status=429)

    try:
        o = validate_order(payload)
    except OrderError as e:
        return web.json_response({"ok": False, "error": str(e)}, status=400)

    link_token = secrets.token_urlsafe(6).replace("-", "a").replace("_", "b")
    details = f"{o['name']}\n{o['phone']}\n{o['email']}\n{o['city']}, {o['address']}"
    order = storage.create_order(
        user_id=0,
        chat_id=0,
        lang=o["lang"],
        product="cart",
        details_raw=details,
        source="website",
        extra={
            "items": o["items"],
            "subtotal": o["totals"]["subtotal"],
            "discount": o["totals"]["discount"],
            "total": o["totals"]["total"],
            "link_token": link_token,
            "customer": {
                k: o[k] for k in ("name", "phone", "email", "city", "address", "contact_method", "contact_handle")
            },
        },
    )

    notified = False
    admin_bot = request.app.get("admin_bot")
    if admin_bot and ADMIN_WEB_CHAT_ID:
        try:
            msg = await admin_bot.send_message(
                ADMIN_WEB_CHAT_ID, build_card(order["id"], o), parse_mode="HTML",
                reply_markup=admin_order_keyboard(order["id"]),
            )
            storage.update_order(order["id"], admin_order_msg_id=msg.message_id)
            notified = True
        except Exception:
            log.exception("Failed to push order #%s to Telegram", order["id"])
    else:
        log.warning("Telegram not configured — order #%s saved but owner NOT notified", order["id"])
    storage.update_order(order["id"], notified=notified)

    bot_link = (
        f"https://t.me/{BUYER_BOT_USERNAME}?start=order_{order['id']}_{link_token}" if BUYER_BOT_USERNAME else ""
    )
    return web.json_response({
        "ok": True,
        "order_id": order["id"],
        "notified": notified,
        "totals": o["totals"],
        "requisites": PAYMENT_REQUISITES,
        "bot_link": bot_link,
        "owner_telegram": OWNER_TELEGRAM,
    })


async def handle_llms(request):
    return web.FileResponse(PUBLIC_DIR / "llms.txt", headers={"Content-Type": "text/plain; charset=utf-8"})


async def handle_robots(request):
    return web.FileResponse(PUBLIC_DIR / "robots.txt", headers={"Content-Type": "text/plain; charset=utf-8"})


async def handle_sitemap(request):
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        '  <url><loc>https://mindroot.ge/</loc><changefreq>weekly</changefreq><priority>1.0</priority></url>\n'
        '  <url><loc>https://mindroot.ge/legal</loc><changefreq>monthly</changefreq><priority>0.3</priority></url>\n'
        '</urlset>\n'
    )
    return web.Response(text=xml, content_type="application/xml", charset="utf-8")
    

async def on_cleanup(app: web.Application):
    if app.get("admin_bot"):
        await app["admin_bot"].session.close()


def make_app() -> web.Application:
    app = web.Application(client_max_size=64 * 1024, middlewares=[security_headers])
    app["admin_bot"] = Bot(token=ADMIN_WEB_BOT_TOKEN) if ADMIN_WEB_BOT_TOKEN else None
    app.router.add_get("/", handle_index)
    app.router.add_get("/legal", handle_legal)
    app.router.add_get("/llms.txt", handle_llms)
    app.router.add_get("/robots.txt", handle_robots)
    app.router.add_get("/sitemap.xml", handle_sitemap)
    app.router.add_get("/healthz", handle_health)
    app.router.add_post("/api/order", handle_order)
    app.router.add_static("/assets", PUBLIC_DIR / "assets")
    app.on_cleanup.append(on_cleanup)
    return app


if __name__ == "__main__":
    web.run_app(make_app(), host="0.0.0.0", port=PORT)
