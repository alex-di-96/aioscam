"""
WebApp Bot — Max mini-app полный пример с двусторонней связью

АРХИТЕКТУРА
───────────
  Bot  ←──polling──→  Max API
   │                      ↑
   │  SSE push            │ OpenAppButton
   ▼                      │
  WebApp ──POST /api/*──► aiohttp server

ЭНДПОИНТЫ
──────────
  GET  /               — общая landing-страница (HomePage), без auth, без JS не ломается
  GET  /health          — статус сервера (без auth)
  GET  /app, /app/*     — Mini App фронтенд (HTML/JS) — это URL для Max bot dashboard,
                           НЕ bare WEBAPP_URL
  GET  {API_PREFIX}/me          — профиль пользователя из initData
  POST {API_PREFIX}/session     — initData → ключ сессии (один раз за запуск мини-приложения)
  POST {API_PREFIX}/session/refresh | /ticket | /close — обновление ключа, билет для SSE, выход
                                  (эти четыре маршрута обслуживает сам WebAppMiddleware)
  POST {API_PREFIX}/auth        — возвращает пользователя текущей сессии
  POST {API_PREFIX}/contact     — запрос и валидация контакта
  POST {API_PREFIX}/send        — WebApp отправляет сообщение через бота
  POST {API_PREFIX}/command     — WebApp вызывает команду бота (/start и т.д.) кнопкой
  GET  {API_PREFIX}/events      — SSE поток: bot→WebApp push-уведомления

  {API_PREFIX} = "/api" по умолчанию, переопределяется WEBAPP_API_PREFIX (см. ЗАПУСК).
  Фронтенд (index.html, index-vue.html, charts.html, table.html) узнаёт реальный
  префикс через подстановку `const API_PREFIX = "/api";` на сервере при отдаче
  страницы — см. build_web_app().

КОМАНДЫ БОТА
────────────
  /start               — приветствие
  /webapp              — открыть мини-приложение
  /echo <текст>        — бот отвечает + толкает событие в WebApp
  /status              — показывает активные SSE-подключения

ДВУСТОРОННЯЯ СВЯЗЬ
──────────────────
  WebApp → Bot:  POST /api/send → бот получает и обрабатывает
  Bot → WebApp:  SSE /api/events — real-time события от бота

БЕЗОПАСНОСТЬ
────────────
  • BOT_TOKEN никогда не покидает сервер
  • initData валидируется HMAC-SHA256 на каждом /api/* запросе
  • Контакт валидируется отдельным HMAC с user_id из initData
  • CORS ограничен WEBAPP_ORIGIN
  • Лимит тела запроса: 64 KB
  • Отсутствующий initData → 404 (как несуществующий роут), неверный → 401 —
    слепой перебор путей не отличает существующий /api/* от 404
  • WebAppFailGuard: после повторных неудачных попыток с одного адреса —
    плоский 404 без проверки подписи на ban_seconds

ЗАПУСК
──────
  export MAX_BOT_TOKEN=your_token_here
  export WEBAPP_URL=https://your-app.example.com
  export WEBAPP_ORIGIN=https://your-app.example.com
  export API_HOST=127.0.0.1             # use a reverse proxy for public HTTPS
  export API_PORT=8080
  export WEBAPP_API_PREFIX=/api          # optional — move off /api for stronger masking
  export WEBAPP_SESSION_KEY_TTL=900      # optional — seconds a session key lives (see build_sessions)
  export WEBAPP_SESSION_TTL=43200        # optional — seconds until the mini-app must be reopened
  export WEBAPP_SESSION_DB=.aioscam/bot.db  # optional — "" keeps sessions in memory only
  export LIVE_CHECKS=1                   # optional — adds /check_* commands for manual acceptance
  python examples/webapp_bot.py

  В Max bot dashboard в качестве Mini App URL указать WEBAPP_URL + /app
  (например https://your-app.example.com/app), а не сам WEBAPP_URL —
  bare WEBAPP_URL отдаёт только общую HomePage.
"""

import asyncio
import logging
import os
from pathlib import Path

