from __future__ import annotations

import html
import logging
from pathlib import Path
from typing import Any

from aiogram import Bot, F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    WebAppInfo,
)

from config import RARITY_FOLDERS, RARITY_META, Config
from db import Database
from legal import get_privacy_policy_text, get_terms_of_service_parts
from order_service import deliver_confirmed_order, start_checkout
from platega import PlategaClient, PlategaError, generate_qr_png

logger = logging.getLogger(__name__)
router = Router(name="user")
# Бот отвечает ТОЛЬКО в личных сообщениях — никогда не спамит и не вешает кнопки в групповых чатах!
router.message.filter(F.chat.type == ChatType.PRIVATE)
router.callback_query.filter(F.message.chat.type == ChatType.PRIVATE)

BTN_BUY = "🐾 Купить зверушку"
BTN_PRICE = "📋 Прайс-лист"
BTN_TERMS = "📄 Пользовательское соглашение"
BTN_PRIVACY = "🔒 Политика конфиденциальности"
BTN_SUPPORT = "💬 Поддержка"


def main_reply_keyboard() -> ReplyKeyboardMarkup:
    """Постоянная клавиатура: каталог + обязательные документы и поддержка (требование Platega)."""
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_BUY), KeyboardButton(text=BTN_PRICE)],
            [KeyboardButton(text=BTN_TERMS), KeyboardButton(text=BTN_PRIVACY)],
            [KeyboardButton(text=BTN_SUPPORT)],
        ],
        resize_keyboard=True,
    )


def _chat_url(username_or_id: str) -> str:
    clean = username_or_id.strip().lstrip("@")
    if clean.startswith("http://") or clean.startswith("https://"):
        return clean
    return f"https://t.me/{clean}"


async def get_webapp_url(db: Database, config: Config) -> str:
    val = (await db.get_setting("webapp_url", "")).strip()
    return (val or config.webapp_url).rstrip("/")


