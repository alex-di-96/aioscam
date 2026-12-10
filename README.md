# AioScam

Async Python framework for building Max messenger bots, inspired by aiogram architecture.

## Version

**v0.3.0** — 2026-12-10

### What's new in v0.3.0

A full review release: every module of the framework was re-read against the
official MAX documentation and SDKs (synced on 2026-11-10, re-checked on
2026-12-07), the bots built on it were re-tested, and the optional AI branch was
hardened for real traffic.
Details: [ROADMAP](ROADMAP.md#v030--2026-12-10), [MAX upstream sync](docs/UPSTREAM_REVIEW_AND_AI_PLAN.md),
[API reference](docs/MAX_API_REFERENCE.md), [AI guide](docs/AI_GATEWAY.md).

**Fixed**

- Video and audio uploads failed with "Upload response is not valid JSON": the
  upload host answers `<retval>1</retval>` and the token comes from `POST /uploads`.
- A plain function used as a handler filter was silently ignored, so the handler
  ran for everyone. Callables (sync or async) are now evaluated; an unsupported
  filter object raises `TypeError` when the handler is registered.
- `A & B` filters lost the data of their members (`command_args`, ...).
- A middleware that awaited the next step without returning its result hid all
  sibling routers behind it.
- `Dispatcher()` required `MAX_BOT_TOKEN` in the environment even when the token
  was passed to `Bot(token=...)`.
- `event.answer()` failed for events without a sender (channel posts).
- Only HTTP 200 counted as success; any 2xx does now.
- A refusal that MAX reports as HTTP 200 with `"success": false` raised a plain
  `ApiError` whatever the cause. The error codes `not.found` and `chat.denied`
  now raise `NotFoundError` and `ForbiddenError`, as HTTP 404 and 403 do.
- `event.from_user` of a button press was a raw dict while a message gave a
  `User`, so `event.from_user.first_name` failed in callback handlers. It is a
  `User` now.
- `event.hide_keyboard()` and `event.answer_and_hide_keyboard()` removed every
  attachment of the message, so a photo with buttons lost the photo. Only the
  inline keyboard is removed or replaced now.
- `event.data["raw_update"]` held `None` for every field MAX did not send, so the
  documented `raw.get("message", {}).get("body", {}).get("attachments", [])`
  failed on a plain text message; attachment types were enum members instead of
  strings. It now holds plain JSON values and omits fields whose value is `None`.
- `I18n` preferred the `user_locale` of the update over the language stored in
  `event.data["locale"]`, so a language the user picked was ignored.
- An invalid `AIOSCAM_ENV` value attached a handler to the root logger, after
  which the application's own `logging.basicConfig()` did nothing.
- The startup report printed "/start — None" for a command without a description.
- `pydantic` 2.0.0–2.0.2 satisfied the declared requirement but the package did
  not import on them; the requirement is `pydantic>=2.0.3`.
- Markdown helpers produced wrong syntax: underline is `++text++` and a mention is
  `[Name](max://user/<id>)`.
- `get_me()` returned stale commands after `set_my_commands()`.

**Security**

- Request bodies and incoming updates (message texts, names, phone numbers) are
  no longer written to the log at INFO/ERROR — only at DEBUG, clipped.
- The bot token is never sent to a host other than the API host.
- WebApp `401` responses no longer echo the received `initData` or server hints;
  they carry a fixed text and a stable `code`.
- `WebAppFailGuard` behind a reverse proxy banned all users at once; pass
  `trusted_proxies=[...]` to `WebAppMiddleware`. Its memory is now bounded.
- SSE streams are bounded per user, in total and in buffered events.
- An SSE stream now ends when the `initData` (or session) it was opened with
  expires. Before, the age was checked only on connect, so whoever connected in
  time kept receiving events indefinitely.
- Importing the framework from another project no longer loads the `.env` of the
  framework's own checkout (editable installs leaked the development token).
- New database files are created readable by their owner only.
- Polls send user-written text as plain text and accept votes only from the chat
  the poll was posted in.
- `Contact.verify()` checks the MAX signature of a contact shared with
  `request_contact` and that it belongs to the sender.
- Downloads accept `max_bytes` and do not follow a symlink at the destination.

**New**

- `start_polling(concurrent_updates=True)` — one slow handler no longer delays
  other users; per-user order is kept. `handle_signals=True` for a clean stop on
  SIGTERM. `stop_polling()` interrupts an idle long poll at once.
- `event.answer_callback()`, `event.reply()`, `event.mid`, and
  `CallbackAnswerMiddleware` (dismisses the button spinner a handler forgot).
- `format="none"` / `ParseMode.NONE` sends plain text despite a bot default.
- `send_photo()` by URL, `notify=` on send/edit, `add_chat_members()` restored
  (MAX withdrew the removal notice), `create_webapp_deep_link()`, `escape_html()`.
- WebApp sessions (`WebAppSessionManager`, `WebAppMiddleware(sessions=...)`,
  `MaxSession` in `examples/webapp/max-bridge.js`): the page sends `initData`
  once and then works with a key that lives for minutes and renews itself while
  the mini-app is open. A leaked `initData` or key is useful for minutes instead
  of a day, a replayed key closes the session, event streams are opened with
  single-use tickets so nothing reusable reaches a URL, and
  `revoke_user()` closes a blocked user's open mini-apps at once.
- AI: per-user limits (`AIUsageLimiter`), persistent history
  (`SQLiteHistoryStore`), typing indicator, token usage and safe diagnostics.
- `get_messages(before=..., after=...)` and
  `send_comment(..., disable_link_preview=True)` (MAX API schema 0.0.34);
  `Subscription.time` and `Subscription.update_types`.

**Migration notes**

- Python **3.11 or newer** is required. Python 3.9 and 3.10 have reached upstream
  end of life. The dependency floors are now `aiohttp>=3.14.4` and
  `python-dotenv>=1.2.2`; the FastAPI extra requires `fastapi>=0.141.1` and
  `starlette>=1.3.1`. Recreate an older environment before upgrading.
- The WebApp example binds to `127.0.0.1` by default. Set `API_HOST=0.0.0.0`
  explicitly when a container or another host must reach its HTTP listener;
  public deployments should terminate HTTPS at a reverse proxy.
- Tell API errors apart by `exc.code` (a string such as `not.found`), not by the
  message text: MAX may change the text. A `delete_message()` of a message that
  is already gone now raises `NotFoundError` — still an `ApiError`.
- In a callback handler `event.from_user` is a `User`: replace
  `event.from_user["first_name"]` / `.get(...)` with attribute access.
  `update.callback["user"]` stays the dict MAX sent.
- `event.data["raw_update"]` no longer contains keys with `None` values: use
  `.get()` instead of indexing a field that MAX may omit.
- `I18n` uses `event.data["locale"]` before `user_locale`. `event.data` lives for
  one update — see `examples/i18n_bot.py` for keeping the choice.
- `event.hide_keyboard()` keeps the other attachments of the message. To remove
  them as before, call `bot.edit_message(message_id, attachments=[])`.
- A `bot_added` update no longer carries `user` (MAX, November 2026):
  `event.user_id` and `event.from_user` are `None` in such a handler;
  `event.answer()` replies to the chat.
- A callable passed as a filter is now *called*. If you passed one by mistake,
  the handler will start (correctly) rejecting events.
- Handlers may name their first parameter freely; `data` is always passed when
  declared; `bot` is injected by name.
- `RateLimitConfig.retry_after_max` (default 120 s): a 429 asking for a longer
  wait is raised as `RetryAfter` instead of blocking the handler.
- An SSE stream opened with `initData` now closes when that `initData` expires
  (`auth_date + max_age`) after sending an `auth_expired` event. A page that keeps
  a stream open for longer must reconnect with a fresh credential — or use
  sessions, where `MaxSession.events()` does it by itself.
- WebApp `401` body: read `code` (`invalid_signature` / `expired` / `malformed`)
  instead of parsing the `error` text.
- `create_deep_link()` raises `ValueError` for a payload over 128 characters
  (MAX drops such a payload silently).
- An over-long upload file name is trimmed to 200 characters (MAX limit since
  November 2026), keeping the extension.
- Webhook: a malformed body answers 400; an update the framework cannot parse is
  acknowledged and skipped; a handler running longer than `ack_timeout` (25 s)
  is acknowledged while it finishes in the background.
- `edit_message(..., text=...)` preserves attachments (since 0.2.2-dev). Pass
  explicit `keyboard=None` to remove a keyboard.
- `get_messages(limit=...)` remains an alias for `count`; unsupported nonzero `offset`
  and nonempty `types` raise `ValueError`. Use `from_time` / `to_time` in milliseconds.
- Parent middleware wraps nested routers. A matching handler stops propagation even
  when it returns `None`.
- `ChatRegistry.sync()` no longer calls removed `GET /chats`; `bootstrap=True` raises
  `RemovedMethodError`.
- Use `X-Max-Bot-Api-Secret`, and supply the same secret to `subscribe_webhook()` and
  your webhook handler.

Verification (2026-12-10), offline, from a clean copy of the repository without a
`.env`: **1491 passed, 1 skipped** on Python 3.11.15 and on Python 3.13.13,
**1492 passed** on Python 3.12.3 with every optional test dependency installed,
and **1483 passed, 9 skipped** on the lowest dependency versions `pyproject.toml`
allows (the skips need optional Pillow or SQLAlchemy). The suite includes the Node
checks of the page-side code (`tests/test_max_bridge.js`, `tests/test_max_session.js`)
and runs every file of `examples/` through its own entry point against a loopback
MAX API that checks each request against the documented contract. The demo pages
were driven in a real headless browser with every third-party host blocked in
November; they have not changed since and that run was not repeated. Paid live
tests are excluded with `--ignore=tests/live`.

Nothing in this release was verified against a live MAX client or the live MAX
API: contact signatures, the restored `add_chat_members`, `notify=False`, the new
markup, WebApp sessions inside the MAX client, `hide_keyboard()` on a message with
media, and the error codes of HTTP 200 refusals are implemented from the
documentation, the OpenAPI schema and the official SDKs. The checklist is in
[ROADMAP](ROADMAP.md#не-проверено-вживую-нужна-проверка-на-тестовом-боте);
`examples/live_checks.py` has the `/check_*` commands for it.

### What's new in v0.2.2

> ⚠️ **Max API v2 migration** — old API domains shut down on **July 19, 2026**.
> Upgrade to this version to keep your bots alive.

- ✅ **Max API v2** — default base URL is now `platform-api2.max.ru`; all chat methods
  rewritten to the official path-param endpoints (`/chats/{id}/members/...`, `PUT /chats/{id}/pin`, …)
- ✅ **Mintsifry CA bundled** — `platform-api2.max.ru` is signed by the Russian Trusted CA, which
  most non-Russian systems don't trust; aioscam ships the official certificates (`aioscam/certs/`)
  and trusts them **only for bot API connections** — no system-wide certificate install needed
- ✅ **`ChatRegistry`** — Max removed `GET /chats`; the registry rebuilds "which chats am I in?"
  on the bot side: SQLite storage, auto-fill from events, persisted polling marker
  (restart resumes where you stopped), `sync()` reconciliation via per-chat lookups
- ✅ **Backlog policies** — `start_polling(bot, backlog="skip"|"process"|"collapse")`;
  `collapse` turns 50 stale `/start` presses from one user into a single event; fixed `skip_updates`,
  which silently skipped only ONE pending update
- ✅ **`PollManager`** — polls and quizzes for Max (the platform has no native ones): inline-keyboard
  emulation with live result bars, `priv`/`anon`/`pub` visibility, built-in `/poll` command,
  votes in SQLite, localized hints (ru/en)
- ✅ **Shared bot database** — one `.aioscam/bot.db` for all framework components
- ✅ **714/714 tests passing**, live-verified against `platform-api2.max.ru`

### What's new in v0.2.1
- ✅ **`HomePage`** — generic landing page for the server root, so a plain visitor/scanner sees a
  normal-looking page with no hint that `/api/*` exists; mount the real Mini App frontend under
  its own path instead
- ✅ **`WebAppMiddleware` 404/401 split** — a request with no `initData` at all now gets a plain 404
  (looks like the route doesn't exist); only a present-but-wrong signature gets 401
- ✅ **`api_prefix`** — move the API off the well-known `/api` path; `examples/webapp_bot.py` wires
  it through `WEBAPP_API_PREFIX` end to end, including server-side template rewriting for all 4
  frontend pages
- ✅ **`WebAppFailGuard`** — in-memory sliding-window per-IP ban for repeat failed-auth probing
- ✅ **633/633 tests passing**

### What's new in v0.2.0
- ✅ **`aioscam.webapp`** — server-side module for Max WebApps (mini apps): `validate_init_data()` /
  `validate_contact()` (HMAC-SHA256), `EventStreamManager` (SSE push, Bot → WebApp), `WebAppMiddleware`
  (validates `initData` on `/api/*` requests, static files stay public)
- ✅ **`BotCapabilities`** — `BotCapabilities.probe(bot)` reports what the bot can actually do at
  startup, since `GET /me` carries no permissions field; `caps.log_report(logger)` prints a banner
- ✅ **Hint-based exceptions everywhere** — every framework exception now carries a `.hint` with a
  concrete cause/fix, appended automatically to `str(exc)` (`ApiError`, `NetworkError`, `RetryAfter`,
  `UnauthorizedError`, `BotTokenError`, `DispatcherError`, and the new `WebApp*` exceptions)
- ✅ **`examples/webapp_bot.py` + `examples/webapp/*.html`** — working bot with a REST+SSE API and
  4 frontend pages (native Bridge SDK reference, Vue 3 demo, Chart.js, sortable table)
- ✅ **604/604 tests passing**

### What's new in v0.1.8.1
- ✅ **`AIOSCAM_ENV` / `AIOSCAM_API_URL`** — исправлен регистр env-переменных (`Aioscam_ENV` → `AIOSCAM_ENV`), на Linux mixed-case переменные не работали
- ✅ **PolyForm Noncommercial License 1.0.0** — смена лицензии с MIT

## Features

- 🚀 **Fully async** — `asyncio` + `aiohttp`
- 🎯 **aiogram-style API** — familiar decorators and patterns
- 🔄 **Router system** — modular, nestable
- 🎭 **Magic Filters** — `F.text`, `F.callback.payload`, `F.message.body.text`
- 🔧 **Middleware** — request/response pipeline
- 📦 **FSM** — `State`, `StatesGroup`, `MemoryStorage`
- 🛡️ **StateGuard** — blocks unauthorized commands during active FSM
- 🖼️ **Media** — upload/download images, video, audio, documents
- 📱 **Contact & Location** — inline buttons for phone and geolocation
- 📝 **Formatting** — Markdown and HTML
- 🔗 **Deep links** — `create_deep_link`, `parse_deep_link`, `StartCommand` filter
- 🌍 **I18n** — JSON-based translations, auto locale from `user_locale`
- 📋 **Bot Commands** — `set_my_commands()`; runtime version: `bot.framework_version`
- 🗑️ **Message Management** — delete, pin, edit
- 🌐 **Webhook** — built-in aiohttp server; any other web framework through `dp.feed_update()`
- 📡 **Polling** — long-polling with exponential backoff
- 🛡️ **Rate Limiter** — token bucket, 429 retry, exponential backoff
- 🔒 **Security** — webhook secret token, circular router detection
- 🪟 **WebApp (Mini Apps)** — `initData`/contact validation, SSE push (Bot → WebApp), `/api/*` middleware
- 📊 **`BotCapabilities`** — capability/permission report logged at startup
- 💡 **Hint-based exceptions** — every error tells you what to actually do about it
- 📇 **ChatRegistry** — bot-side chat list (Max removed `GET /chats`), persisted polling marker
- 🗳️ **Polls & Quizzes** — `PollManager` emulation with `/poll` command (no native polls in Max API)
- 🔐 **Mintsifry CA bundled** — works with `platform-api2.max.ru` out of the box, no system cert install
- 📦 **Python 3.11+** (tested on 3.11, 3.12 and 3.13)

## Installation

```bash
git clone https://github.com/alex-di-96/aioscam.git
cd aioscam
pip install -e .
```

```bash
pip install aioscam[ai]        # optional AI assistant (OpenAI-compatible gateways)
pip install aioscam[fastapi]   # installs FastAPI and uvicorn next to the framework
pip install aioscam[litestar]  # installs Litestar and uvicorn next to the framework
pip install aioscam[dev]       # pytest, ruff, mypy
```

`aioscam.webapp` (WebApp/Mini App support — `validate_init_data`, `EventStreamManager`,
`WebAppMiddleware`) needs **no extra install** — it only uses `aiohttp` and `pydantic`, both
already required by the base package. A plain `pip install aioscam` is enough.

## Quick Start

```python
import asyncio
from aioscam import Bot, Dispatcher, Router
from aioscam.filters import Command, F

dp = Dispatcher()
router = Router()

@router.message_created(Command("start"))
async def cmd_start(event):
    await event.answer("Hello! Send me anything.")

@router.message_created()
async def echo(event):
    await event.answer(event.text)

dp.include_router(router)

async def main():
    bot = Bot()  # token from MAX_BOT_TOKEN env
    await dp.start_polling(bot)

asyncio.run(main())
```

## Media

```python
from aioscam import InputMedia, InputMediaBuffer, UploadType

# Send from file path (type auto-detected from extension)
await bot.send_photo(chat_id=cid, user_id=uid, photo="photo.jpg")
await bot.send_video(chat_id=cid, user_id=uid, video="video.mp4", caption="Watch!")
await bot.send_document(chat_id=cid, user_id=uid, document="report.pdf")
await bot.send_audio(chat_id=cid, user_id=uid, audio="song.mp3")

# Auto-detect type
await bot.send_media(chat_id=cid, user_id=uid, media="anyfile.ext")

# From bytes buffer (no file on disk)
data = open("photo.jpg", "rb").read()
await bot.send_photo(chat_id=cid, user_id=uid, photo=data)

# Download incoming media into memory
image_bytes = await bot.download_file_bytes(url, token)

# Download to disk with unique temp name
path = Bot.make_temp_path(".jpg")  # /tmp/aioscam_20260528_143022_847291.jpg
await bot.download_file(path, url, token)
```

## FSM

```python
from aioscam.fsm import State, StatesGroup

class Registration(StatesGroup):
    waiting_name = State()
    waiting_age = State()
    waiting_email = State()
    waiting_phone = State()

@router.message_created(Command("register"))
async def start(event, state):
    await state.set_state(Registration.waiting_name)
    await event.answer("Step 1/4: Enter your name:")

@router.message_created(StateFilter(Registration.waiting_name))
async def name(event, state):
    await state.update_data(name=event.text)
    await state.set_state(Registration.waiting_age)
    await event.answer("Step 2/4: Enter your age:")
```

## WebApp (Max Mini Apps)

Server-side helpers for two-way communication between your bot and a Max WebApp (mini app) running
in the client's WebView:

```python
from aioscam.webapp import validate_init_data, EventStreamManager
from aioscam.webapp.aiohttp import WebAppMiddleware
from aioscam.utils.capabilities import BotCapabilities

# Validate the signed initData a WebApp page sends you
data = validate_init_data(raw_init_data, bot_token)  # -> WebAppInitData (HMAC-SHA256 checked)

# Push events from the bot to a connected WebApp over SSE
events = EventStreamManager()
await events.publish(user_id, "bot_message", {"text": "hi from the bot"})

# Protect your /api/* routes (static files stay public)
app.middlewares.append(WebAppMiddleware(bot_token=bot.token))

# Log what this bot can actually do at startup
caps = await BotCapabilities.probe(bot, webapp_url="https://example.com/webapp")
caps.log_report(logger)
```

Serve the server's HTTP root with a generic landing page instead of a hand-written `index.html` —
works with no JS (plain "Open in Max" link) and gives a scanner/plain visitor no hint that `/api/*`
exists. Mount your actual Mini App frontend under its own path (e.g. `/app`) and register
*that* path in the Max bot dashboard, not the bare root:

```python
from aioscam.webapp.aiohttp import HomePage

app.router.add_get("/", HomePage(bot).handler)
```

`WebAppMiddleware` already returns 404 (not 401) when a request carries no `initData` at all, so
blind probing of `/api/*` paths looks identical to a route that doesn't exist — only requests with
a (wrong) signature get a 401. For stronger masking, move the API off the well-known `/api` prefix
and add a `WebAppFailGuard` to flat-404 repeat offenders instead of letting them keep guessing:

```python
from aioscam.webapp.aiohttp import WebAppFailGuard, WebAppMiddleware

guard = WebAppFailGuard(max_failures=20, window=60, ban_seconds=300)
app.middlewares.append(
    WebAppMiddleware(bot_token=bot.token, api_prefix="/a8f3e1", fail_guard=guard)
)
```

Full working example with a REST+SSE backend and 4 frontend pages (native Bridge SDK reference,
Vue 3, Chart.js, sortable table): `examples/webapp_bot.py` + `examples/webapp/*.html` — run it with
`WEBAPP_API_PREFIX=/your-secret` to see `api_prefix` move the whole API and have the frontend pick
it up automatically (the server rewrites `const API_PREFIX = "/api";` in each served page).

## Rate Limiter

```python
from aioscam import Bot
from aioscam.limiter import RateLimitConfig

bot = Bot(rate_limit=RateLimitConfig.strict())   # 5 req/s, burst 10
bot = Bot(rate_limit=RateLimitConfig.relaxed())  # 30 req/s, burst 50
```

## Max API v2 (July 2026 migration)

Max shuts down the old API domains on **July 19, 2026**. aioscam ≥0.2.2 talks to
`platform-api2.max.ru` by default and bundles the Mintsifry (Russian Trusted) CA
certificates the new server is signed with — trust is scoped to the bot's HTTPS
connections only, your system trust store is never touched:

```python
bot = Bot()                          # just works on platform-api2.max.ru
bot = Bot(ssl_context=my_context)    # override if you need a custom trust chain
```

## Chat Registry

Max removed `GET /chats` — a bot can no longer ask the server which chats it is in.
`ChatRegistry` rebuilds that knowledge bot-side and persists it in SQLite:

```python
from aioscam import Bot, Dispatcher, ChatRegistry

registry = ChatRegistry()               # .aioscam/bot.db
dp = Dispatcher(registry=registry)

# backlog policy: what to do with updates accumulated while the bot was down
#   "skip"     — drop them (registry is still updated from ALL of them, in order)
#   "process"  — dispatch everything
#   "collapse" — 50 stale /start presses from one user become one event
await dp.start_polling(bot, backlog="collapse")

groups = await registry.groups()        # local, zero API calls
chats  = await registry.chats()
stats  = await registry.sync(bot)       # reconcile against live API + refresh bot permissions
```

The long-polling marker is persisted too: a restart resumes exactly where the bot
stopped, so `bot_added` events from downtime are not lost.

## Polls & Quizzes

Max Bot API has no native polls — `PollManager` emulates them over inline keyboards
with votes in SQLite and live result bars in the message:

```python
from aioscam import PollManager

polls = PollManager()                   # same .aioscam/bot.db
polls.attach(dp, command="poll")        # users get: /poll [priv|anon|pub] Вопрос | вар1 | вар2

# bot-driven poll (creator_id=None → no control buttons, close via code only)
poll_id = await polls.send_poll(bot, chat_id, "Deploy on Friday?", ["Yes", "No"],
                                visibility="pub", creator_id=admin_id)

await polls.send_quiz(bot, chat_id, "2+2?", ["3", "4"], correct_option=1,
                      explanation="Arithmetic.")

results = await polls.results(poll_id)
await polls.close_poll(bot, poll_id)
```

Visibility: `pub` shows voter names, `anon` shows aggregate bars, `priv` hides
everything — the creator reads the breakdown via a private "📊 Results" button.
Hint strings are localized (bundled ru/en): notifications follow the clicking
user's client locale, the shared message follows the creator's.

## API Coverage

| Category | Methods |
|----------|---------|
| **Bot Info** | `get_me`, `get_me_from_chat`, `set_my_commands`, `framework_version` |
| **Messages** | `send_message`, `edit_message`, `delete_message`, `get_message`, `get_messages`, `pin_message`, `delete_pin_message`, `get_pin_message` |
| **Media** | `send_photo`, `send_video`, `send_audio`, `send_document`, `send_media`, `download_file`, `download_file_bytes`, `get_upload_url`, `get_video` |
| **Callbacks** | `send_callback`, `send_action` |
| **Chats** | `get_chat_by_id`, `get_chat_by_link`, `edit_chat`, `delete_chat`, `add_chat_members`, `remove_member_chat`, `add_list_admin_chat`, `remove_admin`, `get_chat_members`, `get_chat_member`, `get_list_admin_chat`, `delete_me_from_chat`; ~~`get_chats`~~ (removed from Max API June 2026 — use `ChatRegistry`) |
| **Updates** | `get_updates`, `get_last_marker` |
| **Webhooks** | `subscribe_webhook`, `unsubscribe_webhook`, `get_subscriptions` |

**14 event types:** `message_created`, `message_callback`, `message_edited`, `message_removed`, `bot_started`, `bot_stopped`, `bot_added`, `bot_removed`, `chat_title_changed`, `dialog_cleared`, `dialog_muted`, `dialog_unmuted`, `user_added`, `user_removed`

**8 button types:** `CallbackButton`, `LinkButton`, `ChatButton`, `MessageButton`, `ClipboardButton`, `OpenAppButton`, `RequestContactButton`, `RequestGeoLocationButton`

## Project Structure

```
aioscam/
├── bot/          # Bot client — all API methods
├── certs/        # Bundled Mintsifry CA (platform-api2.max.ru TLS)
├── client/       # HTTP client (aiohttp, rate-limited, file upload/download)
├── db.py         # Shared SQLite bot database (.aioscam/bot.db)
├── dispatcher/   # Dispatcher, Router, EventContext, StateGuard
├── enums/        # 15 enum files
├── exceptions/   # 12 exception classes
├── filters/      # Command, Text, StartCommand, StateFilter, ContentType, F
├── fsm/          # State, StatesGroup, MemoryStorage
├── handler/      # MessageHandler, CallbackHandler, EventHandler
├── i18n/         # I18n — JSON translations, locale detection
├── limiter/      # RateLimiter, RateLimitConfig
├── methods/      # BaseMethod, GetMe, SendMessage, GetUpdates
├── middleware/   # BaseMiddleware, MiddlewareManager
├── polls/        # PollManager — polls/quizzes over inline keyboards
├── registry/     # ChatRegistry — bot-side chat list, persisted marker
├── types/        # Pydantic models — User, Chat, Message, Attachment, etc.
├── utils/        # KeyboardBuilder, formatting, deep_linking, media, BotCapabilities
└── webapp/       # validate_init_data, validate_contact, EventStreamManager, WebAppMiddleware
```

## Configuration

```env
MAX_BOT_TOKEN=your_token
AIOSCAM_ENV=prod   # debug | test | prod
```

## Testing

```bash
pip install -e ".[ai]" pytest pytest-asyncio pillow
python -m pytest tests -q --ignore=tests/live
```

The suite is offline: it needs no bot token and opens no connection outside
loopback. `tests/live` holds opt-in paid checks of an AI gateway. Current numbers
are in the [release notes](#whats-new-in-v030) above.

## Example Bots

| File | Description |
|------|-------------|
| `echo_bot.py` | Simple echo bot |
| `fsm_bot.py` | FSM registration flow |
| `keyboard_bot.py` | Inline keyboard demo |
| `callback_bot.py` | send_callback demo |
| `middleware_bot.py` | Logging + timing middleware |
| `router_bot.py` | Multi-router architecture |
| `webhook_bot.py` | Webhook mode (aiohttp) |
| `deep_link_bot.py` | Deep links + referral |
| `deep_link_test_bot.py` | Deep link raw update debugger |
| `i18n_bot.py` | Multilingual bot (ru/en) |
| `media_bot.py` | Media upload/download demo |
| `rate_limited_bot.py` | Rate limiter demo |
| `methods_bot.py` | Methods API demo |
| `demo_bot.py` | Full-featured demo (FSM, media, i18n, deep links, SQLAlchemy) |
| `run_bot.py` | Minimal launcher |
| `webapp_bot.py` | WebApp REST+SSE backend with sessions — `examples/webapp/*.html` frontends |
| `live_checks.py` | `/check_*` commands for manual acceptance in a real MAX client (contact signature, markup, `notify=False`, callbacks, media round trip); standalone or `LIVE_CHECKS=1` in `webapp_bot.py` |
| `poll_bot.py` | Polls & quizzes — `/poll` command, bot-driven polls, priv/anon/pub |
| `registry_bot.py` | ChatRegistry — `/chats` from local registry, `/sync`, backlog policies |

## License

[PolyForm Noncommercial License 1.0.0](https://polyformproject.org/licenses/noncommercial/1.0.0) — [aLex Di](https://github.com/alex-di-96)

Free for personal, educational, and other noncommercial use. Commercial use requires a separate license — contact the author.

## ☕ Support the Project

If you find AioScam useful and want to support its development, consider:

- 🍪 **Buy me a cookie** — [Boosty](https://boosty.to/alex.di/donate)
- ⭐ **Star the repo** — it helps with visibility
- 🐛 **Report bugs** — open issues for any problems you find
- 🤝 **Contribute** — PRs welcome!

Every cookie fuels more features, faster bug fixes, and better documentation! 🚀
