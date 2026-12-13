from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

from aiogram import Bot
from aiohttp import web

from config import RARITY_FOLDERS, RARITY_META, Config
from db import Database
from handlers.user import check_subscriptions, get_support_contact
from legal import get_privacy_policy_text, get_terms_of_service_parts
from order_service import deliver_confirmed_order, start_cart_checkout
from platega import PlategaClient, PlategaError, generate_qr_png

logger = logging.getLogger(__name__)


def verify_telegram_init_data(init_data: str, bot_token: str) -> dict[str, Any] | None:
    """Проверяет подпись Telegram WebApp initData по официальному алгоритму HMAC-SHA256."""
    if not init_data or not bot_token:
        return None
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = pairs.pop("hash", None)
        if not received_hash:
            return None

        data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
        secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
        expected_hash = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()

        if not hmac.compare_digest(expected_hash, received_hash):
            return None

        user_raw = pairs.get("user")
        if not user_raw:
            return None
        user_obj = json.loads(user_raw)
        if not isinstance(user_obj, dict) or "id" not in user_obj:
            return None
        return user_obj
    except Exception as exc:
        logger.debug("initData validation error: %s", exc)
        return None


def _build_pet_payload(pet: dict[str, Any]) -> dict[str, Any]:
    rarity_title, rarity_emoji, _ = RARITY_META.get(pet["rarity"], (pet["rarity"], "🐾", 0))
    return {
        "id": int(pet["id"]),
        "slug": pet["slug"],
        "name": pet["name"],
        "rarity": pet["rarity"],
        "rarity_title": rarity_title,
        "rarity_emoji": rarity_emoji,
        "price": int(pet["price"]),
        "stock": int(pet["stock"]),
        "sort_order": int(pet["sort_order"]),
    }