async def build_buy_entry_keyboard(db: Database, config: Config) -> InlineKeyboardMarkup:
    webapp_url = await get_webapp_url(db, config)
    rows: list[list[InlineKeyboardButton]] = []
    if webapp_url.startswith("https://"):
        rows.append(
            [InlineKeyboardButton(text="✨ Купить зверушку (Открыть магазин)", web_app=WebAppInfo(url=webapp_url))]
        )
        rows.append([InlineKeyboardButton(text="🐾 Открыть каталог в чате", callback_data="cat:all")])
    else:
        rows.append([InlineKeyboardButton(text=BTN_BUY, callback_data="cat:all")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def check_subscriptions(
    bot: Bot, user_id: int, config: Config, db: Database
) -> tuple[bool, list[tuple[str, str]]]:
    """Проверяет подписку на канал и чат. Возвращает (подписан_везде, список_неподписанных[(label, url)])."""
    if not await db.get_bool_setting("sub_check_enabled", default=True):
        return True, []

    targets = [
        ("Канал", config.channel_username),
        ("Чат", config.chat_username),
    ]
    missing: list[tuple[str, str]] = []

    for label, target in targets:
        if not target:
            continue
        try:
            member = await bot.get_chat_member(chat_id=target, user_id=user_id)
            status = getattr(member, "status", "")
            is_member = getattr(member, "is_member", False)
            if status in ("member", "administrator", "creator") or (status == "restricted" and is_member):
                continue
            missing.append((f"{label} ({target})", _chat_url(target)))
        except (TelegramBadRequest, TelegramForbiddenError) as exc:
            logger.warning("Cannot check subscription for %s: %s", target, exc)
            continue
        except Exception as exc:
            logger.exception("Unexpected error checking subscription for %s: %s", target, exc)
            continue

    return len(missing) == 0, missing


def build_subscription_keyboard(missing: list[tuple[str, str]]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for label, url in missing:
        rows.append([InlineKeyboardButton(text=f"📢 Подписаться: {label}", url=url)])
    rows.append([InlineKeyboardButton(text="✅ Проверить подписку", callback_data="check_sub")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def get_support_contact(db: Database, config: Config) -> str:
    val = await db.get_setting("support_contact", "")
    return val.strip() or config.support_contact


async def build_welcome_text(db: Database, config: Config, subscribed: bool) -> str:
    test_mode = await db.get_bool_setting("platega_test_mode", default=True)
    support = await get_support_contact(db, config)
    privacy_url = (await db.get_setting("privacy_url", "")).strip()
    terms_url = (await db.get_setting("terms_url", "")).strip()

    test_line = "\n\n🏷 <code>Platega test</code>" if test_mode else ""

    docs_lines = []
    if terms_url:
        docs_lines.append(f'📄 <a href="{html.escape(terms_url)}">Пользовательское соглашение</a>')
    else:
        docs_lines.append("📄 Пользовательское соглашение — кнопка в меню ниже")
    if privacy_url:
        docs_lines.append(f'🔒 <a href="{html.escape(privacy_url)}">Политика конфиденциальности</a>')
    else:
        docs_lines.append("🔒 Политика конфиденциальности — кнопка в меню ниже")
    docs_lines.append(f"💬 Поддержка: <b>{html.escape(support)}</b>")
    docs_block = "\n".join(docs_lines)

    header = (
        f"🐾 <b>Добро пожаловать в {html.escape(config.bot_display_name)}!</b>\n\n"
        f"Устал крутить колесо впустую и ловить десятую Зефирку подряд? "
        f"Мы собрали редкую коллекцию зверьков в одном месте — "
        f"от базовых до легендарного Аристарха и роскошного Нудлса! 👑\n\n"
        f"⚡ <b>Как всё работает:</b>\n"
        f"• Выбираешь нужного зверька в каталоге\n"
        f"• Перед оплатой система проверяет наличие и актуальность ссылки\n"
        f"• Оплачиваешь за 5 секунд по СБП / QR-коду\n"
        f"• Моментально получаешь подарочную ссылку прямо сюда!\n\n"
        f"{docs_block}"
    )

    if not subscribed:
        return (
            f"{header}\n\n"
            f"👇 Чтобы открыть витрину с наличием и купить зверушку, подпишись на наш канал и чат сообщества, "
            f"а затем нажми <b>«✅ Проверить подписку»</b>."
            f"{test_line}"
        )

    return (
        f"{header}\n\n"
        f"✅ <b>Подписка подтверждена!</b> Открывай магазин кнопкой ниже и забирай нужного зверька 👇"
        f"{test_line}"
    )


def build_catalog_keyboard(pets: list[dict[str, Any]], active_rarity: str, webapp_url: str = "") -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []

    if webapp_url.startswith("https://"):
        rows.append(
            [InlineKeyboardButton(text="✨ Открыть веб-каталог с корзиной", web_app=WebAppInfo(url=webapp_url))]
        )

    short_names = {
        "all": "Все",
        "basic": "Базовый",
        "rare": "Редкие",
        "unique": "Уникальные",
        "legendary": "Легендарные",
        "luxury": "Роскошный",
    }
    folder_buttons: list[InlineKeyboardButton] = []
    for slug, _full_name, emoji in RARITY_FOLDERS:
        label = short_names.get(slug, _full_name)
        text = f"• {emoji} {label} •" if slug == active_rarity else f"{emoji} {label}"
        folder_buttons.append(InlineKeyboardButton(text=text, callback_data=f"cat:{slug}"))

    rows.append(folder_buttons[:3])
    rows.append(folder_buttons[3:])

    for pet in pets:
        stock = int(pet["stock"])
        price = int(pet["price"])
        if stock > 0:
            btn_text = f"🟢 {pet['name']} — {price} ₽ (в наличии)"
        else:
            btn_text = f"⚪ {pet['name']} — {price} ₽ (нет в наличии)"
        rows.append([InlineKeyboardButton(text=btn_text, callback_data=f"pet:{pet['id']}:{active_rarity}")])

    rows.append([InlineKeyboardButton(text="🔄 Обновить наличие", callback_data=f"cat:{active_rarity}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_catalog_text(pets: list[dict[str, Any]], active_rarity: str) -> str:
    folder_name = "Все зверьки"
    folder_emoji = "🐾"
    for slug, title, emoji in RARITY_FOLDERS:
        if slug == active_rarity:
            folder_name = title
            folder_emoji = emoji
            break

    return (
        f"{folder_emoji} <b>Каталог: {folder_name}</b>\n\n"
        f"Зверьки автоматически отсортированы по наличию — доступные показаны сверху.\n\n"
        f"Выберите папку редкости сверху или нажмите на нужного зверька:"
    )


# ---------- /start & /myid ----------


@router.message(Command("myid"))
async def cmd_myid(message: Message) -> None:
    if not message.from_user:
        return
    await message.answer(f"Ваш Telegram ID: <code>{message.from_user.id}</code>")


@router.message(CommandStart())
async def cmd_start(message: Message, bot: Bot, db: Database, config: Config) -> None:
    if not message.from_user:
        return

    subscribed, missing = await check_subscriptions(bot, message.from_user.id, config, db)
    text = await build_welcome_text(db, config, subscribed)

    if not subscribed:
        await message.answer(text, reply_markup=main_reply_keyboard(), disable_web_page_preview=True)
        await message.answer(
            "👇 Подпишитесь на оба ресурса и нажмите кнопку проверки:",
            reply_markup=build_subscription_keyboard(missing),
        )
        return

    kb = await build_buy_entry_keyboard(db, config)
    await message.answer(text, reply_markup=main_reply_keyboard(), disable_web_page_preview=True)
    await message.answer("👇 Нажмите кнопку, чтобы открыть витрину зверьков:", reply_markup=kb)


@router.callback_query(F.data == "check_sub")
async def cb_check_sub(callback: CallbackQuery, bot: Bot, db: Database, config: Config) -> None:
    if not callback.from_user:
        return

    subscribed, missing = await check_subscriptions(bot, callback.from_user.id, config, db)
    if not subscribed:
        await callback.answer("❌ Вы ещё не подписались на канал и чат!", show_alert=True)
        if callback.message:
            try:
                await callback.message.edit_reply_markup(reply_markup=build_subscription_keyboard(missing))
            except TelegramBadRequest:
                pass
        return

    await callback.answer("✅ Подписка подтверждена!")
    kb = await build_buy_entry_keyboard(db, config)
    if callback.message:
        try:
            await callback.message.edit_text(
                "✅ <b>Подписка на канал и чат подтверждена!</b>\n\n"
                "Нажмите кнопку ниже, чтобы выбрать и купить зверушку:",
                reply_markup=kb,
            )
        except TelegramBadRequest:
            await callback.message.answer("✅ <b>Подписка подтверждена!</b>", reply_markup=kb)


# ---------- Permanent Compliance Buttons ----------


@router.message(F.text == BTN_PRIVACY)
async def msg_privacy(message: Message, db: Database, config: Config) -> None:
    custom_url = (await db.get_setting("privacy_url", "")).strip()
    support = await get_support_contact(db, config)
    text = get_privacy_policy_text(config.bot_display_name, support)
    kb = (
        InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="🌐 Открыть полную версию", url=custom_url)]]
        )
        if custom_url
        else None
    )
    await message.answer(text, reply_markup=kb)


@router.message(F.text == BTN_TERMS)
async def msg_terms(message: Message, db: Database, config: Config) -> None:
    custom_url = (await db.get_setting("terms_url", "")).strip()
    support = await get_support_contact(db, config)
    parts = get_terms_of_service_parts(config.bot_display_name, support)
    kb = (
        InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="🌐 Открыть полную версию", url=custom_url)]]
        )
        if custom_url
        else None
    )
    for idx, part in enumerate(parts):
        await message.answer(part, reply_markup=kb if idx == len(parts) - 1 else None)


