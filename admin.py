from __future__ import annotations

import html
import re
from typing import Any

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from config import RARITY_META, Config
from db import Database
from yandex_checker import CheckStatus, check_yandex_gift_link

router = Router(name="admin")
# Админка работает ТОЛЬКО в личных сообщениях
router.message.filter(F.chat.type == ChatType.PRIVATE)
router.callback_query.filter(F.message.chat.type == ChatType.PRIVATE)

URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)


class AdminStates(StatesGroup):
    waiting_links = State()
    waiting_price = State()
    waiting_media = State()
    waiting_cookie = State()
    waiting_support = State()
    waiting_webapp_url = State()
    waiting_privacy_url = State()
    waiting_terms_url = State()


def is_admin(user_id: int | None, config: Config) -> bool:
    return bool(user_id and user_id in config.admin_ids)


def admin_main_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔗 Загрузить ссылки", callback_data="adm:add_links")],
            [InlineKeyboardButton(text="📦 Ссылки и наличие", callback_data="adm:manage_links")],
            [InlineKeyboardButton(text="💰 Изменить цены", callback_data="adm:prices")],
            [InlineKeyboardButton(text="🖼 Загрузить фото / анимацию", callback_data="adm:media")],
            [InlineKeyboardButton(text="📊 Статистика и заказы", callback_data="adm:stats")],
            [InlineKeyboardButton(text="⚙️ Настройки", callback_data="adm:settings")],
        ]
    )


def back_admin_kb(target: str = "adm:home") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="⬅️ В админ-меню", callback_data=target)]]
    )


def pets_picker_kb(pets: list[dict[str, Any]], prefix: str) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for pet in pets:
        _, emoji, _ = RARITY_META.get(pet["rarity"], ("", "🐾", 0))
        media_mark = "🖼" if (pet.get("media_file_id") or pet.get("local_media_path")) else ""
        text = f"{emoji} {pet['name']} | {pet['price']} ₽ | {pet['stock']} шт. {media_mark}".strip()
        rows.append([InlineKeyboardButton(text=text, callback_data=f"{prefix}:{pet['id']}")])
    rows.append([InlineKeyboardButton(text="⬅️ В админ-меню", callback_data="adm:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.message(Command("admin"))
async def cmd_admin(message: Message, state: FSMContext, config: Config) -> None:
    await state.clear()
    if not message.from_user or not is_admin(message.from_user.id, config):
        if not config.admin_ids and message.from_user:
            await message.answer(
                "⚠️ <code>ADMIN_IDS</code> не задан в переменных окружения.\n"
                f"Добавьте ваш ID: <code>{message.from_user.id}</code> в <code>ADMIN_IDS</code> на Bothost."
            )
        return

    await message.answer(
        "🛠 <b>Панель администратора</b>\n\nВыберите раздел:",
        reply_markup=admin_main_kb(),
    )


@router.callback_query(F.data == "adm:home")
async def cb_admin_home(callback: CallbackQuery, state: FSMContext, config: Config) -> None:
    if not is_admin(callback.from_user.id if callback.from_user else None, config):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.clear()
    if callback.message:
        try:
            await callback.message.edit_text(
                "🛠 <b>Панель администратора</b>\n\nВыберите раздел:",
                reply_markup=admin_main_kb(),
            )
        except TelegramBadRequest:
            await callback.message.answer(
                "🛠 <b>Панель администратора</b>\n\nВыберите раздел:",
                reply_markup=admin_main_kb(),
            )
    await callback.answer()


# ---------- 1. Upload Links ----------


@router.callback_query(F.data == "adm:add_links")
async def cb_add_links_pick(callback: CallbackQuery, db: Database, config: Config) -> None:
    if not is_admin(callback.from_user.id if callback.from_user else None, config):
        await callback.answer("Нет доступа", show_alert=True)
        return
    pets = await db.get_pets_with_stock("all")
    pets_sorted = sorted(pets, key=lambda x: x["sort_order"])
    if callback.message:
        await callback.message.edit_text(
            "🔗 <b>Загрузка ссылок</b>\n\nВыберите зверька, для которого хотите добавить подарочные ссылки:",
            reply_markup=pets_picker_kb(pets_sorted, "adm:addl"),
        )
    await callback.answer()


@router.callback_query(F.data.startswith("adm:addl:"))
async def cb_add_links_wait(callback: CallbackQuery, state: FSMContext, db: Database, config: Config) -> None:
    if not is_admin(callback.from_user.id if callback.from_user else None, config):
        await callback.answer("Нет доступа", show_alert=True)
        return
    pet_id = int(callback.data.split(":")[2])  # type: ignore[union-attr]
    pet = await db.get_pet(pet_id)
    if not pet:
        await callback.answer("Зверёк не найден", show_alert=True)
        return

    await state.set_state(AdminStates.waiting_links)
    await state.update_data(pet_id=pet_id)
    if callback.message:
        await callback.message.edit_text(
            f"🔗 Отправьте одну или несколько подарочных ссылок для <b>{html.escape(pet['name'])}</b>.\n\n"
            f"Можно вставить сразу списком (по одной ссылке на строку или в одном сообщении).\n"
            f"Текущее наличие: <b>{pet['stock']} шт.</b>",
            reply_markup=back_admin_kb("adm:add_links"),
        )
    await callback.answer()


@router.message(AdminStates.waiting_links)
async def msg_receive_links(message: Message, state: FSMContext, db: Database, config: Config) -> None:
    if not is_admin(message.from_user.id if message.from_user else None, config):
        return
    raw_text = message.text or ""
    urls = URL_RE.findall(raw_text)
    if not urls:
        await message.answer(
            "❌ Не найдено ни одной ссылки (должны начинаться с <code>https://</code>). Попробуйте снова или вернитесь в меню.",
            reply_markup=back_admin_kb(),
        )
        return

    data = await state.get_data()
    pet_id = int(data["pet_id"])
    pet = await db.get_pet(pet_id)
    if not pet:
        await state.clear()
        await message.answer("Зверёк не найден.", reply_markup=admin_main_kb())
        return

    added, skipped = await db.add_links(pet_id, urls)
    pet_updated = await db.get_pet(pet_id)
    await state.clear()

    await message.answer(
        f"✅ <b>Ссылки загружены для {html.escape(pet['name'])}!</b>\n\n"
        f"• Добавлено новых: <b>{added}</b>\n"
        f"• Пропущено дубликатов: <b>{skipped}</b>\n"
        f"• Теперь в наличии: <b>{pet_updated['stock'] if pet_updated else added} шт.</b>",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="➕ Загрузить ещё для этого зверька", callback_data=f"adm:addl:{pet_id}")],
                [InlineKeyboardButton(text="⬅️ В админ-меню", callback_data="adm:home")],
            ]
        ),
    )


