import time
from collections import defaultdict, deque

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message


class RateLimitMiddleware(BaseMiddleware):
    def __init__(self):
        self.calls = defaultdict(deque)

    async def __call__(self, handler, event, data):
        user = getattr(event, "from_user", None)
        if user:
            now = time.monotonic()
            calls = self.calls[user.id]
            while calls and calls[0] < now - 10:
                calls.popleft()
            if len(calls) >= 20:
                if isinstance(event, CallbackQuery):
                    await event.answer(
                        "Слишком много запросов. Подождите несколько секунд.", show_alert=True
                    )
                elif isinstance(event, Message):
                    await event.answer("Слишком много запросов. Подождите несколько секунд.")
                return None
            calls.append(now)
            if len(self.calls) > 10000:
                self.calls = defaultdict(
                    deque, {k: v for k, v in self.calls.items() if v and v[-1] > now - 10}
                )
        return await handler(event, data)