@router.message(F.text == BTN_SUPPORT)
async def msg_support(message: Message, db: Database, config: Config) -> None:
    support = await get_support_contact(db, config)
    test_mode = await db.get_bool_setting("platega_test_mode", default=True)
    test_line = "\n\n<code>Platega test</code>" if test_mode else ""
    await message.answer(
        f"💬 <b>Служба поддержки</b>\n\n"
        f"Если возникли вопросы по оплате, выдаче зверька или замене ссылки — напишите нам напрямую:\n"
        f"👉 <b>{html.escape(support)}</b>\n\n"
        f"⏱ Обычно отвечаем в течение 15–60 минут.\n"
        f"Пожалуйста, при обращении укажите номер вашего заказа."
        f"{test_line}"
    )


@router.message(F.text == BTN_PRICE)
async def msg_price_list(message: Message, db: Database, config: Config) -> None:
    pets = await db.get_pets_with_stock("all")
    grouped: dict[str, list[dict[str, Any]]] = {}
    for pet in pets:
        grouped.setdefault(pet["rarity"], []).append(pet)

    lines = [
        f"📋 <b>Актуальные цены и тарифы — {html.escape(config.bot_display_name)}</b>\n",
        "Цифровые игровые персонажи (подарочные ссылки Яндекс Маркета), автоматическая выдача после оплаты:\n",
    ]
    for slug, title, emoji in RARITY_FOLDERS:
        if slug == "all":
            continue
        items = grouped.get(slug, [])
        if not items:
            continue
        lines.append(f"\n{emoji} <b>{title}:</b>")
        for p in sorted(items, key=lambda x: x["sort_order"]):
            stock = int(p["stock"])
            status_str = "в наличии" if stock > 0 else "нет в наличии"
            lines.append(f"• {html.escape(p['name'])} — <b>{p['price']} ₽</b> ({status_str})")

    lines.append(
        f"\n💳 Максимальная сумма одной транзакции: <b>{config.max_transaction_amount:,} ₽</b>.".replace(",", " ")
    )
    kb = await build_buy_entry_keyboard(db, config)
    await message.answer("\n".join(lines), reply_markup=kb)