# ---------- 2. Manage Links & Stock ----------


@router.callback_query(F.data == "adm:manage_links")
async def cb_manage_links_pick(callback: CallbackQuery, db: Database, config: Config) -> None:
    if not is_admin(callback.from_user.id if callback.from_user else None, config):
        await callback.answer("Нет доступа", show_alert=True)
        return
    pets = await db.get_pets_with_stock("all")
    pets_sorted = sorted(pets, key=lambda x: x["sort_order"])
    if callback.message:
        await callback.message.edit_text(
            "📦 <b>Управление ссылками и наличием</b>\n\nВыберите зверька:",
            reply_markup=pets_picker_kb(pets_sorted, "adm:mngl"),
        )
    await callback.answer()


@router.callback_query(F.data.startswith("adm:mngl:"))
async def cb_manage_pet_links(callback: CallbackQuery, db: Database, config: Config) -> None:
    if not is_admin(callback.from_user.id if callback.from_user else None, config):
        await callback.answer("Нет доступа", show_alert=True)
        return
    pet_id = int(callback.data.split(":")[2])  # type: ignore[union-attr]
    pet = await db.get_pet(pet_id)
    if not pet:
        await callback.answer("Зверёк не найден", show_alert=True)
        return

    links = await db.get_links_for_pet(pet_id)
    status_icons = {"available": "🟢", "reserved": "🟡", "invalid": "🔴"}

    lines = [
        f"📦 <b>{html.escape(pet['name'])}</b>",
        f"Доступно: <b>{pet['stock']}</b> | В брони: <b>{pet['reserved_count']}</b> | Невалидных: <b>{pet['invalid_count']}</b> | Продано: <b>{pet['sold_count']}</b>\n",
    ]
    rows: list[list[InlineKeyboardButton]] = []
    if not links:
        lines.append("<i>Активных ссылок пока нет.</i>")
    else:
        for lnk in links[:15]:
            icon = status_icons.get(lnk["status"], "⚪")
            short_url = lnk["url"].replace("https://", "")
            lines.append(f"{icon} <code>#{lnk['id']}</code> {html.escape(short_url)}")
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"🗑 Удалить #{lnk['id']} ({lnk['status']})",
                        callback_data=f"adm:dell:{lnk['id']}:{pet_id}",
                    )
                ]
            )
        if len(links) > 15:
            lines.append(f"\n<i>...и ещё {len(links) - 15} ссылок.</i>")

    rows.append([InlineKeyboardButton(text="➕ Добавить ссылки", callback_data=f"adm:addl:{pet_id}")])
    if int(pet["stock"]) > 0:
        rows.append([InlineKeyboardButton(text="🔍 Проверить 1-ю ссылку через Яндекс", callback_data=f"adm:testl:{pet_id}")])
    if int(pet["invalid_count"]) > 0:
        rows.append([InlineKeyboardButton(text="🧹 Очистить невалидные", callback_data=f"adm:clr_inv:{pet_id}")])
    rows.append([InlineKeyboardButton(text="⬅️ К списку зверьков", callback_data="adm:manage_links")])

    if callback.message:
        await callback.message.edit_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await callback.answer()