from aiohttp import web

from aioscam import Bot, BotCommand, Command, Dispatcher, Router, __version__
from aioscam.utils.keyboard import KeyboardBuilder
from aioscam.utils.capabilities import BotCapabilities
from aioscam.webapp import (
    EventStreamManager,
    WebAppDataError,
    WebAppSignatureError,
    validate_contact,
)
from aioscam.webapp import WebAppSessionManager
from aioscam.webapp.aiohttp import HomePage, WebAppFailGuard, WebAppMiddleware, cors_middleware

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)

# ── Config ─────────────────────────────────────────────────────────────────────

BOT_TOKEN   = os.environ.get("MAX_BOT_TOKEN", "")
WEBAPP_URL  = os.environ.get("WEBAPP_URL",    "https://your-app.example.com")
WEBAPP_ORIGIN = os.environ.get("WEBAPP_ORIGIN", "*")
API_HOST    = os.environ.get("API_HOST", "127.0.0.1")
API_PORT    = int(os.environ.get("API_PORT",   "8080"))
API_PREFIX  = os.environ.get("WEBAPP_API_PREFIX", "/api")  # move off /api for stronger masking
MAX_BODY    = 64 * 1024  # 64 KB
WEBAPP_PATH = "/app"  # register WEBAPP_URL + WEBAPP_PATH as the Mini App URL in the Max bot dashboard
DOCS_URL    = "https://aioscam.readthedocs.io"

STATIC_DIR = Path(__file__).parent / "webapp"

# ── SSE manager (singleton) ────────────────────────────────────────────────────

sse = EventStreamManager()
fail_guard = WebAppFailGuard(max_failures=20, window=60.0, ban_seconds=300.0)
# Reverse proxies in front of this server (comma-separated addresses / CIDR).
# Behind nginx every request arrives from the proxy address; without this
# list the fail guard would ban all users at once after one scanner's probes.
TRUSTED_PROXIES = [p.strip() for p in os.getenv("WEBAPP_TRUSTED_PROXIES", "127.0.0.1,::1").split(",") if p.strip()]

# ── Bot setup ──────────────────────────────────────────────────────────────────

bot = Bot()
dp  = Dispatcher()
router = Router()


# ── Команды бота — общие payload-функции ─────────────────────────────────────
# Используются и обработчиками чата (/start и т.д.), и POST /api/command —
# нажатие кнопки в WebApp выполняет ту же логику, что и команда из чата.

async def _start_payload():
    payload = {
        "text": (
            "👋 Привет! Я демо-бот AioScam WebApp.\n\n"
            "Команды:\n"
            "/webapp — открыть мини-приложение\n"
            "/echo <текст> — эхо + push в WebApp\n"
            "/status — активные WebApp-сессии"
        )
    }
    if os.environ.get("AI_ENABLED") == "1":
        menu = await _ai_payload()
        payload["text"] += "\n\n" + menu["text"]
        payload["inline_keyboard"] = menu["inline_keyboard"]
    return payload


async def _ai_payload():
    from aioscam.ai import build_ai_demo_menu

    return build_ai_demo_menu()


async def _webapp_payload():
    me = await bot.get_me()
    kb = KeyboardBuilder(inline=True)
    kb.open_app(
        text="Открыть мини-приложение",
        web_app=me["username"],
        contact_id=me["user_id"],
        payload="demo",
    )
    return {
        "text": "🚀 Нажми кнопку чтобы открыть мини-приложение:",
        "inline_keyboard": kb.build(),
    }


async def _status_payload():
    users = sse.active_users()
    total = sse.connection_count()
    if not users:
        text = "📭 Нет активных WebApp-сессий"
    else:
        lines = [f"📡 Активных WebApp-сессий: {total}"]
        for uid in users:
            n = sse.connection_count(uid)
            lines.append(f"  • user_id={uid}: {n} вкладка(ок)")
        text = "\n".join(lines)
    return {"text": text}


COMMAND_HANDLERS = {
    "start":  _start_payload,
    "webapp": _webapp_payload,
    "status": _status_payload,
    "ai": _ai_payload,
}