# ---------- Catalog & Pet Card ----------


@router.message(F.text == BTN_BUY)
async def msg_buy(message: Message, bot: Bot, db: Database, config: Config) -> None:
    if not message.from_user:
        return
    subscribed, missing = await check_subscriptions(bot, message.from_user.id, config, db)
    if not subscribed:
        await message.answer(
            "❗ Для доступа к покупке подпишитесь на наш канал и чат:",
            reply_markup=build_subscription_keyboard(missing),
        )
        return

    webapp_url = await get_webapp_url(db, config)
    pets = await db.get_pets_with_stock("all")
    await message.answer(
        build_catalog_text(pets, "all"),
        reply_markup=build_catalog_keyboard(pets, "all", webapp_url),
    )


@router.callback_query(F.data.startswith("cat:"))
async def cb_catalog(callback: CallbackQuery, bot: Bot, db: Database, config: Config) -> None:
    if not callback.from_user or not callback.message:
        return

    subscribed, missing = await check_subscriptions(bot, callback.from_user.id, config, db)
    if not subscribed:
        await callback.answer("Сначала подпишитесь на канал и чат!", show_alert=True)
        await callback.message.answer(
            "❗ Подпишитесь на наш канал и чат:",
            reply_markup=build_subscription_keyboard(missing),
        )
        return

    rarity = callback.data.split(":", 1)[1] if callback.data else "all"
    webapp_url = await get_webapp_url(db, config)
    pets = await db.get_pets_with_stock(rarity)
    text = build_catalog_text(pets, rarity)
    kb = build_catalog_keyboard(pets, rarity, webapp_url)

    if callback.message.photo or callback.message.animation or callback.message.video:
        try:
            await callback.message.delete()
        except TelegramBadRequest:
            pass
        await callback.message.answer(text, reply_markup=kb)
    else:
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass
    await callback.answer()


def _resolve_pet_media(pet: dict[str, Any], config: Config) -> tuple[str | None, Any]:
    media_type = pet.get("media_type")
    file_id = pet.get("media_file_id")
    if media_type and file_id:
        return media_type, file_id

    local_path = pet.get("local_media_path")
    if local_path:
        p = Path(local_path)
        if not p.is_absolute():
            p = config.media_dir / local_path
        if p.exists():
            return media_type or ("animation" if p.suffix.lower() in {".mp4", ".gif", ".webm"} else "photo"), FSInputFile(p)

    slug = pet["slug"]
    for sub, ext, mtype in (
        ("", ".mp4", "animation"),
        ("", ".gif", "animation"),
        ("cards", ".png", "photo"),
        ("", ".png", "photo"),
        ("", ".webp", "photo"),
        ("", ".jpg", "photo"),
    ):
        candidate = (config.media_dir / sub / f"{slug}{ext}") if sub else (config.media_dir / f"{slug}{ext}")
        if candidate.exists():
            return mtype, FSInputFile(candidate)

    return None, None


