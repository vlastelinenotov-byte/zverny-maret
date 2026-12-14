from __future__ import annotations

import asyncio
import logging
import sys

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BotCommand,
    BotCommandScopeAllChatAdministrators,
    BotCommandScopeAllGroupChats,
    BotCommandScopeAllPrivateChats,
    BotCommandScopeChat,
    BotCommandScopeDefault,
)
from aiohttp import web

from config import Config
from db import Database
from handlers import admin_router, user_router
from order_service import deliver_confirmed_order
from platega import PlategaClient, PlategaError
from webapp_server import create_web_app

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    stream=sys.stdout,
)
logger = logging.getLogger("zverki-bot")


async def payment_poller_loop(
    bot: Bot,
    db: Database,
    config: Config,
    platega: PlategaClient,
    stop_event: asyncio.Event,
) -> None:
    """Фоновый цикл: освобождает просроченные брони и проверяет статусы оплат в Platega."""
    while not stop_event.is_set():
        try:
            await db.release_expired_reservations()

            if platega.is_configured:
                pending_orders = await db.get_pending_platega_orders()
                for order in pending_orders:
                    tx_id = order.get("platega_tx_id")
                    if not tx_id:
                        continue
                    try:
                        status, _data = await platega.get_transaction_status(tx_id)
                    except PlategaError as exc:
                        logger.warning("Platega poll failed for order #%s: %s", order["id"], exc)
                        continue

                    if status == "CONFIRMED":
                        confirmed = await db.confirm_order(order["id"])
                        if confirmed:
                            await deliver_confirmed_order(bot, db, config, confirmed)
                    elif status in ("CANCELED", "CANCELLED", "EXPIRED", "FAILED"):
                        if await db.cancel_order(order["id"], "canceled"):
                            try:
                                await bot.send_message(
                                    order["user_id"],
                                    f"❌ Заказ #{order['id']} отменён (платёж не был завершён).",
                                )
                            except Exception:
                                pass
        except Exception:
            logger.exception("Error in payment_poller_loop")

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=5.0)
        except asyncio.TimeoutError:
            pass


async def main() -> None:
    config = Config()
    if not config.bot_token:
        raise RuntimeError("Не задан BOT_TOKEN! Добавьте его в .env или в переменные окружения Bothost.")

    db = Database(config.db_path)
    await db.connect()

    platega = PlategaClient(
        merchant_id=config.platega_merchant_id,
        secret=config.platega_secret,
        api_url=config.platega_api_url,
        payment_method=config.platega_payment_method,
        max_amount=config.max_transaction_amount,
    )

    bot = Bot(
        token=config.bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher(storage=MemoryStorage())

    dp["db"] = db
    dp["config"] = config
    dp["platega"] = platega

    dp.include_router(admin_router)
    dp.include_router(user_router)

    # Поднимаем встроенный HTTP-сервер (Telegram Mini App + /media/* + /webhook/platega)
    web_app = create_web_app(bot=bot, db=db, config=config, platega=platega)
    runner = web.AppRunner(web_app)
    await runner.setup()
    site = web.TCPSite(runner, host=config.web_host, port=config.web_port)
    await site.start()

    stop_event = asyncio.Event()
    poller_task = asyncio.create_task(payment_poller_loop(bot, db, config, platega, stop_event))

    logger.info(
        "Bot + Mini App started | HTTP=http://%s:%s | WEBAPP_URL=%s | DB=%s | Platega=%s",
        config.web_host,
        config.web_port,
        config.webapp_url or "(not set)",
        config.db_path,
        "configured" if platega.is_configured else "moderation/demo",
    )
    try:
        await bot.delete_webhook(drop_pending_updates=True)
        try:
            # Убираем команды бота из групповых чатов, оставляем только в личке
            await bot.delete_my_commands(scope=BotCommandScopeDefault())
            await bot.delete_my_commands(scope=BotCommandScopeAllGroupChats())
            await bot.delete_my_commands(scope=BotCommandScopeAllChatAdministrators())
            await bot.set_my_commands(
                [BotCommand(command="start", description="Открыть магазин")],
                scope=BotCommandScopeAllPrivateChats(),
            )
            for admin_id in config.admin_ids:
                try:
                    await bot.set_my_commands(
                        [
                            BotCommand(command="start", description="Открыть магазин"),
                            BotCommand(command="admin", description="Админ-панель"),
                            BotCommand(command="myid", description="Мой Telegram ID"),
                        ],
                        scope=BotCommandScopeChat(chat_id=admin_id),
                    )
                except Exception:
                    pass
        except Exception as exc:
            logger.warning("Failed to configure bot commands scope: %s", exc)
        await dp.start_polling(bot)
    finally:
        stop_event.set()
        poller_task.cancel()
        try:
            await poller_task
        except asyncio.CancelledError:
            pass
        await runner.cleanup()
        await db.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