@router.callback_query(F.data.startswith("adm:dell:"))
async def cb_delete_link(callback: CallbackQuery, db: Database, config: Config) -> None:
    if not is_admin(callback.from_user.id if callback.from_user else None, config):
        await callback.answer("Нет доступа", show_alert=True)
        return
    parts = callback.data.split(":")  # type: ignore[union-attr]
    link_id = int(parts[2])
    pet_id = int(parts[3])
    await db.delete_link(link_id)
    await callback.answer("Ссылка удалена")
    # Перерисовываем карточку ссылок
    callback.data = f"adm:mngl:{pet_id}"  # type: ignore[misc]
    await cb_manage_pet_links(callback, db, config)


@router.callback_query(F.data.startswith("adm:clr_inv:"))
async def cb_clear_invalid(callback: CallbackQuery, db: Database, config: Config) -> None:
    if not is_admin(callback.from_user.id if callback.from_user else None, config):
        await callback.answer("Нет доступа", show_alert=True)
        return
    pet_id = int(callback.data.split(":")[2])  # type: ignore[union-attr]
    removed = await db.clear_invalid_links(pet_id)
    await callback.answer(f"Удалено невалидных ссылок: {removed}")
    callback.data = f"adm:mngl:{pet_id}"  # type: ignore[misc]
    await cb_manage_pet_links(callback, db, config)


@router.callback_query(F.data.startswith("adm:testl:"))
async def cb_test_first_link(callback: CallbackQuery, db: Database, config: Config) -> None:
    if not is_admin(callback.from_user.id if callback.from_user else None, config):
        await callback.answer("Нет доступа", show_alert=True)
        return
    pet_id = int(callback.data.split(":")[2])  # type: ignore[union-attr]
    pet = await db.get_pet(pet_id)
    links = await db.get_links_for_pet(pet_id, statuses=("available",))
    if not pet or not links:
        await callback.answer("Нет доступных ссылок", show_alert=True)
        return

    mode = (await db.get_setting("link_check_mode", "agent")).strip().lower()
    if mode not in {"agent", "direct"}:
        mode = "direct"

    cookie = (await db.get_setting("yandex_cookie", "")).strip() or config.yandex_cookie
    if not cookie and mode == "direct":
        await callback.answer("Сначала добавьте Yandex Cookie в Настройках!", show_alert=True)
        return

    await callback.answer("🔍 Проверяю...")
    res = await check_yandex_gift_link(
        url=links[0]["url"],
        pet_name=pet["name"],
        cookie_header=cookie,
        pet_slug=pet["slug"],
        mode=mode,
        db=db,
        wait_agent_sec=float(config.agent_wait_seconds),
    )
    if callback.message:
        await callback.message.answer(
            f"🔍 <b>Результат проверки ссылки #{links[0]['id']} ({html.escape(pet['name'])})</b>\n"
            f"Режим: <code>{'агент на ПК' if mode == 'agent' else 'сервер'}</code>\n"
            f"Статус: <code>{res.status.value}</code>\n"
            f"Маркет статус: <code>{res.invitee_status or '-'}</code> | petId: <code>{res.detected_pet_id or '-'}</code>\n"
            f"Детали: {html.escape(res.detail)}\n"
            f"URL: {html.escape(res.final_url or links[0]['url'])}"
        )


# ---------- 3. Edit Prices ----------