@router.message_created(Command("start"))
async def cmd_start(event):
    payload = await _start_payload()
    await event.answer(payload["text"], inline_keyboard=payload.get("inline_keyboard"))


@router.message_created(Command("webapp"))
async def cmd_webapp(event):
    payload = await _webapp_payload()
    await event.answer(payload["text"], inline_keyboard=payload.get("inline_keyboard"))


@router.message_created(Command("echo"))
async def cmd_echo(event):
    """Отвечает в чат И толкает событие в открытый WebApp пользователя."""
    text = event.message.body.text.replace("/echo", "", 1).strip()
    if not text:
        await event.answer("Использование: /echo <текст>")
        return

    user_id = event.user_id
    if user_id is None:
        return

    # Ответ в чат
    await event.answer(f"🔁 {text}")

    # Push в WebApp (если открыт)
    n = await sse.publish(
        user_id=user_id,
        event="bot_message",
        data={
            "text": text,
            "from": "bot",
            "command": "echo",
        },
    )
    if n:
        await event.answer(f"📡 Отправлено в {n} WebApp-сессию(й)")


@router.message_created(Command("status"))
async def cmd_status(event):
    payload = await _status_payload()
    await event.answer(payload["text"])


@router.message_created()
async def on_any_message(event):
    """Все обычные сообщения — пушим в WebApp как уведомление."""
    if not event.message:
        return
    body = event.message.body
    text = getattr(body, "text", "") or ""
    if not text or text.startswith("/"):
        return

    user_id = event.user_id
    if user_id is None:
        return

    n = await sse.publish(
        user_id=user_id,
        event="chat_message",
        data={
            "text": text,
            "from": "user",
            "user_id": user_id,
        },
    )
    if n:
        logger.info(f"SSE push chat_message → user={user_id} connections={n}")


# ── API handlers ───────────────────────────────────────────────────────────────

async def handle_health(request: web.Request) -> web.Response:
    return web.json_response({
        "ok": True,
        "service": "aioscam-webapp",
        "framework_version": __version__,
        "ai_enabled": os.environ.get("AI_ENABLED") == "1",
        "sse_users": sse.connection_count(),
    })


async def handle_me(request: web.Request) -> web.Response:
    """
    GET /api/me
    Возвращает профиль пользователя из initData (без обращения к API Max).
    """
    init_data = request["webapp_init_data"]
    user = init_data.user
    return web.json_response({
        "ok": True,
        "user": {
            "id":            user.id if user else None,
            "first_name":    user.first_name if user else None,
            "last_name":     user.last_name if user else None,
            "username":      user.username if user else None,
            "language_code": user.language_code if user else None,
            "photo_url":     user.photo_url if user else None,
        },
        "start_param":  init_data.start_param,
        "auth_date":    init_data.auth_date,
        "sse_active":   sse.connection_count(user.id) > 0 if user else False,
    })


async def handle_auth(request: web.Request) -> web.Response:
    """
    POST /api/auth
    Валидирует initData (middleware уже сделал это) и возвращает user.
    Используй при первом открытии WebApp для идентификации пользователя.
    """
    init_data = request["webapp_init_data"]
    user = init_data.user

    logger.info(f"Auth OK: user_id={user.id if user else 'none'} start_param={init_data.start_param!r}")

    return web.json_response({
        "ok": True,
        "user": {
            "id":            user.id if user else None,
            "first_name":    user.first_name if user else None,
            "last_name":     user.last_name if user else None,
            "username":      user.username if user else None,
            "language_code": user.language_code if user else None,
            "photo_url":     user.photo_url if user else None,
        },
        "start_param": init_data.start_param,
        "platform":    request.headers.get("X-Max-Platform"),
    })