@router.callback_query(F.data.startswith("pet:"))
async def cb_pet_card(callback: CallbackQuery, bot: Bot, db: Database, config: Config) -> None:
    if not callback.from_user or not callback.message or not callback.data:
        return

    parts = callback.data.split(":")
    pet_id = int(parts[1])
    back_rarity = parts[2] if len(parts) > 2 else "all"

    pet = await db.get_pet(pet_id)
    if not pet:
        await callback.answer("Зверёк не найден", show_alert=True)
        return

    rarity_title, rarity_emoji, _ = RARITY_META.get(pet["rarity"], (pet["rarity"], "🐾", 0))
    stock = int(pet["stock"])
    price = int(pet["price"])

    stock_line = "🟢 <b>В наличии</b>" if stock > 0 else "🔴 <b>Сейчас нет в наличии</b>"
    caption = (
        f"{rarity_emoji} <b>{html.escape(pet['name'])}</b>\n"
        f"Категория: <i>{rarity_title}</i>\n"
        f"Цена: <b>{price} ₽</b>\n"
        f"{stock_line}\n\n"
        f"⚡ Моментальная автоматическая выдача подарочной ссылки сразу после оплаты по СБП / QR."
    )

    buttons: list[list[InlineKeyboardButton]] = []
    if stock > 0:
        buttons.append([InlineKeyboardButton(text=f"💳 Купить за {price} ₽", callback_data=f"buy:{pet_id}:{back_rarity}")])
    else:
        buttons.append([InlineKeyboardButton(text="❌ Нет в наличии", callback_data="noop_out_of_stock")])
    buttons.append([InlineKeyboardButton(text="⬅️ Назад к каталогу", callback_data=f"cat:{back_rarity}")])
    kb = InlineKeyboardMarkup(inline_keyboard=buttons)

    try:
        await callback.message.edit_text(caption, reply_markup=kb)
    except TelegramBadRequest:
        await callback.message.answer(caption, reply_markup=kb)

    await callback.answer()


@router.callback_query(F.data == "noop_out_of_stock")
async def cb_out_of_stock(callback: CallbackQuery) -> None:
    await callback.answer("Этот зверёк сейчас закончился — загляните чуть позже!", show_alert=True)


# ---------- Checkout ----------


@router.callback_query(F.data.startswith("buy:"))
async def cb_buy_pet(
    callback: CallbackQuery,
    bot: Bot,
    db: Database,
    config: Config,
    platega: PlategaClient,
) -> None:
    if not callback.from_user or not callback.message or not callback.data:
        return

    subscribed, missing = await check_subscriptions(bot, callback.from_user.id, config, db)
    if not subscribed:
        await callback.answer("Сначала подпишитесь на канал и чат!", show_alert=True)
        await callback.message.answer(
            "❗ Подпишитесь на наш канал и чат:",
            reply_markup=build_subscription_keyboard(missing),
        )
        return

    parts = callback.data.split(":")
    pet_id = int(parts[1])
    back_rarity = parts[2] if len(parts) > 2 else "all"

    pet = await db.get_pet(pet_id)
    if not pet:
        await callback.answer("Зверёк не найден", show_alert=True)
        return

    await callback.answer("🔍 Проверяем наличие...")
    status_msg = await callback.message.answer(
        f"⏳ Проверяем актуальность ссылки для <b>{html.escape(pet['name'])}</b> и формируем QR-код..."
    )

    res = await start_checkout(
        bot=bot,
        db=db,
        config=config,
        platega=platega,
        user_id=callback.from_user.id,
        username=callback.from_user.username,
        pet_id=pet_id,
    )

    if not res.ok:
        await status_msg.edit_text(
            f"😔 {html.escape(res.error)}",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="⬅️ Вернуться в каталог", callback_data=f"cat:{back_rarity}")]]
            ),
        )
        return

    if res.mode == "demo":
        support = await get_support_contact(db, config)
        await status_msg.edit_text(
            f"🧾 <b>Оформление заказа</b>\n\n"
            f"🐾 Товар: <b>{html.escape(pet['name'])}</b>\n"
            f"💰 К оплате: <b>{pet['price']} ₽</b>\n"
            f"💳 Способ оплаты: <b>СБП / QR-код (Platega)</b>\n\n"
            f"⏳ Автоматическая оплата через Platega находится на этапе подключения.\n"
            f"Для покупки прямо сейчас напишите в поддержку: <b>{html.escape(support)}</b>",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад к каталогу", callback_data=f"cat:{back_rarity}")]]
            ),
        )
        return

    order = res.order
    qr_bytes = generate_qr_png(res.payment_url)
    pay_kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔗 Оплатить по СБП / QR", url=res.payment_url)],
            [InlineKeyboardButton(text="🔄 Я оплатил — проверить", callback_data=f"paycheck:{order['id']}")],
            [InlineKeyboardButton(text="❌ Отменить заказ", callback_data=f"paycancel:{order['id']}")],
        ]
    )

    verified_line = "✅ Ссылка проверена на Яндекс Маркете\n" if res.verified_live else ""
    caption = (
        f"💳 <b>Заказ #{order['id']} готов к оплате!</b>\n\n"
        f"🐾 Зверёк: <b>{html.escape(pet['name'])}</b>\n"
        f"💰 Сумма: <b>{order['amount']} ₽</b>\n"
        f"⏳ Бронь ссылки: <b>{config.reservation_minutes} мин.</b>\n"
        f"{verified_line}\n"
        f"Отсканируйте QR-код камерой телефона / приложением банка "
        f"или нажмите кнопку <b>«🔗 Оплатить по СБП / QR»</b>.\n\n"
        f"Сразу после подтверждения оплаты бот автоматически пришлёт вашу ссылку!"
    )

    try:
        await status_msg.delete()
    except TelegramBadRequest:
        pass

    await callback.message.answer_photo(
        BufferedInputFile(qr_bytes, filename=f"qr_order_{order['id']}.png"),
        caption=caption,
        reply_markup=pay_kb,
    )