@router.callback_query(F.data == "adm:prices")
async def cb_prices_pick(callback: CallbackQuery, db: Database, config: Config) -> None:
    if not is_admin(callback.from_user.id if callback.from_user else None, config):
        await callback.answer("Нет доступа", show_alert=True)
        return
    pets = await db.get_pets_with_stock("all")
    pets_sorted = sorted(pets, key=lambda x: x["sort_order"])
    if callback.message:
        await callback.message.edit_text(
            f"💰 <b>Изменение цен</b>\n"
            f"<i>Максимальная цена ограничена лимитом банка: {config.max_transaction_amount} ₽.</i>\n\n"
            f"Выберите зверька:",
            reply_markup=pets_picker_kb(pets_sorted, "adm:price"),
        )
    await callback.answer()


@router.callback_query(F.data.startswith("adm:price:"))
async def cb_price_wait(callback: CallbackQuery, state: FSMContext, db: Database, config: Config) -> None:
    if not is_admin(callback.from_user.id if callback.from_user else None, config):
        await callback.answer("Нет доступа", show_alert=True)
        return
    pet_id = int(callback.data.split(":")[2])  # type: ignore[union-attr]
    pet = await db.get_pet(pet_id)
    if not pet:
        await callback.answer("Зверёк не найден", show_alert=True)
        return

    await state.set_state(AdminStates.waiting_price)
    await state.update_data(pet_id=pet_id)
    if callback.message:
        await callback.message.edit_text(
            f"💰 Введите новую цену в рублях для <b>{html.escape(pet['name'])}</b>\n"
            f"(текущая: <b>{pet['price']} ₽</b>, допустимо от 1 до {config.max_transaction_amount} ₽):",
            reply_markup=back_admin_kb("adm:prices"),
        )
    await callback.answer()


@router.message(AdminStates.waiting_price)
async def msg_receive_price(message: Message, state: FSMContext, db: Database, config: Config) -> None:
    if not is_admin(message.from_user.id if message.from_user else None, config):
        return
    raw = (message.text or "").strip().replace(" ", "")
    if not raw.isdigit():
        await message.answer("❌ Введите целое число (например: <code>350</code>).")
        return

    new_price = int(raw)
    if new_price < 1 or new_price > config.max_transaction_amount:
        await message.answer(
            f"❌ Цена должна быть от <b>1</b> до <b>{config.max_transaction_amount} ₽</b> (лимит одной транзакции Platega)."
        )
        return

    data = await state.get_data()
    pet_id = int(data["pet_id"])
    pet = await db.get_pet(pet_id)
    await db.update_pet_price(pet_id, new_price)
    await state.clear()

    await message.answer(
        f"✅ Новая цена для <b>{html.escape(pet['name'] if pet else str(pet_id))}</b>: <b>{new_price} ₽</b>",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="💰 Изменить другую цену", callback_data="adm:prices")],
                [InlineKeyboardButton(text="⬅️ В админ-меню", callback_data="adm:home")],
            ]
        ),
    )


# ---------- 4. Upload Photo / Animation ----------


@router.callback_query(F.data == "adm:media")
async def cb_media_pick(callback: CallbackQuery, db: Database, config: Config) -> None:
    if not is_admin(callback.from_user.id if callback.from_user else None, config):
        await callback.answer("Нет доступа", show_alert=True)
        return
    pets = await db.get_pets_with_stock("all")
    pets_sorted = sorted(pets, key=lambda x: x["sort_order"])
    if callback.message:
        await callback.message.edit_text(
            "🖼 <b>Фото и анимации зверьков</b>\n"
            "Значок 🖼 означает, что медиа уже загружено.\n\nВыберите зверька:",
            reply_markup=pets_picker_kb(pets_sorted, "adm:med"),
        )
    await callback.answer()


@router.callback_query(F.data.startswith("adm:med:"))
async def cb_media_wait(callback: CallbackQuery, state: FSMContext, db: Database, config: Config) -> None:
    if not is_admin(callback.from_user.id if callback.from_user else None, config):
        await callback.answer("Нет доступа", show_alert=True)
        return
    pet_id = int(callback.data.split(":")[2])  # type: ignore[union-attr]
    pet = await db.get_pet(pet_id)
    if not pet:
        await callback.answer("Зверёк не найден", show_alert=True)
        return

    await state.set_state(AdminStates.waiting_media)
    await state.update_data(pet_id=pet_id)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🗑 Удалить текущее медиа", callback_data=f"adm:med_del:{pet_id}")],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:media")],
        ]
    )
    if callback.message:
        await callback.message.edit_text(
            f"🖼 Отправьте <b>фото</b> или <b>GIF / MP4-анимацию</b> для <b>{html.escape(pet['name'])}</b>:",
            reply_markup=kb,
        )
    await callback.answer()


