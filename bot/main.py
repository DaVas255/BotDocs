import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import MemoryStorage
from pydantic import ValidationError

from bot.config import Settings
from bot.database.connection import make_engine, make_sessions
from bot.handlers.flows import router
from bot.handlers.middleware import RateLimitMiddleware


async def run():
    try:
        settings = Settings()
    except ValidationError:
        raise SystemExit(
            "Укажите BOT_TOKEN в .env. При LEGAL_MOCK_MODE=false также заполните "
            "PRIVACY_POLICY_URL и TERMS_OF_SERVICE_URL."
        ) from None
    logging.basicConfig(
        level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s %(message)s"
    )
    engine = make_engine(settings.database_url)
    sessions = make_sessions(engine)
    dispatcher = Dispatcher(storage=MemoryStorage())
    dispatcher.message.outer_middleware(RateLimitMiddleware())
    dispatcher.callback_query.outer_middleware(RateLimitMiddleware())
    dispatcher.include_router(router)
    bot = Bot(settings.bot_token)
    logging.info("Starting bot")
    try:
        await dispatcher.start_polling(bot, sessions=sessions, settings=settings)
    finally:
        await bot.session.close()
        await engine.dispose()
        logging.info("Bot stopped")


if __name__ == "__main__":
    asyncio.run(run())
