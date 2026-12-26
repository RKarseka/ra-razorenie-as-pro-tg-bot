"""Webhook entry point (Telegram 'serverless' style: no polling)."""

import logging

from aiohttp import web
from aiogram import Bot, Dispatcher
from aiogram.types import BotCommand
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application

from .config import config
from .handlers import (
    router, main_menu, _track, _untrack_all, start_deleter,
    store, wrap_sends, start_scheduled_visits, stop_scheduled_visits, restore_invitations,
)

logging.basicConfig(level=logging.INFO)

BOT_COMMANDS = [
    BotCommand(command="start", description="Меню"),
]


async def set_commands(bot: Bot):
    await bot.set_my_commands(BOT_COMMANDS)
    logging.info("bot command menu set")


async def on_startup(bot: Bot):
    url = config.webhook_base_url.rstrip("/") + config.webhook_path
    await bot.set_webhook(url,
                          allowed_updates=["message", "callback_query"])
    logging.info("webhook set to %s", url)


async def greet_users(bot: Bot):
    """Restore the reply keyboard after every (re)start and clean up
    the previous boot's transient messages."""
    await restore_invitations(bot)
    for aid in store.all_admin_ids():
        try:
            # Sweep all transient kinds except the keyboard anchor.
            await _untrack_all(bot, aid, skip=frozenset({"menu"}))
        except Exception:
            pass
    for uid in config.allowed_users:
        try:
            r = await bot.send_message(
                uid, "Бот запущен и готов к работе.",
                reply_markup=main_menu(),
            )
            await _untrack_all(bot, uid)
            _track(uid, "menu", r.message_id)
        except Exception:
            logging.exception("greeting to %s failed", uid)


def main():
    bot = Bot(token=config.bot_token)
    wrap_sends(bot)  # auto-track every outgoing message for later sweeps
    dp = Dispatcher()
    dp.include_router(router)
    dp.startup.register(set_commands)
    dp.startup.register(greet_users)

    async def _start_deleter(bot: Bot):
        start_deleter(bot)
    dp.startup.register(_start_deleter)
    dp.startup.register(start_scheduled_visits)
    dp.shutdown.register(stop_scheduled_visits)

    if config.mode != "webhook":
        import asyncio

        asyncio.run(dp.start_polling(bot))
        return

    if not config.webhook_base_url:
        raise RuntimeError("MODE=webhook requires WEBHOOK_BASE_URL")
    dp.startup.register(on_startup)

    app = web.Application()
    SimpleRequestHandler(dp, bot).register(app, path=config.webhook_path)
    setup_application(app, dp, bot=bot)
    web.run_app(app, host=config.webhook_host, port=config.webhook_port)


if __name__ == "__main__":
    main()