@router.callback_query(F.data.startswith("adm:med_del:"))
async def cb_media_delete(callback: CallbackQuery, state: FSMContext, db: Database, config: Config) -> None:
    if not is_admin(callback.from_user.id if callback.from_user else None, config):
        await callback.answer("Нет доступа", show_alert=True)
        return
    pet_id = int(callback.data.split(":")[2])  # type: ignore[union-attr]
    await db.update_pet_media(pet_id, None, None, None)
    await state.clear()
    await callback.answer("Медиа удалено")
    await cb_media_pick(callback, db, config)


@router.message(AdminStates.waiting_media)
async def msg_receive_media(message: Message, state: FSMContext, db: Database, config: Config) -> None:
    if not is_admin(message.from_user.id if message.from_user else None, config):
        return
    data = await state.get_data()
    pet_id = int(data["pet_id"])
    pet = await db.get_pet(pet_id)

    if message.animation:
        await db.update_pet_media(pet_id, "animation", message.animation.file_id, None)
        label = "анимация"
    elif message.video:
        await db.update_pet_media(pet_id, "animation", message.video.file_id, None)
        label = "видео-анимация"
    elif message.photo:
        await db.update_pet_media(pet_id, "photo", message.photo[-1].file_id, None)
        label = "фото"
    else:
        await message.answer("❌ Пришлите именно фото, GIF или короткое MP4-видео.")
        return

    await state.clear()
    await message.answer(
        f"✅ Сохранено ({label}) для <b>{html.escape(pet['name'] if pet else str(pet_id))}</b>!",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🖼 Загрузить для другого зверька", callback_data="adm:media")],
                [InlineKeyboardButton(text="⬅️ В админ-меню", callback_data="adm:home")],
            ]
        ),
    )


# ---------- 5. Stats & Orders ----------


@router.callback_query(F.data == "adm:stats")
async def cb_stats(callback: CallbackQuery, db: Database, config: Config) -> None:
    if not is_admin(callback.from_user.id if callback.from_user else None, config):
        await callback.answer("Нет доступа", show_alert=True)
        return
    stats = await db.get_stats()
    orders = await db.get_recent_orders(10)

    lines = [
        "📊 <b>Статистика магазина</b>\n",
        f"💰 Выручка: <b>{stats['total_revenue']:,} ₽</b>".replace(",", " "),
        f"✅ Оплаченных заказов: <b>{stats['paid_orders']}</b> (в ожидании: {stats['pending_orders']})",
        f"🔗 Ссылки — свободно: <b>{stats['available_links']}</b> | бронь: <b>{stats['reserved_links']}</b> | продано: <b>{stats['sold_links']}</b> | битых: <b>{stats['invalid_links']}</b>\n",
        "<b>Последние заказы:</b>",
    ]
    status_icons = {"confirmed": "✅", "pending": "⏳", "canceled": "❌", "expired": "⌛"}
    if not orders:
        lines.append("<i>Заказов пока нет.</i>")
    else:
        for o in orders:
            ic = status_icons.get(o["status"], "⚪")
            u = f"@{o['username']}" if o.get("username") else str(o["user_id"])
            lines.append(f"{ic} #{o['id']} — {html.escape(o['pet_name'])} ({o['amount']} ₽) — {html.escape(u)}")

    if callback.message:
        await callback.message.edit_text("\n".join(lines), reply_markup=back_admin_kb())
    await callback.answer()


# ---------- 6. Settings ----------