async def handle_contact(request: web.Request) -> web.Response:
    """
    POST /api/contact
    Body: { phone, authDate, hash }  (от window.WebApp.requestContact())

    Двойная проверка:
    1. initData middleware уже проверил сессию
    2. Здесь проверяем хеш контакта (привязан к user_id из initData)
    """
    init_data = request["webapp_init_data"]

    if not init_data.user:
        return web.json_response({"ok": False, "error": "No user in initData"}, status=400)

    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Invalid JSON"}, status=400)

    phone        = body.get("phone", "")
    auth_date    = body.get("authDate", "")
    contact_hash = body.get("hash", "")

    if not all([phone, auth_date, contact_hash]):
        return web.json_response(
            {"ok": False, "error": "Missing phone, authDate, or hash"}, status=400
        )

    try:
        contact = validate_contact(
            phone=phone,
            auth_date=auth_date,
            contact_hash=contact_hash,
            user_id=init_data.user.id,
            bot_token=BOT_TOKEN,
        )
    except WebAppSignatureError as exc:
        logger.warning(f"Contact signature invalid user_id={init_data.user.id}: {exc}")
        return web.json_response({"ok": False, "error": "Contact verification failed"}, status=401)
    except WebAppDataError as exc:
        logger.warning(f"Contact validation failed user_id={init_data.user.id}: {exc}")
        return web.json_response({"ok": False, "error": str(exc)}, status=400)

    logger.info(f"Contact validated: user_id={init_data.user.id} phone={contact.phone}")

    # Push в WebApp — подтверждение что контакт получен
    await sse.publish(
        user_id=init_data.user.id,
        event="contact_shared",
        data={"phone": contact.phone},
    )

    return web.json_response({"ok": True, "phone": contact.phone})


async def handle_send(request: web.Request) -> web.Response:
    """
    POST /api/send
    WebApp → Bot: отправляет сообщение через бота в чат пользователя.
    Body: { text, chat_id? }

    Это и есть WebApp→Bot канал: пользователь пишет из мини-приложения,
    бот доставляет сообщение в чат (или в указанный chat_id).
    """
    init_data = request["webapp_init_data"]
    if not init_data.user:
        return web.json_response({"ok": False, "error": "No user in initData"}, status=400)

    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Invalid JSON"}, status=400)

    text = (body.get("text") or "").strip()
    if not text:
        return web.json_response({"ok": False, "error": "text is required"}, status=400)
    if len(text) > 4000:
        return web.json_response({"ok": False, "error": "text too long (max 4000)"}, status=400)

    user_id = init_data.user.id
    chat_id = body.get("chat_id")
    # User IDs and chat IDs are different namespaces. A private reply uses
    # user_id only; an explicitly selected chat uses chat_id only.
    recipient = {"chat_id": chat_id} if chat_id is not None else {"user_id": user_id}

    try:
        result = await bot.send_message(
            **recipient,
            text=f"📱 [из мини-приложения]\n{text}",
        )
        logger.info(f"WebApp→Bot send: user_id={user_id} text={text!r:.50}")
    except Exception as exc:
        logger.error(f"Failed to send message: {exc}")
        return web.json_response({"ok": False, "error": "Failed to send message"}, status=500)

    # Пушим обратно в WebApp — подтверждение доставки
    await sse.publish(
        user_id=user_id,
        event="message_sent",
        data={"text": text, "ok": True},
    )

    return web.json_response({"ok": True, "mid": result.get("message", {}).get("body", {}).get("mid")})


async def handle_command(request: web.Request) -> web.Response:
    """
    POST /api/command
    WebApp → Bot: выполняет команду бота (как кнопку в чате) и доставляет
    результат в чат пользователя — та же логика, что у /start, /webapp, /status.
    Body: { "command": "start" | "webapp" | "status" | "ai" }
    "ai" sends the test menu to the chat; it does not generate an AI response.
    """
    init_data = request["webapp_init_data"]
    if not init_data.user:
        return web.json_response({"ok": False, "error": "No user in initData"}, status=400)

    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Invalid JSON"}, status=400)

    command = (body.get("command") or "").strip().lstrip("/")
    handler = COMMAND_HANDLERS.get(command)
    if command == "ai" and os.environ.get("AI_ENABLED") != "1":
        handler = None
    if handler is None:
        return web.json_response({"ok": False, "error": f"Unknown command: {command}"}, status=400)

    user_id = init_data.user.id
    payload = await handler()

    try:
        await bot.send_message(
            user_id=user_id,
            text=payload["text"],
            inline_keyboard=payload.get("inline_keyboard"),
        )
        logger.info(f"WebApp→Bot command: user_id={user_id} command={command!r}")
    except Exception as exc:
        logger.error(f"Failed to deliver command {command!r}: {exc}")
        return web.json_response({"ok": False, "error": "Failed to deliver command"}, status=500)

    await sse.publish(
        user_id=user_id,
        event="command_executed",
        data={"command": command, "text": payload["text"]},
    )

    return web.json_response({"ok": True, "command": command, "text": payload["text"]})


