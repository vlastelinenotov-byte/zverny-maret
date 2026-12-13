from __future__ import annotations

import html
import logging
import time
import uuid
from dataclasses import dataclass
from typing import Any

from aiogram import Bot

from config import Config
from db import Database
from platega import PlategaClient, PlategaError
from yandex_checker import CheckStatus, check_yandex_gift_link

logger = logging.getLogger(__name__)

# Чтобы при офлайне агента не спамить админа одинаковыми предупреждениями.
_LAST_CHECK_WARN: dict[str, float] = {}
_CHECK_WARN_INTERVAL_SEC = 600


def _should_warn_check(key: str) -> bool:
    now = time.monotonic()
    last = _LAST_CHECK_WARN.get(key, 0.0)
    if now - last < _CHECK_WARN_INTERVAL_SEC:
        return False
    _LAST_CHECK_WARN[key] = now
    return True


@dataclass(slots=True)
class CheckoutResult:
    ok: bool
    mode: str = "platega"  # "platega" | "demo" | "error"
    error: str = ""
    order: dict[str, Any] | None = None
    payment_url: str = ""
    verified_live: bool = False
    check_note: str = ""
    total_amount: int = 0
    summary: str = ""


async def notify_admins(bot: Bot, config: Config, text: str) -> None:
    for admin_id in config.admin_ids:
        try:
            await bot.send_message(admin_id, text)
        except Exception as exc:
            logger.warning("Failed to notify admin %s: %s", admin_id, exc)


async def deliver_confirmed_order(bot: Bot, db: Database, config: Config, order: dict[str, Any]) -> None:
    """Выдаёт все оплаченные ссылки заказа покупателю в Telegram и уведомляет админов."""
    items = order.get("items") or []
    summary = order.get("items_summary") or order.get("pet_name") or f"Заказ #{order['id']}"
    amount = int(order["amount"])

    if len(items) <= 1:
        gift_url = (items[0]["gift_url"] if items else order.get("gift_url")) or ""
        pet_name = (items[0]["pet_name"] if items else order.get("pet_name")) or "Зверёк"
        links_block = f"🎁 <b>Ваша подарочная ссылка ({html.escape(pet_name)}):</b>\n{html.escape(gift_url)}"
    else:
        lines = ["🎁 <b>Ваши подарочные ссылки:</b>"]
        for idx, item in enumerate(items, start=1):
            lines.append(f"{idx}. <b>{html.escape(item['pet_name'])}</b>: {html.escape(item.get('gift_url') or '')}")
        links_block = "\n".join(lines)

    buyer_text = (
        f"🎉 <b>Оплата прошла успешно!</b>\n\n"
        f"🐾 Позиции: <b>{html.escape(summary)}</b>\n"
        f"💰 Сумма: <b>{amount} ₽</b>\n"
        f"🧾 Заказ: <code>#{order['id']}</code>\n\n"
        f"{links_block}\n\n"
        f"Перейдите по ссылке на телефоне с приложением Яндекс Маркета, чтобы забрать зверьков в коллекцию.\n"
        f"Если возникнут вопросы — нажмите «💬 Поддержка»."
    )
    try:
        await bot.send_message(order["user_id"], buyer_text, disable_web_page_preview=True)
    except Exception as exc:
        logger.exception("Failed to send gift links to user %s for order %s: %s", order["user_id"], order["id"], exc)

    user_ref = f"@{order['username']}" if order.get("username") else f"ID {order['user_id']}"
    await notify_admins(
        bot,
        config,
        f"✅ <b>Продажа #{order['id']}</b>\n"
        f"Покупатель: {html.escape(user_ref)}\n"
        f"Состав: <b>{html.escape(summary)}</b>\n"
        f"Сумма: <b>{amount} ₽</b>\n"
        f"Выдано ссылок: <b>{max(len(items), 1)}</b>",
    )


async def _release_all(db: Database, reserved_items: list[dict[str, Any]]) -> None:
    for item in reserved_items:
        try:
            await db.release_link(int(item["link_id"]))
        except Exception:
            pass