def create_web_app(
    bot: Bot,
    db: Database,
    config: Config,
    platega: PlategaClient,
) -> web.Application:
    app = web.Application()

    async def handle_health(_request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    async def handle_index(_request: web.Request) -> web.StreamResponse:
        index_path = config.webapp_dir / "index.html"
        if not index_path.exists():
            return web.Response(text="Mini App index.html not found", status=404)
        return web.FileResponse(index_path, headers={"Cache-Control": "no-cache"})

    async def handle_media(request: web.Request) -> web.StreamResponse:
        rel_path = request.match_info.get("rel_path", "")
        # Защита от path traversal
        try:
            target = (config.media_dir / rel_path).resolve()
            media_root = config.media_dir.resolve()
            if not str(target).startswith(str(media_root)) or not target.is_file():
                return web.Response(status=404, text="Not found")
        except Exception:
            return web.Response(status=404, text="Not found")

        headers = {
            "Cache-Control": "public, max-age=86400",
            "Access-Control-Allow-Origin": "*",
        }
        if target.suffix.lower() == ".riv":
            return web.Response(
                body=target.read_bytes(),
                content_type="application/octet-stream",
                headers=headers,
            )
        return web.FileResponse(target, headers=headers)

    async def handle_bootstrap(request: web.Request) -> web.Response:
        init_data = request.headers.get("X-Telegram-Init-Data", "")
        tg_user = verify_telegram_init_data(init_data, config.bot_token)

        subscribed = True
        missing: list[dict[str, str]] = []
        if tg_user:
            subscribed, missing_raw = await check_subscriptions(bot, int(tg_user["id"]), config, db)
            missing = [{"label": lbl, "url": url} for lbl, url in missing_raw]

        pets = await db.get_pets_with_stock("all")
        support = await get_support_contact(db, config)
        test_mode = await db.get_bool_setting("platega_test_mode", default=True)
        privacy_url = (await db.get_setting("privacy_url", "")).strip()
        terms_url = (await db.get_setting("terms_url", "")).strip()

        return web.json_response(
            {
                "ok": True,
                "user": {
                    "id": tg_user["id"],
                    "first_name": tg_user.get("first_name", ""),
                    "username": tg_user.get("username", ""),
                }
                if tg_user
                else None,
                "subscribed": subscribed,
                "missing_channels": missing,
                "rarities": [
                    {"slug": slug, "title": title, "emoji": emoji}
                    for slug, title, emoji in RARITY_FOLDERS
                ],
                "pets": [_build_pet_payload(p) for p in pets],
                "shop": {
                    "display_name": config.bot_display_name,
                    "bot_username": config.bot_username,
                    "support_contact": support,
                    "platega_test_mode": test_mode,
                    "platega_configured": platega.is_configured,
                    "max_transaction_amount": config.max_transaction_amount,
                    "reservation_minutes": config.reservation_minutes,
                    "privacy_url": privacy_url,
                    "terms_url": terms_url,
                },
            }
        )

    async def handle_docs(_request: web.Request) -> web.Response:
        support = await get_support_contact(db, config)
        privacy = get_privacy_policy_text(config.bot_display_name, support)
        terms = "\n\n".join(get_terms_of_service_parts(config.bot_display_name, support))
        return web.json_response(
            {
                "ok": True,
                "privacy_html": privacy.replace("\n", "<br>"),
                "terms_html": terms.replace("\n", "<br>"),
                "support_contact": support,
            }
        )

    async def handle_create_order(request: web.Request) -> web.Response:
        init_data = request.headers.get("X-Telegram-Init-Data", "")
        tg_user = verify_telegram_init_data(init_data, config.bot_token)
        if not tg_user:
            return web.json_response(
                {"ok": False, "error": "Откройте магазин внутри Telegram-бота, чтобы совершить покупку."},
                status=401,
            )

        user_id = int(tg_user["id"])
        username = tg_user.get("username")

        subscribed, missing_raw = await check_subscriptions(bot, user_id, config, db)
        if not subscribed:
            return web.json_response(
                {
                    "ok": False,
                    "need_subscription": True,
                    "missing_channels": [{"label": lbl, "url": url} for lbl, url in missing_raw],
                    "error": "Сначала подпишитесь на канал и чат!",
                },
                status=403,
            )

        try:
            body = await request.json()
            raw_items = body.get("items")
            cart_items: list[tuple[int, int]] = []
            if isinstance(raw_items, list) and raw_items:
                for entry in raw_items:
                    pid = int(entry.get("pet_id", 0))
                    qty = int(entry.get("qty", 1))
                    if pid > 0 and qty > 0:
                        cart_items.append((pid, qty))
            else:
                pid = int(body.get("pet_id", 0))
                if pid > 0:
                    cart_items.append((pid, 1))
            if not cart_items:
                raise ValueError("empty cart")
        except Exception:
            return web.json_response({"ok": False, "error": "Корзина пуста или некорректный запрос"}, status=400)

        res = await start_cart_checkout(
            bot=bot,
            db=db,
            config=config,
            platega=platega,
            user_id=user_id,
            username=username,
            cart_items=cart_items,
        )
        if not res.ok:
            return web.json_response({"ok": False, "error": res.error}, status=400)

        if res.mode == "demo":
            support = await get_support_contact(db, config)
            return web.json_response(
                {
                    "ok": True,
                    "mode": "demo",
                    "amount": res.total_amount,
                    "summary": res.summary,
                    "support_contact": support,
                    "message": (
                        f"Автоматическая оплата через Platega проходит финальное подключение. "
                        f"Для покупки прямо сейчас напишите в поддержку: {support}"
                    ),
                }
            )

        order = res.order
        qr_b64 = base64.b64encode(generate_qr_png(res.payment_url)).decode("ascii")
        return web.json_response(
            {
                "ok": True,
                "mode": "platega",
                "order_id": int(order["id"]),
                "amount": int(order["amount"]),
                "pet_name": order.get("items_summary") or order["pet_name"],
                "summary": order.get("items_summary") or order["pet_name"],
                "payment_url": res.payment_url,
                "qr_data_url": f"data:image/png;base64,{qr_b64}",
                "verified_live": res.verified_live,
                "reservation_minutes": config.reservation_minutes,
            }
        )

    async def handle_order_status(request: web.Request) -> web.Response:
        init_data = request.headers.get("X-Telegram-Init-Data", "")
        tg_user = verify_telegram_init_data(init_data, config.bot_token)
        if not tg_user:
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

        order_id = int(request.match_info["order_id"])
        order = await db.get_order(order_id)
        if not order or int(order["user_id"]) != int(tg_user["id"]):
            return web.json_response({"ok": False, "error": "Заказ не найден"}, status=404)

        if order["status"] == "pending" and order.get("platega_tx_id") and platega.is_configured:
            try:
                p_status, _data = await platega.get_transaction_status(order["platega_tx_id"])
                if p_status == "CONFIRMED":
                    confirmed = await db.confirm_order(order_id)
                    if confirmed:
                        await deliver_confirmed_order(bot, db, config, confirmed)
                        order = confirmed
                elif p_status in ("CANCELED", "CANCELLED", "EXPIRED", "FAILED"):
                    await db.cancel_order(order_id, "canceled")
                    order = await db.get_order(order_id) or order
            except PlategaError:
                pass

        delivered_items = (
            [
                {"pet_name": item["pet_name"], "gift_url": item.get("gift_url")}
                for item in order.get("items", [])
            ]
            if order["status"] == "confirmed"
            else []
        )
        return web.json_response(
            {
                "ok": True,
                "order_id": int(order["id"]),
                "status": order["status"],
                "pet_name": order.get("items_summary") or order["pet_name"],
                "summary": order.get("items_summary") or order["pet_name"],
                "amount": int(order["amount"]),
                "gift_url": order["gift_url"] if order["status"] == "confirmed" else None,
                "items": delivered_items,
            }
        )

    async def handle_cancel_order(request: web.Request) -> web.Response:
        init_data = request.headers.get("X-Telegram-Init-Data", "")
        tg_user = verify_telegram_init_data(init_data, config.bot_token)
        if not tg_user:
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

        order_id = int(request.match_info["order_id"])
        order = await db.get_order(order_id)
        if not order or int(order["user_id"]) != int(tg_user["id"]):
            return web.json_response({"ok": False, "error": "Заказ не найден"}, status=404)

        cancelled = await db.cancel_order(order_id, "canceled")
        return web.json_response({"ok": True, "cancelled": cancelled})

    async def _agent_token() -> str:
        return config.agent_token or (await db.get_setting("agent_token", "")).strip()

    async def _agent_authorized(request: web.Request) -> bool:
        expected = await _agent_token()
        provided = request.headers.get("X-Agent-Token", "").strip()
        if not expected or not provided:
            return False
        return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))

    async def handle_agent_health(_request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "service": "yandex-check-agent", "checker": "1.2.0"})

    async def handle_agent_ping(request: web.Request) -> web.Response:
        if not await _agent_authorized(request):
            return web.json_response({"ok": False, "error": "bad token"}, status=403)
        status = await db.get_agent_status()
        return web.json_response(
            {
                "ok": True,
                "server_time": int(time.time()),
                "agent": {
                    "online": bool(status.get("online")),
                    "agent_id": status.get("agent_id", ""),
                    "checks": status.get("checks", 0),
                    "captcha": status.get("captcha", 0),
                },
            }
        )

    async def handle_agent_poll(request: web.Request) -> web.Response:
        """Long-poll: агент забирает задачу проверки ссылки."""
        if not await _agent_authorized(request):
            return web.json_response({"ok": False, "error": "bad token"}, status=403)

        try:
            body = await request.json()
            if not isinstance(body, dict):
                body = {}
        except Exception:
            body = {}

        agent_id = str(body.get("agent_id") or "agent").strip()[:64] or "agent"
        hostname = str(body.get("hostname") or "").strip()[:128]
        version = str(body.get("version") or "").strip()[:32]
        try:
            wait = float(body.get("wait_seconds") or 15)
        except (TypeError, ValueError):
            wait = 15.0
        wait = max(1.0, min(wait, 25.0))

        await db.touch_agent(
            agent_id,
            hostname=hostname,
            version=version,
            info={"user_agent": request.headers.get("User-Agent", "")[:200]},
        )

        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait
        last_touch = loop.time()
        task = await db.claim_check_task(agent_id)

        while task is None and loop.time() < deadline:
            await asyncio.sleep(0.25)
            if loop.time() - last_touch >= 5:
                await db.touch_agent(agent_id, hostname=hostname, version=version)
                last_touch = loop.time()
            task = await db.claim_check_task(agent_id)

        if task is None:
            return web.json_response({"ok": True, "task": None, "poll_after": 1})

        logger.info("Agent %s picked task #%s (%s)", agent_id, task["id"], task.get("pet_slug"))
        return web.json_response(
            {
                "ok": True,
                "task": {
                    "id": int(task["id"]),
                    "url": task["url"],
                    "pet_slug": task.get("pet_slug", ""),
                    "pet_name": task.get("pet_name", ""),
                    "cookie": task.get("cookie", ""),
                    "expires_at": int(task.get("expires_at") or 0),
                },
            }
        )

    async def handle_agent_result(request: web.Request) -> web.Response:
        """Агент возвращает результат проверки."""
        if not await _agent_authorized(request):
            return web.json_response({"ok": False, "error": "bad token"}, status=403)

        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("body must be object")
        except Exception:
            return web.json_response({"ok": False, "error": "invalid json"}, status=400)

        agent_id = str(body.get("agent_id") or "agent").strip()[:64] or "agent"
        try:
            task_id = int(body.get("task_id") or 0)
        except (TypeError, ValueError):
            task_id = 0
        result = body.get("result")
        if task_id <= 0 or not isinstance(result, dict):
            return web.json_response({"ok": False, "error": "task_id/result required"}, status=400)

        accepted = await db.complete_check_task(task_id, agent_id, result)
        await db.touch_agent(agent_id)
        logger.info(
            "Agent %s result task #%s -> %s (%s)",
            agent_id,
            task_id,
            result.get("status"),
            result.get("invitee_status", ""),
        )
        return web.json_response({"ok": True, "accepted": bool(accepted)})

    async def handle_platega_webhook(request: web.Request) -> web.Response:
        """Официальный Webhook Platega (POST /webhook/platega)."""
        if not platega.is_configured:
            return web.Response(status=200, text="ok")

        req_mid = request.headers.get("X-MerchantId", "").strip()
        req_sec = request.headers.get("X-Secret", "").strip()
        if req_mid != config.platega_merchant_id or req_sec != config.platega_secret:
            logger.warning("Platega webhook rejected: invalid credentials")
            return web.Response(status=403, text="forbidden")

        try:
            data = await request.json()
        except Exception:
            return web.Response(status=400, text="invalid json")

        tx_id = str(data.get("id") or data.get("transactionId") or "").strip()
        status = str(data.get("status") or "").upper()
        logger.info("Platega webhook received: id=%s status=%s", tx_id, status)

        if tx_id:
            order = await db.get_order_by_tx_or_uuid(tx_id)
            if order:
                if status == "CONFIRMED":
                    confirmed = await db.confirm_order(int(order["id"]))
                    if confirmed:
                        await deliver_confirmed_order(bot, db, config, confirmed)
                elif status in ("CANCELED", "CANCELLED", "EXPIRED", "FAILED"):
                    await db.cancel_order(int(order["id"]), "canceled")

        # Platega ожидает 200 OK
        return web.Response(status=200, text="OK")

    app.router.add_get("/health", handle_health)
    app.router.add_get("/", handle_index)
    app.router.add_get("/api/bootstrap", handle_bootstrap)
    app.router.add_get("/api/docs", handle_docs)
    app.router.add_post("/api/order", handle_create_order)
    app.router.add_get("/api/order/{order_id:\\d+}", handle_order_status)
    app.router.add_post("/api/order/{order_id:\\d+}/cancel", handle_cancel_order)
    app.router.add_post("/webhook/platega", handle_platega_webhook)

    # API домашнего агента проверки ссылок (российский IP + куки Яндекса)
    app.router.add_get("/api/agent/health", handle_agent_health)
    app.router.add_get("/api/agent/ping", handle_agent_ping)
    app.router.add_post("/api/agent/poll", handle_agent_poll)
    app.router.add_post("/api/agent/result", handle_agent_result)

    return app
