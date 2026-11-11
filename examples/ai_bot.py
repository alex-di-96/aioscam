"""Timeweb AI Gateway demo: /ai, /ai_reset and inline test buttons.

Install: pip install 'aioscam[ai]'
Set MAX_BOT_TOKEN, TIMEWEB_AI_API_KEY and TIMEWEB_AI_MODEL.
AI_ALLOWED_USER_IDS is optional; unset or blank allows all bot users.
Run: python examples/ai_bot.py
Do not run polling concurrently with another process using the same bot token.

Cost and load controls shown here (all optional, all recommended for a bot
that is open to everyone):

  AI_PER_MINUTE / AI_PER_DAY  per-user limits on paid generations (default 5 / 100;
                              0 disables a limit). Without them any user can spend
                              the provider budget as fast as the model answers.
  AI_HISTORY_DB               path of a SQLite file to keep conversations across
                              restarts (questions and answers are stored as text);
                              unset keeps history in memory only.

Polling runs with concurrent_updates=True: a generation takes seconds, and in
the default mode every other user's update would wait for it.
"""

import asyncio
import os

from aioscam import Bot, BotCommand, Command, Dispatcher
from aioscam.ai import (
    AIUsageLimiter,
    ChatAssistant,
    OpenAIChat,
    SQLiteHistoryStore,
    build_ai_demo_menu,
    create_ai_router,
)


def build_ai_client():
    """Construct only after explicit opt-in; no implicit provider credentials."""
    key = os.environ.get("TIMEWEB_AI_API_KEY", "")
    model = os.environ.get("TIMEWEB_AI_MODEL", "")
    raw_users = os.environ.get("AI_ALLOWED_USER_IDS", "").strip()
    try:
        users = {int(value.strip()) for value in raw_users.split(",") if value.strip()} if raw_users else None
    except ValueError:
        raise ValueError("AI_ALLOWED_USER_IDS must contain comma-separated integer MAX user IDs") from None
    if raw_users and not users:
        raise ValueError("AI_ALLOWED_USER_IDS must contain comma-separated integer MAX user IDs")
    client = OpenAIChat.timeweb(
        api_key=key,
        model=model,
        timeout=float(os.environ.get("AI_TIMEOUT", "30")),
        max_output_tokens=int(os.environ.get("AI_MAX_OUTPUT_TOKENS", "512")),
        token_parameter=os.environ.get("AI_TOKEN_PARAMETER", "max_tokens"),
    )
    return client, users


def build_ai_limiter():
    """Per-user limits from AI_PER_MINUTE / AI_PER_DAY; 0 switches a limit off."""
    per_minute = int(os.environ.get("AI_PER_MINUTE", "5"))
    per_day = int(os.environ.get("AI_PER_DAY", "100"))
    if not per_minute and not per_day:
        return None
    return AIUsageLimiter(per_minute=per_minute or None, per_day=per_day or None)


def build_ai_history_store():
    """Persistent history when AI_HISTORY_DB is set; None keeps it in memory."""
    path = os.environ.get("AI_HISTORY_DB", "").strip()
    return SQLiteHistoryStore(path) if path else None


async def main():
    client, users = build_ai_client()
    store = build_ai_history_store()
    async with client, Bot(auto_telemetry=False) as bot:
        me = await bot.get_me()
        assistant = ChatAssistant(client, history_store=store)
        dp = Dispatcher()
        dp.include_router(create_ai_router(
            assistant, bot_id=me["user_id"], allowed_user_ids=users, usage_limiter=build_ai_limiter(),
        ))

        @dp.message_created(Command("start"))
        async def start(event):
            await event.answer(**build_ai_demo_menu(), format=None)

        await bot.set_my_commands(
            [
                BotCommand(name="start", description="Открыть тест ИИ"),
                BotCommand(name="ai", description="Спросить AI / открыть тестовые кнопки"),
                BotCommand(name="ai_reset", description="Сбросить AI-диалог"),
            ]
        )
        try:
            # handle_signals: a plain "systemctl stop" then closes everything cleanly.
            await dp.start_polling(bot, backlog="skip", concurrent_updates=True, handle_signals=True)
        finally:
            if store is not None:
                await store.close()


if __name__ == "__main__":
    asyncio.run(main())
