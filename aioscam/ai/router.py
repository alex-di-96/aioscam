"""An opt-in MAX demo router with optional user access restrictions."""

import asyncio
import logging
from collections.abc import Iterable
from typing import Optional

from aioscam import Command, F, Router
from aioscam.ai.assistant import ChatAssistant, ConversationKey
from aioscam.ai.exceptions import AIError, AIQuotaError
from aioscam.ai.limits import AIUsageLimiter
from aioscam.enums import SenderAction
from aioscam.methods import SendMessage
from aioscam.utils.keyboard import KeyboardBuilder

logger = logging.getLogger(__name__)

# MAX shows "typing…" for a few seconds per request; refresh while generating.
_TYPING_REFRESH_SECONDS = 4.0


def build_ai_demo_menu() -> dict:
    """Build visible test instructions and buttons without calling a provider."""
    keyboard = (
        KeyboardBuilder(inline=True)
        .callback("Проверить AI", "ai:test")
        .row()
        .callback("Проверить память ×2", "ai:context")
        .row()
        .callback("Сбросить диалог", "ai:reset")
        .build()
    )
    return {
        "text": (
            "🤖 Тест ИИ\n"
            "1. «Проверить AI» — модель запомнит число 7 и ответит 7.\n"
            "2. «Проверить память ×2» — ожидается 14.\n"
            "3. «Сбросить диалог» — очистить историю.\n\n"
            "/ai <вопрос> — задать свой вопрос\n"
            "/ai_reset — сбросить диалог"
        ),
        "inline_keyboard": keyboard,
    }


def create_ai_router(
    assistant: ChatAssistant,
    *,
    bot_id: int,
    allowed_user_ids: Optional[Iterable[int]] = None,
    usage_limiter: Optional[AIUsageLimiter] = None,
    show_typing: bool = True,
) -> Router:
    """Handle /ai, /ai_reset and test buttons. Include before catch-all routers.

    Generated text is sent without markup; conversation keys include bot/chat/user.
    All users can use the demo by default. Pass allowed_user_ids to restrict it;
    an explicitly empty iterable denies everyone. Only an explicit AI command
    or its test button forwards a request to the provider.

    Args:
        usage_limiter: Per-user limits on paid generations. Strongly
            recommended for a bot that is open to everyone: without it any
            user can spend the provider budget as fast as the model answers.
        show_typing: Show the "typing…" indicator while the model generates.

    A generation takes seconds. Start polling with ``concurrent_updates=True``
    so that one user's request does not hold up everybody else's updates.
    """
    allowed = None if allowed_user_ids is None else frozenset(allowed_user_ids)
    if type(bot_id) is not int or (allowed is not None and any(type(uid) is not int for uid in allowed)):
        raise ValueError("bot_id and any supplied allowed_user_ids must be integers")
    if usage_limiter is not None and not isinstance(usage_limiter, AIUsageLimiter):
        raise TypeError("usage_limiter must be an AIUsageLimiter")
    router = Router("ai")

    def key_for(event):
        if event.user_id is None or event.chat_id is None:
            return None
        if allowed is not None and event.user_id not in allowed:
            return None
        return ConversationKey(bot_id, event.chat_id, event.user_id)

    async def reply(event, text):
        if event.chat_id is None:
            return
        # A bot may have a default Markdown mode. Use an explicitly plain method
        # so arbitrary model output is not parsed as markup by MAX.
        for offset in range(0, len(text), 4000):
            await event.bot.execute(
                SendMessage(chat_id=event.chat_id, text=text[offset : offset + 4000], parse_mode=None)
            )

    async def show_typing_once(event) -> bool:
        """Send one typing action; False when MAX refused (no point in repeating)."""
        try:
            await event.bot.send_action(event.chat_id, SenderAction.TYPING_ON)
            return True
        except Exception as exc:  # the indicator is cosmetic
            logger.debug("Typing indicator unavailable: %s", type(exc).__name__)
            return False

    async def keep_typing(event):
        """Refresh the indicator until cancelled — MAX hides it after a few seconds."""
        while True:
            await asyncio.sleep(_TYPING_REFRESH_SECONDS)
            if not await show_typing_once(event):
                return

    async def ask(event, key, prompt):
        if usage_limiter is not None:
            try:
                usage_limiter.check(key.user_id)
            except AIQuotaError as exc:
                minutes = max(1, round(exc.retry_after / 60))
                await reply(event, f"Лимит запросов к AI исчерпан. Попробуйте через {minutes} мин.")
                return

        typing = None
        if show_typing and event.chat_id is not None and await show_typing_once(event):
            # Shown right away; the background task only keeps it alive.
            typing = asyncio.ensure_future(keep_typing(event))
        try:
            completion = await assistant.ask_detailed(key, prompt)
        except ValueError:
            await reply(event, "Запрос пустой или слишком длинный.")
            return
        except AIError:
            await reply(event, "AI сейчас недоступен. Попробуйте позже; история диалога сохранена.")
            return
        finally:
            if typing is not None:
                typing.cancel()
                await asyncio.gather(typing, return_exceptions=True)

        answer = completion.text
        if completion.truncated:
            # The model stopped at the output-token limit, not at the end of its thought.
            answer += "\n\n… (ответ обрезан по лимиту длины)"
        await reply(event, answer)

    async def reset(event, key):
        try:
            await assistant.reset(key)
        except AIError:
            await reply(event, "Диалог занят. Повторите сброс после завершения запросов.")
            return
        await reply(event, "Диалог сброшен.")

    @router.message_created(Command("ai"))
    async def ai_command(event, command_args=None):
        key = key_for(event)
        if key is None:
            await reply(event, "Доступ к AI ограничен настройками этого бота.")
        elif command_args:
            await ask(event, key, command_args)
        else:
            await event.answer(**build_ai_demo_menu(), format=None)

    @router.message_created(Command("ai_reset"))
    async def ai_reset(event):
        key = key_for(event)
        if key is None:
            await reply(event, "Доступ к AI ограничен настройками этого бота.")
            return
        await reset(event, key)

    @router.callback_query(F.callback_data.in_({"ai:test", "ai:context", "ai:reset"}))
    async def ai_button(event):
        key = key_for(event)
        if event.callback_id:
            await event.bot.send_callback(event.callback_id, notification="Принято" if key else "Нет доступа")
        if key is None:
            return
        if event.callback_data == "ai:reset":
            await reset(event, key)
        elif event.callback_data == "ai:context":
            await ask(event, key, "Умножь запомненное число на 2. Ответь только результатом.")
        else:
            await ask(event, key, "Запомни число 7. Ответь только: 7.")

    return router