async def _render_settings(db: Database, config: Config) -> tuple[str, InlineKeyboardMarkup]:
    test_mode = await db.get_bool_setting("platega_test_mode", default=True)
    sub_check = await db.get_bool_setting("sub_check_enabled", default=True)
    link_check = await db.get_bool_setting("link_check_enabled", default=True)
    strict_check = await db.get_bool_setting("link_check_strict", default=False)
    mode = (await db.get_setting("link_check_mode", "agent")).strip().lower()
    if mode not in {"agent", "direct"}:
        mode = "direct"
    agent = await db.get_agent_status()
    cookie = (await db.get_setting("yandex_cookie", "")).strip() or config.yandex_cookie
    support = (await db.get_setting("support_contact", "")).strip() or config.support_contact
    webapp_url = (await db.get_setting("webapp_url", "")).strip() or config.webapp_url

    if agent.get("online"):
        sec_ago = int(agent.get("seconds_ago") or 0)
        agent_line = (
            f"🟢 онлайн ({sec_ago} с назад) | проверок: {agent.get('checks', 0)}, "
            f"капч: {agent.get('captcha', 0)}"
        )
    elif agent.get("agent_id"):
        sec_ago = int(agent.get("seconds_ago") or 0)
        if sec_ago >= 3600:
            human = f"{sec_ago // 3600} ч"
        elif sec_ago >= 60:
            human = f"{sec_ago // 60} мин"
        else:
            human = f"{sec_ago} с"
        agent_line = f"🔴 офлайн ({human} назад, {html.escape(str(agent.get('hostname') or agent.get('agent_id')))} )"
    else:
        agent_line = "⚪ ещё не подключался"

    text = (
        "⚙️ <b>Настройки бота</b>\n\n"
        f"• Кодовое слово «Platega test»: <b>{'ВКЛ ✅' if test_mode else 'ВЫКЛ'}</b>\n"
        f"• Проверка подписки на канал/чат: <b>{'ВКЛ ✅' if sub_check else 'ВЫКЛ'}</b>\n"
        f"• Пред-проверка ссылок Яндекса: <b>{'ВКЛ ✅' if link_check else 'ВЫКЛ'}</b>\n"
        f"• Способ проверки: <b>{'🛰 домашний агент (RU IP)' if mode == 'agent' else '🌐 прямо с сервера'}</b>\n"
        f"• Агент: <b>{agent_line}</b>\n"
        f"• Строгий режим проверки (блок при капче): <b>{'ВКЛ' if strict_check else 'ВЫКЛ (мягкий)'}</b>\n"
        f"• Yandex Cookie: <b>{'заданы ✅' if cookie else 'не заданы ❌'}</b>\n"
        f"• Mini App URL: <b>{html.escape(webapp_url) if webapp_url else 'не задан'}</b>\n"
        f"• Platega API: <b>{'подключена ✅' if config.platega_configured else 'ожидает ключи ⏳'}</b>\n"
        f"• Поддержка: <b>{html.escape(support)}</b>"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"🏷 Platega test: {'ВКЛ' if test_mode else 'ВЫКЛ'}",
                    callback_data="adm:tog:platega_test_mode",
                )
            ],
            [
                InlineKeyboardButton(
                    text=f"📢 Проверка подписки: {'ВКЛ' if sub_check else 'ВЫКЛ'}",
                    callback_data="adm:tog:sub_check_enabled",
                )
            ],
            [
                InlineKeyboardButton(
                    text=f"🔍 Проверка ссылок Яндекса: {'ВКЛ' if link_check else 'ВЫКЛ'}",
                    callback_data="adm:tog:link_check_enabled",
                )
            ],
            [
                InlineKeyboardButton(
                    text=f"🛰 Способ: {'агент' if mode == 'agent' else 'сервер'} (нажмите, чтобы сменить)",
                    callback_data="adm:checkmode",
                )
            ],
            [InlineKeyboardButton(text="🔑 Токен и настройка агента", callback_data="adm:agent_token")],
            [
                InlineKeyboardButton(
                    text=f"🛡 Строгий режим проверки: {'ВКЛ' if strict_check else 'ВЫКЛ'}",
                    callback_data="adm:tog:link_check_strict",
                )
            ],
            [InlineKeyboardButton(text="🌐 Задать URL Mini App (веб-версия)", callback_data="adm:set_webapp")],
            [InlineKeyboardButton(text="🍪 Задать Yandex Cookie", callback_data="adm:set_cookie")],
            [InlineKeyboardButton(text="💬 Изменить контакт поддержки", callback_data="adm:set_support")],
            [
                InlineKeyboardButton(text="🔒 URL Политики", callback_data="adm:set_privacy"),
                InlineKeyboardButton(text="📄 URL Соглашения", callback_data="adm:set_terms"),
            ],
            [InlineKeyboardButton(text="⬅️ В админ-меню", callback_data="adm:home")],
        ]
    )
    return text, kb


@router.callback_query(F.data == "adm:settings")
async def cb_settings(callback: CallbackQuery, db: Database, config: Config) -> None:
    if not is_admin(callback.from_user.id if callback.from_user else None, config):
        await callback.answer("Нет доступа", show_alert=True)
        return
    text, kb = await _render_settings(db, config)
    if callback.message:
        await callback.message.edit_text(text, reply_markup=kb)
    await callback.answer()