@router.callback_query(F.data.startswith("paycheck:"))
async def cb_check_payment(
    callback: CallbackQuery,
    bot: Bot,
    db: Database,
    config: Config,
    platega: PlategaClient,
) -> None:
    if not callback.from_user or not callback.data:
        return
    order_id = int(callback.data.split(":", 1)[1])
    order = await db.get_order(order_id)
    if not order or order["user_id"] != callback.from_user.id:
        await callback.answer("Заказ не найден", show_alert=True)
        return

    if order["status"] == "confirmed":
        await callback.answer("✅ Этот заказ уже оплачен и выдан!", show_alert=True)
        return
    if order["status"] != "pending":
        await callback.answer(f"Заказ закрыт (статус: {order['status']}).", show_alert=True)
        return

    if not order.get("platega_tx_id"):
        await callback.answer("Ожидаем подтверждение оплаты...", show_alert=True)
        return

    try:
        status, _data = await platega.get_transaction_status(order["platega_tx_id"])
    except PlategaError as exc:
        logger.warning("Manual payment check error for order #%s: %s", order_id, exc)
        await callback.answer("Не удалось проверить статус прямо сейчас, попробуйте через 5 секунд.", show_alert=True)
        return

    if status == "CONFIRMED":
        confirmed = await db.confirm_order(order_id)
        if confirmed:
            await callback.answer("✅ Оплата получена! Отправляю ссылку...")
            await deliver_confirmed_order(bot, db, config, confirmed)
        else:
            await callback.answer("✅ Оплата уже подтверждена!")
    elif status in ("CANCELED", "CANCELLED", "EXPIRED", "FAILED"):
        await db.cancel_order(order_id, "canceled")
        await callback.answer("❌ Платёж был отменён или истёк.", show_alert=True)
    else:
        await callback.answer("⏳ Оплата ещё не поступила. Подождите 5–10 секунд.", show_alert=True)


@router.callback_query(F.data.startswith("paycancel:"))
async def cb_cancel_payment(callback: CallbackQuery, db: Database) -> None:
    if not callback.from_user or not callback.data:
        return
    order_id = int(callback.data.split(":", 1)[1])
    order = await db.get_order(order_id)
    if not order or order["user_id"] != callback.from_user.id:
        await callback.answer("Заказ не найден", show_alert=True)
        return

    cancelled = await db.cancel_order(order_id, "canceled")
    if cancelled:
        await callback.answer("Заказ отменён, бронь снята.")
        if callback.message:
            try:
                await callback.message.edit_caption(
                    caption=f"❌ Заказ #{order_id} отменён пользователем.",
                    reply_markup=InlineKeyboardMarkup(
                        inline_keyboard=[[InlineKeyboardButton(text="🐾 Вернуться в каталог", callback_data="cat:all")]]
                    ),
                )
            except TelegramBadRequest:
                pass
    else:
        await callback.answer("Заказ уже завершён или отменён.", show_alert=True)