async def handle_events(request: web.Request) -> web.Response:
    """
    GET /api/events
    SSE поток: Bot → WebApp push-уведомления в реальном времени.

    События:
      connected      — подключение установлено
      bot_message    — бот прислал сообщение (/echo)
      chat_message   — пользователь написал в чат
      contact_shared — контакт получен
      message_sent   — WebApp-сообщение доставлено
      command_executed — WebApp выполнила команду бота (/api/command)

    Клиент (JS, см. examples/webapp/max-bridge.js):
      const session = bridge.createSession();
      session.events('/events', {events: {bot_message: data => console.log(data)}});

    Поток открывается по одноразовому билету (?ticket=...), а не по initData
    в адресе, и закрывается вместе с сессией: событие auth_expired, затем
    конец соединения.
    """
    init_data = request["webapp_init_data"]
    if not init_data.user:
        return web.json_response({"ok": False, "error": "No user in initData"}, status=400)

    user_id = init_data.user.id
    logger.info(f"SSE stream opened: user_id={user_id}")
    return await sse.stream(request, user_id=user_id)


# ── Landing page styling (dark, minimal — same family as ShortUrl's) ───────────

_HOMEPAGE_CSS = """
<style>
  /* !important: this block loads before the framework's own <style>, which would
     otherwise win the cascade on conflicting body/.description/.open-in-max rules */
  body { background: #0a0a0a !important; color: #999 !important; }
  h1 { font-weight: 300; letter-spacing: 0.12em; text-transform: uppercase; color: #fff; }
  .description { color: #777 !important; }
  .open-in-max { background: #5b8dee !important; }
  .divider { width: 60px; height: 1px; background: #2a2a2a; margin: 28px auto; }
  .demo-links { display: flex; gap: 10px; justify-content: center; flex-wrap: wrap; margin-top: 8px; }
  .demo-links a { font-size: 13px; padding: 8px 14px; border-radius: 8px;
                  border: 1px solid #2a2a2a; color: #8e8e93; text-decoration: none; }
  .demo-links a:hover { color: #fff; border-color: #5b8dee; }
  .footer { position: fixed; bottom: 0; left: 0; right: 0; text-align: center;
            padding: 0.75rem; font-size: 0.7rem; color: #444; letter-spacing: 0.03em;
            background: #0a0a0a; border-top: 1px solid #1a1a1a; }
  .footer a { color: #555; text-decoration: none; }
  .footer a:hover { color: #5b8dee; }
</style>
"""

_HOMEPAGE_BODY_TEMPLATE = """
<div class="divider"></div>
<div class="demo-links">
  <a href="{webapp_path}/charts.html">📊 Charts demo</a>
  <a href="{webapp_path}/table.html">📋 Table demo</a>
  <a href="{docs_url}" target="_blank" rel="noopener">📖 Документация</a>
</div>
<div class="footer">AioScam WebApp Demo · <a href="https://github.com/alex-di-96/aioscam" target="_blank" rel="noopener">github.com/alex-di-96/aioscam</a></div>
"""


# ── App factory ────────────────────────────────────────────────────────────────

@web.middleware
async def body_limit_middleware(request: web.Request, handler):
    """Reject requests with body > MAX_BODY bytes."""
    if request.content_length and request.content_length > MAX_BODY:
        return web.json_response(
            {"ok": False, "error": "Request body too large"}, status=413
        )
    return await handler(request)