@router.callback_query(F.data.startswith("adm:tog:"))
async def cb_toggle_setting(callback: CallbackQuery, db: Database, config: Config) -> None:
    if not is_admin(callback.from_user.id if callback.from_user else None, config):
        await callback.answer("Нет доступа", show_alert=True)
        return
    key = callback.data.split(":")[2]  # type: ignore[union-attr]
    if key not in {"platega_test_mode", "sub_check_enabled", "link_check_enabled", "link_check_strict"}:
        await callback.answer("Неизвестная настройка", show_alert=True)
        return
    cur = await db.get_bool_setting(key, default=False)
    await db.set_setting(key, "0" if cur else "1")
    text, kb = await _render_settings(db, config)
    if callback.message:
        await callback.message.edit_text(text, reply_markup=kb)
    await callback.answer("Обновлено!")


@router.callback_query(F.data == "adm:checkmode")
async def cb_check_mode(callback: CallbackQuery, db: Database, config: Config) -> None:
    if not is_admin(callback.from_user.id if callback.from_user else None, config):
        await callback.answer("Нет доступа", show_alert=True)
        return
    cur = (await db.get_setting("link_check_mode", "agent")).strip().lower()
    new_mode = "direct" if cur == "agent" else "agent"
    await db.set_setting("link_check_mode", new_mode)
    text, kb = await _render_settings(db, config)
    if callback.message:
        await callback.message.edit_text(text, reply_markup=kb)
    await callback.answer(
        "Теперь проверка идёт через домашний агент" if new_mode == "agent" else "Проверка снова на сервере"
    )


@router.callback_query(F.data == "adm:agent_token")
async def cb_agent_token(callback: CallbackQuery, db: Database, config: Config) -> None:
    if not is_admin(callback.from_user.id if callback.from_user else None, config):
        await callback.answer("Нет доступа", show_alert=True)
        return
    token = config.agent_token or (await db.get_setting("agent_token", "")).strip()
    if not token:
        await callback.answer("Токен не задан — перезапустите бота", show_alert=True)
        return
    webapp_url = (await db.get_setting("webapp_url", "")).strip() or config.webapp_url
    server_url = webapp_url.rstrip("/") or "https://zverinymarket.bothost.tech"
    if callback.message:
        await callback.message.answer(
            "🔑 <b>Подключение домашнего агента</b>\n\n"
            "Агент запускается на вашем ПК (российский IP + куки Яндекса) и сам забирает задания с сервера. "
            "Проброс портов не нужен.\n\n"
            f"<b>URL сервера:</b> <code>{html.escape(server_url)}</code>\n"
            f"<b>Токен:</b> <code>{html.escape(token)}</code>\n\n"
            "1. На ПК откройте папку <code>C:\\Users\\assix\\Desktop\\ЯМ\\agent</code>\n"
            "2. Скопируйте <code>config.example.json</code> в <code>config.json</code> и вставьте URL и токен.\n"
            "3. Дважды щёлкните <code>start-agent.cmd</code> — откроется окно с логами.\n"
            "4. Вернитесь в «⚙️ Настройки» — статус агента станет 🟢 онлайн.\n\n"
            "<i>Куки по-прежнему задаются кнопкой «🍪 Задать Yandex Cookie» и передаются агенту автоматически.</i>"
        )
    await callback.answer()


@router.callback_query(F.data == "adm:set_webapp")
async def cb_set_webapp(callback: CallbackQuery, state: FSMContext, config: Config) -> None:
    if not is_admin(callback.from_user.id if callback.from_user else None, config):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.set_state(AdminStates.waiting_webapp_url)
    if callback.message:
        await callback.message.edit_text(
            "🌐 Отправьте HTTPS-ссылку на вашу веб-версию (Mini App) с Bothost, например:\n"
            "<code>https://your-bot.bothost.ru</code>\n\n"
            "Или отправьте <code>-</code>, чтобы отключить кнопку веб-версии:",
            reply_markup=back_admin_kb("adm:settings"),
        )
    await callback.answer()


@router.message(AdminStates.waiting_webapp_url)
async def msg_set_webapp(message: Message, state: FSMContext, db: Database, config: Config) -> None:
    if not is_admin(message.from_user.id if message.from_user else None, config):
        return
    val = (message.text or "").strip().rstrip("/")
    if val == "-":
        val = ""
    elif not val.startswith("https://"):
        await message.answer("❌ Ссылка для Telegram Mini App обязательно должна начинаться с <code>https://</code>!")
        return
    await db.set_setting("webapp_url", val)
    await state.clear()
    text, kb = await _render_settings(db, config)
    await message.answer("✅ URL Mini App обновлён!\n\n" + text, reply_markup=kb)