async def start_cart_checkout(
    bot: Bot,
    db: Database,
    config: Config,
    platega: PlategaClient,
    user_id: int,
    username: str | None,
    cart_items: list[tuple[int, int]],
) -> CheckoutResult:
    """Единая логика покупки одного зверька или корзины из нескольких зверьков:
    1. Считает сумму и строго проверяет лимит <= 10 000 ₽
    2. Резервирует ссылки на все позиции + делает SSR-проверку каждой ссылки в Яндекс Маркете
    3. При нехватке рабочих ссылок откатывает все брони (атомарно!)
    4. Создаёт одну транзакцию СБП QR в Platega на всю корзину
    """
    # Группируем одинаковые pet_id
    merged: dict[int, int] = {}
    for pet_id, qty in cart_items:
        if qty > 0:
            merged[int(pet_id)] = merged.get(int(pet_id), 0) + int(qty)

    if not merged:
        return CheckoutResult(ok=False, mode="error", error="Корзина пуста.")

    pets_map: dict[int, dict[str, Any]] = {}
    total_amount = 0
    summary_parts: list[str] = []

    for pet_id, qty in merged.items():
        pet = await db.get_pet(pet_id)
        if not pet:
            return CheckoutResult(ok=False, mode="error", error="Один из выбранных зверьков не найден.")
        if int(pet["stock"]) < qty:
            return CheckoutResult(
                ok=False,
                mode="error",
                error=f"К сожалению, выбранного количества «{pet['name']}» сейчас нет в наличии.",
            )
        pets_map[pet_id] = pet
        total_amount += int(pet["price"]) * qty
        summary_parts.append(f"{pet['name']} ×{qty}" if qty > 1 else pet["name"])

    summary = ", ".join(summary_parts)

    if total_amount <= 0 or total_amount > config.max_transaction_amount:
        return CheckoutResult(
            ok=False,
            mode="error",
            error=(
                f"Сумма корзины ({total_amount:,} ₽) превышает лимит одной транзакции "
                f"({config.max_transaction_amount:,} ₽). Уберите часть позиций и оформите двумя заказами."
            ).replace(",", " "),
        )

    link_check_enabled = await db.get_bool_setting("link_check_enabled", default=True)
    link_check_strict = await db.get_bool_setting("link_check_strict", default=False)
    link_check_mode = (await db.get_setting("link_check_mode", "agent")).strip().lower()
    if link_check_mode not in {"agent", "direct"}:
        link_check_mode = "direct"
    yandex_cookie = (await db.get_setting("yandex_cookie", "")).strip() or config.yandex_cookie
    skip_raw = await db.get_setting("skip_check_slugs", "dzenni,nudls")
    skip_slugs = {s.strip().lower() for s in skip_raw.split(",") if s.strip()}

    reserve_sec = config.reservation_minutes * 60
    reserved_items: list[dict[str, Any]] = []
    any_verified = False

    for pet_id, qty in merged.items():
        pet = pets_map[pet_id]
        for _unit in range(qty):
            chosen_link: dict[str, Any] | None = None

            for _attempt in range(5):
                candidate = await db.reserve_next_link(pet_id, user_id, reserve_seconds=reserve_sec)
                if not candidate:
                    break

                if not link_check_enabled:
                    chosen_link = candidate
                    break

                res = await check_yandex_gift_link(
                    url=candidate["url"],
                    pet_name=pet["name"],
                    cookie_header=yandex_cookie,
                    pet_slug=pet["slug"],
                    skip_slugs=skip_slugs,
                    mode=link_check_mode,
                    db=db,
                    wait_agent_sec=float(config.agent_wait_seconds),
                )
                logger.info("Link #%s (%s) check [%s] -> %s: %s", candidate["id"], pet["slug"], link_check_mode, res.status, res.detail)

                if res.status == CheckStatus.VALID:
                    chosen_link = candidate
                    any_verified = True
                    break

                if res.status == CheckStatus.SKIPPED:
                    chosen_link = candidate
                    break

                if res.status in (CheckStatus.INVALID, CheckStatus.MISMATCH):
                    await db.mark_link_invalid(candidate["id"])
                    reason_title = (
                        "Обнаружена нерабочая ссылка!"
                        if res.status == CheckStatus.INVALID
                        else "В ссылке другой зверёк!"
                    )
                    await notify_admins(
                        bot,
                        config,
                        f"⚠️ <b>{reason_title}</b>\n"
                        f"Зверёк: <b>{html.escape(pet['name'])}</b>\n"
                        f"Ссылка #{candidate['id']}: {html.escape(candidate['url'])}\n"
                        f"Детали: {html.escape(res.detail)}\n"
                        f"Ссылка автоматически убрана из наличия.",
                    )
                    continue

                # CAPTCHA_OR_AUTH или UNKNOWN
                if _should_warn_check(f"{res.status.value}:{link_check_mode}"):
                    source = "агент на ПК" if link_check_mode == "agent" else "сервер Bothost"
                    hint = (
                        "\n💡 Проверьте, что домашний агент запущен (🟢 в /admin → Настройки)."
                        if link_check_mode == "agent"
                        else ""
                    )
                    await notify_admins(
                        bot,
                        config,
                        f"⚠️ <b>Проверка ссылки Яндекса не дала точного ответа</b>\n"
                        f"Зверёк: <b>{html.escape(pet['name'])}</b>\n"
                        f"Режим: <code>{html.escape(source)}</code>\n"
                        f"Статус: <code>{res.status.value}</code>\n"
                        f"Детали: {html.escape(res.detail)}{hint}",
                    )
                if link_check_strict:
                    await db.release_link(candidate["id"])
                    await _release_all(db, reserved_items)
                    return CheckoutResult(
                        ok=False,
                        mode="error",
                        error=(
                            "Сейчас не удалось автоматически проверить наличие зверька. "
                            "Администратор уведомлён — попробуйте через пару минут."
                        ),
                    )
                chosen_link = candidate
                break

            if not chosen_link:
                await _release_all(db, reserved_items)
                return CheckoutResult(
                    ok=False,
                    mode="error",
                    error=f"К сожалению, рабочих ссылок на «{pet['name']}» не хватило в нужном количестве.",
                )

            reserved_items.append(
                {
                    "pet_id": pet_id,
                    "link_id": int(chosen_link["id"]),
                    "price": int(pet["price"]),
                }
            )

    # В демо-режиме (пока нет ключей Platega) ссылки уже проверены на валидность — снимаем временную бронь и отдаём demo
    if not platega.is_configured:
        await _release_all(db, reserved_items)
        return CheckoutResult(
            ok=True,
            mode="demo",
            total_amount=total_amount,
            summary=summary,
            verified_live=any_verified,
        )

    order_uuid = str(uuid.uuid4())
    bot_me = await bot.get_me()
    return_url = config.platega_return_url or (f"https://t.me/{bot_me.username}" if bot_me.username else "")

    try:
        tx = await platega.create_transaction(
            order_uuid=order_uuid,
            amount=total_amount,
            description=f"{config.bot_display_name}: {summary}"[:255],
            return_url=return_url,
            failed_url=return_url,
            payload=f"user:{user_id}:items:{len(reserved_items)}",
        )
    except PlategaError as exc:
        await _release_all(db, reserved_items)
        logger.error("Platega error creating cart order: %s", exc)
        await notify_admins(bot, config, f"❌ Ошибка Platega при создании платежа: {html.escape(str(exc))}")
        return CheckoutResult(
            ok=False,
            mode="error",
            error="Не удалось сформировать платёж. Попробуйте ещё раз чуть позже или обратитесь в поддержку.",
        )

    order = await db.create_cart_order(
        user_id=user_id,
        username=username,
        items=reserved_items,
        amount=total_amount,
        items_summary=summary,
        order_uuid=order_uuid,
        platega_tx_id=tx.tx_id,
        payment_url=tx.payment_url,
        status="pending",
    )

    return CheckoutResult(
        ok=True,
        mode="platega",
        order=order,
        payment_url=tx.payment_url,
        verified_live=any_verified,
        total_amount=total_amount,
        summary=summary,
    )


async def start_checkout(
    bot: Bot,
    db: Database,
    config: Config,
    platega: PlategaClient,
    user_id: int,
    username: str | None,
    pet_id: int,
) -> CheckoutResult:
    return await start_cart_checkout(
        bot=bot,
        db=db,
        config=config,
        platega=platega,
        user_id=user_id,
        username=username,
        cart_items=[(pet_id, 1)],
    )