@web.middleware
async def auth_log_middleware(request: web.Request, handler):
    """Log failed auth attempts."""
    response = await handler(request)
    if response.status == 401 and request.path.startswith(API_PREFIX):
        logger.warning(
            f"Auth failed: {request.method} {request.path} "
            f"from {request.headers.get('X-Real-IP', request.remote)}"
        )
    return response


def build_sessions() -> WebAppSessionManager:
    """
    Session settings of the demo.

    WEBAPP_SESSION_KEY_TTL  — seconds one key lives (default 900). Also how
                              long a closed or sleeping mini-app keeps access.
    WEBAPP_SESSION_TTL      — seconds after which the mini-app must be
                              reopened regardless of renewals (default 12 h).
    WEBAPP_SESSION_DB       — SQLite file for sessions (default
                              .aioscam/bot.db); set to an empty string to keep
                              them in memory only.
    """
    return WebAppSessionManager(
        bot_token=BOT_TOKEN,
        key_ttl=int(os.getenv("WEBAPP_SESSION_KEY_TTL", "900")),
        session_ttl=int(os.getenv("WEBAPP_SESSION_TTL", str(12 * 3600))),
        db_path=os.getenv("WEBAPP_SESSION_DB", ".aioscam/bot.db") or None,
    )


def build_web_app() -> web.Application:
    sessions = build_sessions()
    app = web.Application(
        middlewares=[
            body_limit_middleware,
            auth_log_middleware,
            cors_middleware(allow_origins=[WEBAPP_ORIGIN]),
            WebAppMiddleware(
                bot_token=BOT_TOKEN, api_prefix=API_PREFIX,
                fail_guard=fail_guard, trusted_proxies=TRUSTED_PROXIES,
                # Sessions: the page sends initData once and then works with a
                # key that lives for minutes and renews itself. The middleware
                # serves {API_PREFIX}/session[/refresh|/ticket|/close] itself.
                # Raw initData is no longer accepted on the other routes.
                sessions=sessions,
            ),
        ],
        client_max_size=MAX_BODY,
    )
    # With a database file sessions survive a restart of the bot; an open
    # mini-app keeps working instead of asking the user to reopen it.
    app.on_startup.append(lambda _app: sessions.start())
    app.on_cleanup.append(lambda _app: sessions.close())

    # Public — generic landing page at the bare domain root. Doesn't hint that
    # API_PREFIX/* exists; works with no JS (plain "Open in Max" link).
    home = HomePage(
        bot,
        description="Демо-бот AioScam: двусторонняя связь Bot↔WebApp через SSE.",
        extra_head=_HOMEPAGE_CSS,
        extra_body=_HOMEPAGE_BODY_TEMPLATE.format(webapp_path=WEBAPP_PATH, docs_url=DOCS_URL),
    )
    app.router.add_get("/", home.handler)
    app.router.add_get("/health", handle_health)

    # Protected — все проходят через WebAppMiddleware
    app.router.add_get (f"{API_PREFIX}/me",      handle_me)
    app.router.add_post(f"{API_PREFIX}/auth",    handle_auth)
    app.router.add_post(f"{API_PREFIX}/contact", handle_contact)
    app.router.add_post(f"{API_PREFIX}/send",    handle_send)
    app.router.add_post(f"{API_PREFIX}/command", handle_command)
    app.router.add_get (f"{API_PREFIX}/events",  handle_events)

    # Mini App frontend — served under WEBAPP_PATH, not the bare root, so a
    # plain visitor of WEBAPP_URL never sees the interactive demo or its asset
    # paths. Register WEBAPP_URL + WEBAPP_PATH (not bare WEBAPP_URL) as the
    # Mini App URL in the Max bot dashboard — that's the URL opened by the
    # OpenAppButton inside the Max client.
    #
    # The frontend pages hardcode `const API_PREFIX = "/api";` as a readable
    # default; when WEBAPP_API_PREFIX moves the API elsewhere, that line is
    # rewritten on the fly so the demo keeps working without a build step.
    if STATIC_DIR.is_dir():
        templated_pages = {"index.html", "index-vue.html", "charts.html", "table.html"}
        placeholder = 'const API_PREFIX = "/api";'
        replacement = f'const API_PREFIX = {API_PREFIX!r};'

        def render_page(filename: str) -> str:
            text = (STATIC_DIR / filename).read_text(encoding="utf-8")
            return text.replace(placeholder, replacement)

        def make_page_handler(filename: str):
            async def _handler(request):
                return web.Response(text=render_page(filename), content_type="text/html")
            return _handler

        for filename in templated_pages:
            app.router.add_get(f"{WEBAPP_PATH}/{filename}", make_page_handler(filename))

        index_handler = make_page_handler("index.html")
        app.router.add_get(WEBAPP_PATH, index_handler)
        app.router.add_get(f"{WEBAPP_PATH}/", index_handler)

        # Fallback for non-templated assets (max-bridge.js, etc).
        app.router.add_static(WEBAPP_PATH, path=str(STATIC_DIR), name="static", show_index=False)
        logger.info(f"Serving Mini App frontend from {STATIC_DIR} at {WEBAPP_PATH} (api_prefix={API_PREFIX})")

    return app