@router.callback_query(F.data == "adm:set_cookie")
async def cb_set_cookie(callback: CallbackQuery, state: FSMContext, config: Config) -> None:
    if not is_admin(callback.from_user.id if callback.from_user else None, config):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.set_state(AdminStates.waiting_cookie)
    if callback.message:
        await callback.message.edit_text(
            "🍪 Отправьте строку заголовка <code>Cookie</code> из браузера с авторизованным аккаунтом Яндекс Маркета "
            "(или отправьте <code>-</code>, чтобы очистить):",
            reply_markup=back_admin_kb("adm:settings"),
        )
    await callback.answer()


@router.message(AdminStates.waiting_cookie)
async def msg_set_cookie(message: Message, state: FSMContext, db: Database, config: Config) -> None:
    if not is_admin(message.from_user.id if message.from_user else None, config):
        return
    val = (message.text or "").strip()
    if val == "-":
        val = ""
    await db.set_setting("yandex_cookie", val)
    await state.clear()
    try:
        await message.delete()  # удаляем сообщение с куками из истории чата ради безопасности
    except TelegramBadRequest:
        pass
    text, kb = await _render_settings(db, config)
    await message.answer(f"✅ Cookie {'сохранены (сообщение удалено из чата)' if val else 'очищены'}.\n\n" + text, reply_markup=kb)


@router.callback_query(F.data == "adm:set_support")
async def cb_set_support(callback: CallbackQuery, state: FSMContext, config: Config) -> None:
    if not is_admin(callback.from_user.id if callback.from_user else None, config):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.set_state(AdminStates.waiting_support)
    if callback.message:
        await callback.message.edit_text(
            "💬 Отправьте контакт поддержки (личный <code>@username</code> или email — группу Platega не принимает):",
            reply_markup=back_admin_kb("adm:settings"),
        )
    await callback.answer()


@router.message(AdminStates.waiting_support)
async def msg_set_support(message: Message, state: FSMContext, db: Database, config: Config) -> None:
    if not is_admin(message.from_user.id if message.from_user else None, config):
        return
    val = (message.text or "").strip()
    await db.set_setting("support_contact", val)
    await state.clear()
    text, kb = await _render_settings(db, config)
    await message.answer("✅ Контакт поддержки обновлён!\n\n" + text, reply_markup=kb)


@router.callback_query(F.data.in_({"adm:set_privacy", "adm:set_terms"}))
async def cb_set_doc_url(callback: CallbackQuery, state: FSMContext, config: Config) -> None:
    if not is_admin(callback.from_user.id if callback.from_user else None, config):
        await callback.answer("Нет доступа", show_alert=True)
        return
    is_privacy = callback.data == "adm:set_privacy"
    await state.set_state(AdminStates.waiting_privacy_url if is_privacy else AdminStates.waiting_terms_url)
    title = "Политики конфиденциальности" if is_privacy else "Пользовательского соглашения"
    if callback.message:
        await callback.message.edit_text(
            f"🌐 Отправьте ссылку (например на telegra.ph) для <b>{title}</b>, или отправьте <code>-</code> чтобы убрать ссылку "
            "(полный текст документа уже встроен в бота):",
            reply_markup=back_admin_kb("adm:settings"),
        )
    await callback.answer()


@router.message(AdminStates.waiting_privacy_url)
async def msg_set_privacy_url(message: Message, state: FSMContext, db: Database, config: Config) -> None:
    if not is_admin(message.from_user.id if message.from_user else None, config):
        return
    val = (message.text or "").strip()
    await db.set_setting("privacy_url", "" if val == "-" else val)
    await state.clear()
    text, kb = await _render_settings(db, config)
    await message.answer("✅ Ссылка обновлена!\n\n" + text, reply_markup=kb)


@router.message(AdminStates.waiting_terms_url)
async def msg_set_terms_url(message: Message, state: FSMContext, db: Database, config: Config) -> None:
    if not is_admin(message.from_user.id if message.from_user else None, config):
        return
    val = (message.text or "").strip()
    await db.set_setting("terms_url", "" if val == "-" else val)
    await state.clear()
    text, kb = await _render_settings(db, config)
    await message.answer("✅ Ссылка обновлена!\n\n" + text, reply_markup=kb)