# ── Entry point ────────────────────────────────────────────────────────────────

async def main():
    if not BOT_TOKEN:
        raise RuntimeError(
            "MAX_BOT_TOKEN environment variable is not set.\n"
            "  export MAX_BOT_TOKEN=your_token_here\n"
            "or create a .env file with MAX_BOT_TOKEN=..."
        )

    ai_client = None
    try:
        if os.environ.get("LIVE_CHECKS") == "1":
            # Команды /check_* для ручной приёмки на настоящем клиенте MAX
            # (examples/live_checks.py). Подключаются первыми: общий роутер
            # ниже содержит обработчик, который ловит все сообщения подряд.
            if __package__:
                from .live_checks import setup_live_checks
            else:
                from live_checks import setup_live_checks
            setup_live_checks(dp)
        if os.environ.get("AI_ENABLED") == "1":
            # Import only when enabled, keeping the OpenAI dependency optional.
            if __package__:
                from .ai_bot import build_ai_client, build_ai_limiter
            else:
                from ai_bot import build_ai_client, build_ai_limiter
            from aioscam.ai import ChatAssistant, create_ai_router

            ai_client, users = build_ai_client()
            me = await bot.get_me()
            dp.include_router(create_ai_router(ChatAssistant(ai_client),
                                              bot_id=me["user_id"], allowed_user_ids=users,
                                              usage_limiter=build_ai_limiter()))
        await _run_demo()
    finally:
        if ai_client is not None:
            await ai_client.close()
        await bot.close()


async def _run_demo():
    # ── Register commands ──────────────────────────────────────────────────────
    commands = [
        BotCommand(name="start",  description="Приветствие"),
        BotCommand(name="webapp", description="Открыть мини-приложение"),
        BotCommand(name="echo",   description="Эхо + push в WebApp"),
        BotCommand(name="status", description="Активные WebApp-сессии"),
    ]
    if os.environ.get("AI_ENABLED") == "1":
        commands += [BotCommand(name="ai", description="Спросить AI"),
                     BotCommand(name="ai_reset", description="Сбросить AI-диалог")]
    await bot.set_my_commands(commands)

    # ── Probe and report capabilities ─────────────────────────────────────────
    caps = await BotCapabilities.probe(
        bot=bot,
        webapp_url=WEBAPP_URL if WEBAPP_URL != "https://your-app.example.com" else None,
    )
    caps.log_report(logger)

    logger.info(f"API server: http://{API_HOST}:{API_PORT}")

    dp.include_router(router)

    web_app = build_web_app()
    runner  = web.AppRunner(web_app)
    try:
        await runner.setup()
        site = web.TCPSite(runner, API_HOST, API_PORT)
        await site.start()
        logger.info("Ready.")
        await dp.start_polling(bot)
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        await runner.cleanup()
        logger.info("Stopped.")


if __name__ == "__main__":
    asyncio.run(main())
