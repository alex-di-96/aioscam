# AioScam — Документация (RU)

**v0.3.0** | [English](../en/README.md)

Что изменилось в v0.3.0: [исправления и миграция](../../README.md#whats-new-in-v030),
[актуальные контракты MAX API](../MAX_API_REFERENCE.md).

## Оглавление

1. [Установка](#установка)
2. [Быстрый старт](#быстрый-старт)
3. [Архитектура](#архитектура)
4. [Bot — методы](#bot)
5. [Медиафайлы](#медиафайлы)
6. [Dispatcher и Router](#dispatcher-и-router)
7. [EventContext](#eventcontext)
8. [Фильтры](#фильтры)
9. [FSM](#fsm)
10. [Middleware](#middleware)
11. [Клавиатуры](#клавиатуры)
12. [Deep links](#deep-links)
13. [I18n](#i18n)
14. [Rate Limiter](#rate-limiter)
15. [Webhook](#webhook)
16. [WebApp (мини-приложения)](#webapp-мини-приложения)
17. [BotCapabilities](#botcapabilities)
18. [ChatRegistry — реестр чатов](#chatregistry--реестр-чатов)
19. [Опросы и квизы (PollManager)](#опросы-и-квизы-pollmanager)
20. [Миграция Max API v2 и сертификаты](#миграция-max-api-v2-и-сертификаты)
21. [Исключения и hint](#исключения-и-hint)
22. [Конфигурация](#конфигурация)

---

## Что нового в 0.3.0

Полный список — в [ROADMAP](../../ROADMAP.md); что изменилось у MAX — в
[справочнике API](../MAX_API_REFERENCE.md#сверка-10-ноября-2026).

### Фильтры-функции

Фильтром может быть обычная функция (sync или async). Раньше такая функция молча
пропускалась, и обработчик срабатывал для всех.

```python
async def is_master(event) -> bool:
    return await db.role_of(event.user_id) == "master"

@router.message_created(Command("close"), is_master)
async def close_task(event, command_args=None):
    ...

# функция может вернуть dict — его ключи придут аргументами обработчика
def with_user(event):
    user = users.get(event.user_id)
    return {"user": user} if user else False

@router.callback_query(F.callback_data.startswith("task:"), with_user)
async def on_task(event, user):
    ...
```

### Ответ на нажатие кнопки

```python
from aioscam.middleware import CallbackAnswerMiddleware

dp.add_middleware(CallbackAnswerMiddleware())   # закроет нажатие, если обработчик забыл

@router.callback_query(F.callback_data == "done")
async def on_done(event):
    await event.answer_callback("Готово")        # всплывающее уведомление
    await event.hide_keyboard("<b>Закрыто</b>", format="html")
```

### Параллельная обработка и корректная остановка

```python
await dp.start_polling(
    bot,
    concurrent_updates=True,   # медленный обработчик не задерживает других пользователей
    handle_signals=True,       # SIGTERM/SIGINT → штатное закрытие хранилища и реестра
)
```

В режиме по умолчанию пачка событий обрабатывается целиком до следующего опроса.
С `concurrent_updates=True` события одного пользователя по-прежнему идут строго по
порядку, но события, обрабатывавшиеся в момент аварийного завершения, повторно не придут.

### Текст без разметки

```python
from aioscam.enums import ParseMode
from aioscam.utils.formatting import escape_html

bot = Bot(parse_mode=ParseMode.HTML)

# чужой текст — без разметки, даже если у бота задан parse_mode
await event.answer(user_text, format="none")

# или внутри HTML-сообщения — с экранированием
await event.answer(f"<b>Заявка:</b> {escape_html(user_text)}")
```

### Подтверждение номера телефона

```python
from aioscam.types.attachment import Contact

@router.message_created(StateFilter(Auth.waiting_contact))
async def on_contact(event):
    contact = next((a for a in event.message.attachments or [] if isinstance(a, Contact)), None)
    if contact is None or not contact.verify(event.bot.token, sender_id=event.user_id):
        await event.answer("Отправьте свой номер кнопкой «Поделиться контактом»")
        return
    phone = contact.phone        # подписан MAX и принадлежит отправителю
```

Подпись есть только у контакта, отправленного кнопкой `request_contact`. Номер, набранный
текстом, и карточка, прикреплённая через 📎, владение номером не подтверждают.

### WebApp за обратным прокси

```python
from aioscam.webapp.aiohttp import WebAppFailGuard, WebAppMiddleware

app = web.Application(middlewares=[
    WebAppMiddleware(
        bot_token=BOT_TOKEN,
        max_age=3600,
        fail_guard=WebAppFailGuard(),
        trusted_proxies=["127.0.0.1"],   # nginx на том же хосте
    ),
])
```

Без `trusted_proxies` все запросы приходят с адреса прокси, и `WebAppFailGuard` после
нескольких неудачных попыток одного сканера блокирует всех пользователей. Ответ 401 теперь
содержит фиксированный текст и поле `code` (`invalid_signature`, `expired`, `malformed`).

### Сессии WebApp с автообновлением

`initData` — это «пропуск на предъявителя»: кто получил строку, тот действует от имени
пользователя, пока она не истечёт. Если проверять её в каждом запросе, приходится выбирать:
длинный срок (утёкшая строка работает сутки) или короткий (открытое мини-приложение
нужно переоткрывать каждый час). Получить свежую `initData` без переоткрытия MAX не даёт.

Сессии снимают этот выбор:

```python
from aioscam.webapp import WebAppSessionManager
from aioscam.webapp.aiohttp import WebAppMiddleware

sessions = WebAppSessionManager(
    bot_token=BOT_TOKEN,
    key_ttl=900,                 # ключ живёт 15 минут, страница обновляет его сама
    session_ttl=12 * 3600,       # через 12 часов мини-приложение придётся открыть заново
    db_path=".aioscam/bot.db",   # сессии переживают перезапуск бота (не обязательно)
)
app = web.Application(middlewares=[
    WebAppMiddleware(bot_token=BOT_TOKEN, sessions=sessions),
])
app.on_startup.append(lambda _: sessions.start())
app.on_cleanup.append(lambda _: sessions.close())
```

На странице (`examples/webapp/max-bridge.js`):

```js
const session = new MaxBridge().createSession({
  onExpired: () => showBanner("Сессия истекла — откройте мини-приложение заново"),
});
const me = await session.json("/me");                       // GET /api/me
await session.json("/send", { json: { text: "привет" } });  // POST с JSON
session.events("/events", { events: { bot_message: (data) => render(data) } });
```

Что происходит:

1. Страница один раз отправляет `initData` на `POST /api/session`. Сервер принимает её только
   свежей (`init_data_max_age`, по умолчанию 5 минут) и только один раз, а в ответ выдаёт
   случайный ключ. Маршруты `/session`, `/session/refresh`, `/session/ticket`, `/session/close`
   обслуживает сам `WebAppMiddleware` — регистрировать их не нужно.
2. Остальные запросы идут с заголовком `Authorization: MaxSession <ключ>`. Обычные маршруты
   «сырую» `initData` больше не принимают (ответ 401, `code: "session_required"`) — иначе
   украденная строка обходила бы сессии. На время, пока у пользователей в кэше старая версия
   страницы, можно включить `allow_init_data=True`.
3. Пока страница открыта, она меняет ключ на новый (в половине срока жизни). Заменённый ключ
   действует ещё `grace` секунд и гаснет.
4. Страницу закрыли или телефон уснул дольше `key_ttl` — ключ умирает сам. Пользователь
   увидит ваш `onExpired` и откроет мини-приложение заново.
5. Поток событий открывается по одноразовому билету (`?ticket=...`, живёт 30 секунд):
   в адрес и в журнал веб-сервера не попадает ничего, что можно использовать повторно.

Что получает тот, кто украл данные:

| Украдено | Результат |
|---|---|
| `initData` | Ничего, если страница уже открыла сессию; в любом случае ничего через 5 минут |
| Ключ сессии | Доступ до ближайшей смены ключа. Если вор обновит ключ сам, настоящая страница предъявит уже заменённый — сервер закроет сессию целиком (`code: "session_revoked"`) |
| Билет потока | Ничего: билет одноразовый и уже использован |

Заблокировали сотрудника — закройте его открытые мини-приложения сразу:

```python
await sessions.revoke_user(user_id)
```

В обработчиках ничего не меняется: `request["webapp_init_data"]` заполнен как раньше, рядом
появляется `request["webapp_session"]`. С другим веб-сервером (FastAPI и т. п.) вызывайте
`sessions.open()`, `sessions.refresh()` и `sessions.authenticate()` из своих маршрутов —
менеджер не зависит от aiohttp.

Коды ответа 401, на которые может реагировать страница: `session_invalid`, `session_expired`,
`session_revoked`, `session_required`, `init_data_used`; 503 `busy` — достигнут `max_sessions`.

**Сторонние скрипты на странице.** Сессия защищает запросы, но не страницу: любой скрипт,
подключённый к ней, исполняется с её правами и видит `initData` и ключ сессии. Поэтому
библиотеки демо-страниц (Chart.js, Vue) лежат рядом со страницами, в `examples/webapp/vendor/`,
с записанными версиями и контрольными суммами, а не грузятся с CDN. Единственный внешний
скрипт — официальный мост MAX `https://st.max.ru/js/max-web-app.js`. В своём мини-приложении
держите библиотеки на своём хосте или подключайте их с атрибутом `integrity` и точной версией.

### Скачивание файлов с ограничением размера

```python
from aioscam.exceptions import DownloadTooLargeError

try:
    data = await bot.download_file_bytes(url, token, max_bytes=20 * 1024 ** 2)
except DownloadTooLargeError:
    await event.answer("Файл больше 20 МБ")
```

## Установка

```bash
# Из исходного кода (разработка)
git clone https://github.com/alex-di-96/aioscam.git
cd aioscam
pip install -e .

# Вместе с FastAPI и uvicorn (адаптера в пакете нет — см. раздел Webhook)
pip install aioscam[fastapi]

# Вместе с Litestar и uvicorn
pip install aioscam[litestar]

# Режим разработки (pytest, ruff, mypy)
pip install aioscam[dev]
```

`aioscam.webapp` (поддержка WebApp/мини-приложений) **не требует** отдельной установки — он
использует только `aiohttp` и `pydantic`, которые уже обязательны для базового пакета.
Отдельного `aioscam[webapp]` нет и не нужен: обычный `pip install aioscam` уже даёт
`validate_init_data`, `EventStreamManager` и `WebAppMiddleware`.

**Требования:** Python 3.11+, aiohttp>=3.14.4, python-dotenv>=1.2.2,
aiofiles>=23.0, pydantic>=2.0.3, magic-filter>=1.0. Для extra `fastapi`:
fastapi>=0.141.1 и starlette>=1.3.1.

В `examples/webapp_bot.py` HTTP слушает `API_HOST=127.0.0.1` по умолчанию,
порт задаётся через `API_PORT` (8080). Для доступа из другого контейнера или
хоста явно задайте `API_HOST=0.0.0.0`; публичный HTTPS обслуживает reverse proxy.

---

## Быстрый старт

```python
import asyncio
from aioscam import Bot, Dispatcher, Router
from aioscam.filters import Command

dp = Dispatcher()
router = Router()

@router.message_created(Command("start"))
async def cmd_start(event):
    await event.answer("Привет! Напиши мне что-нибудь.")

@router.message_created()
async def echo(event):
    await event.answer(event.text)

dp.include_router(router)

async def main():
    bot = Bot()  # Токен из MAX_BOT_TOKEN
    await dp.start_polling(bot)

asyncio.run(main())
```

`.env`:
```ini
MAX_BOT_TOKEN=ваш_токен
AIOSCAM_ENV=prod   # debug | test | prod
```

---

## Архитектура

```
aioscam/
├── bot/          # Bot — все API методы
├── client/       # HTTP клиент (aiohttp + rate limiter + upload/download)
├── dispatcher/   # Dispatcher, Router, EventContext, StateGuard
├── enums/        # 15 enum-файлов
├── exceptions/   # 12 классов исключений
├── filters/      # Command, Text, StartCommand, StateFilter, ContentType, F
├── fsm/          # State, StatesGroup, MemoryStorage
├── handler/      # MessageHandler, CallbackHandler, EventHandler
├── i18n/         # I18n — JSON-переводы, авто-локаль
├── limiter/      # RateLimiter, RateLimitConfig
├── methods/      # BaseMethod, GetMe, SendMessage, GetUpdates
├── middleware/   # BaseMiddleware, MiddlewareManager
├── types/        # Pydantic-модели (User, Chat, Message, Attachment, …)
├── utils/        # KeyboardBuilder, formatting, deep_linking, media, BotCapabilities
└── webapp/       # validate_init_data, validate_contact, EventStreamManager, WebAppMiddleware
```

---

## Bot

### Сообщения

```python
await bot.send_message(chat_id=123, user_id=456, text="Привет!", format="markdown")
await bot.edit_message(message_id="mid.abc", text="Новый текст")
await bot.delete_message(message_id="mid.abc")
await bot.send_action(chat_id=123, action=SenderAction.TYPING_ON)
```

### Медиафайлы

```python
# Отправка по пути (тип определяется по расширению)
await bot.send_photo(chat_id=123, user_id=456, photo="photo.jpg", caption="Фото!")
await bot.send_video(chat_id=123, user_id=456, video="video.mp4")
await bot.send_audio(chat_id=123, user_id=456, audio="song.mp3")
await bot.send_document(chat_id=123, user_id=456, document="report.pdf")
await bot.send_media(chat_id=123, user_id=456, media="file.ext")  # авто-тип

# Отправка из буфера памяти (без файла на диске)
from aioscam import InputMediaBuffer, UploadType
media = InputMediaBuffer(image_bytes, "photo.jpg", UploadType.IMAGE)
await bot.send_photo(chat_id=123, user_id=456, photo=media)

# Скачивание в память
data = await bot.download_file_bytes(url, token)  # → bytes | None

# Скачивание в файл
path = Bot.make_temp_path(".jpg")  # уникальное имя по datetime
await bot.download_file(path, url, token)          # → HTTP status code
```

### Callback и действия

```python
await bot.send_callback(callback_id=..., message="Ответ", notification="Попап")
await bot.send_action(chat_id=123, action=SenderAction.TYPING_ON)
```

### Чаты и пользователи

```python
me = await bot.get_me()
chat = await bot.get_chat_by_id(id=123)   # get_chats() deprecated — используйте ChatRegistry
chat = await bot.get_chat_by_id(chat_id=123)
members = await bot.get_chat_members(chat_id=123)
await bot.add_chat_members(chat_id=123, user_ids=[456, 789])
await bot.remove_member_chat(chat_id=123, user_id=456)
```

### Команды и версия SDK

```python
from aioscam.types.command import BotCommand
await bot.set_my_commands([
    BotCommand(name="start", description="Запустить бота"),
    BotCommand(name="help", description="Справка"),
])
print(bot.framework_version)  # Версия установленной сборки, без HTTP-запроса.
```

---

## Медиафайлы

### InputMedia — из файла

```python
from aioscam import InputMedia, UploadType

m = InputMedia("photo.jpg")       # → UploadType.IMAGE
m = InputMedia("video.mp4")       # → UploadType.VIDEO
m = InputMedia("song.mp3")        # → UploadType.AUDIO
m = InputMedia("doc.pdf")         # → UploadType.FILE
m = InputMedia("file", UploadType.IMAGE)  # явный тип
```

**Авто-определение по расширению:**
- `.jpg .jpeg .png .gif .webp .bmp` → IMAGE
- `.mp4 .mov .avi .mkv .webm` → VIDEO
- `.mp3 .ogg .wav .m4a .flac .aac .opus` → AUDIO
- всё остальное → FILE

### InputMediaBuffer — из памяти

```python
from aioscam import InputMediaBuffer, UploadType

b = InputMediaBuffer(bytes_data, "photo.jpg")            # тип из расширения
b = InputMediaBuffer(bytes_data, "file", UploadType.FILE)  # явный тип
```

### Скачивание входящих медиа

```python
# Из raw_update в хендлере (разобранное событие обычными JSON-значениями; полей со значением None нет):
raw = event.data.get("raw_update", {})
attachments = raw.get("message", {}).get("body", {}).get("attachments", [])

for att in attachments:
    payload = att.get("payload", {})
    url = payload.get("url")
    token = payload.get("token")

    if url and token:
        # Режим 1: в память (для обработки PIL, конвертации и т.д.)
        data = await event.bot.download_file_bytes(url, token)

        # Режим 2: в файл с уникальным именем
        from aioscam import Bot
        path = Bot.make_temp_path(".jpg")
        await event.bot.download_file(path, url, token)
```

### Стикеры

Боты **не могут отправлять** стикеры через Max Bot API. При получении:
```python
if att.get("type") == "sticker":
    code = att.get("payload", {}).get("code")   # код стикера
    url  = att.get("payload", {}).get("url")    # URL картинки
```

---

## Dispatcher и Router

```python
from aioscam import Dispatcher, Router

dp = Dispatcher(
    storage=MemoryStorage(),
    state_guard_commands={'/cancel', '/start'},
    state_guard_callbacks={'action:cancel'},
)

# Вложенные роутеры
admin_router = Router(name="admin")
user_router  = Router(name="user")
dp.include_router(admin_router)
dp.include_router(user_router)

# Политика обработки накопленных за даунтайм событий:
#   "skip"     — отбросить (по умолчанию; = устаревшему skip_updates=True)
#   "process"  — обработать все
#   "collapse" — схлопнуть повторы: 50 старых /start от одного юзера → один
await dp.start_polling(bot, backlog="collapse")
```

---

## EventContext

Контекст события — передаётся первым аргументом в каждый хендлер.

| Свойство | Тип | Описание |
|----------|-----|----------|
| `event` | Any | Сырой объект события |
| `bot` | Bot | Экземпляр бота |
| `data` | dict | Общие данные запроса |
| `user_id` | int\|None | ID пользователя |
| `chat_id` | int\|None | ID чата |
| `text` | str\|None | Текст сообщения |
| `payload` | str\|None | Deep link payload |
| `locale` | str\|None | Локаль пользователя |
| `callback_data` | str\|None | Данные callback-кнопки |
| `callback_id` | str\|None | ID callback (для send_callback) |
| `from_user` | User\|None | Отправитель; для нажатия кнопки — нажавший пользователь. `None` для событий без пользователя (`bot_added`, посты каналов) |
| `message` | Message\|None | Объект сообщения |

**Методы:**
```python
await event.answer("Текст", keyboard=kb, format="markdown")
await event.hide_keyboard("Новый текст")
await event.answer_and_hide_keyboard("Текст", keyboard=new_kb)
```

`hide_keyboard()` и `answer_and_hide_keyboard()` убирают или заменяют только inline-клавиатуру:
фото, файл и другие вложения сообщения остаются. Если вложение нельзя отправить повторно
(у него нет токена), до запроса выдаётся `ValueError` — вызовите `bot.edit_message()` с нужным
списком вложений.

---

## Фильтры

### Command

```python
@router.message_created(Command("start"))
@router.message_created(Command(["start", "help"]))  # несколько команд
```

Аргументы команды доступны через `command_args`:
```python
@router.message_created(Command("photo"))
async def cmd_photo(event, command_args: str = None):
    # /photo /path/to/file.jpg → command_args = "/path/to/file.jpg"
```

### StartCommand (Deep link)

```python
from aioscam import StartCommand

@router.bot_started(StartCommand())           # любой payload
@router.bot_started(StartCommand("ref_123"))  # точное совпадение
@router.bot_started(StartCommand(startswith="ref_"))  # префикс
@router.message_created(StartCommand())       # повторный вход через диплинк
```

Payload доступен через `start_payload`:
```python
async def handler(event, start_payload: str = None):
    print(start_payload)  # значение ?start=
```

### Text

```python
@router.message_created(Text("привет"))
@router.message_created(Text(contains=["слово1", "слово2"]))
@router.message_created(Text(startswith="prefix"))
@router.message_created(Text(regex=r"\d{4}"))
```

### StateFilter

```python
from aioscam import StateFilter

@router.message_created(StateFilter(MyState.waiting_name))
```

### Magic Filter

```python
from aioscam import F

@router.message_created(F.message.body.text.func(lambda t: "привет" in t.lower()))
@router.callback_query(F.callback_data.startswith("action:"))
@router.message_created(F.message.body.text == "")  # пустой текст (вложения)
```

---

## FSM

```python
from aioscam.fsm import State, StatesGroup

class MyState(StatesGroup):
    waiting_name  = State()
    waiting_age   = State()
    waiting_email = State()
    waiting_phone = State()

# В хендлере:
await state.set_state(MyState.waiting_name)
await state.update_data(name="Иван")
data = await state.get_data()    # {"name": "Иван"}
current = await state.get_state()  # "MyState:waiting_name"
await state.set_state(None)      # сброс
```

**StateGuard** — блокирует команды и callback-кнопки во время активного FSM состояния:
```python
from magic_filter import F

dp = Dispatcher(
    state_guard_commands={'/cancel', '/start'},
    state_guard_callbacks=[
        'action:cancel',                # exact match
        F.startswith('confirm_'),       # "confirm_yes|52507" — тоже пройдёт
        F.regexp(r'^nav:(back|next)$'),
    ],
    state_guard_hint_func=lambda s: "имя пользователя",
)
```
`state_guard_callbacks` — список из строк (exact match) и/или `magic_filter.F` выражений
(`.startswith()`, `.contains()`, `.regexp()`, комбинируются через `&` / `|` / `~`).
Список, а не `set` — `F`-выражения нехэшируемы.

---

## Middleware

```python
async def logging_middleware(event, handler):
    print(f"In: {event.text}")
    result = await handler(event)
    print(f"Done")
    return result

router.middleware()(logging_middleware)
```

---

## Клавиатуры

```python
from aioscam.utils.keyboard import KeyboardBuilder

builder = KeyboardBuilder(inline=True)

builder.callback("Кнопка", "action:click")
builder.link("Сайт", "https://example.com")
builder.request_contact("📱 Телефон")
builder.request_location("📍 Геолокация")
builder.clipboard("Копировать", "текст для копирования")
builder.row()  # новая строка

keyboard = builder.build().to_dict()
await event.answer("Выберите:", keyboard=keyboard)
```

**Типы кнопок:** `callback`, `link`, `message`, `clipboard`, `open_app`, `request_contact`, `request_geo_location` (тип `chat` в текущей документации MAX отсутствует; `KeyboardBuilder.chat()` оставлен для совместимости)

---

## Deep links

```python
from aioscam.utils.deep_linking import create_deep_link, parse_deep_link

link = create_deep_link("mybot", "ref_123")
# → "https://max.ru/mybot?start=ref_123"

info = parse_deep_link(link)
# → {"bot_username": "mybot", "start": "ref_123"}
```

**Обработка первого входа:**
```python
@router.bot_started(StartCommand())
async def on_deeplink(event, start_payload: str = None):
    print(f"Payload: {start_payload}")
    print(f"event.payload: {event.payload}")  # то же самое
```

**Повторный вход** — Max присылает `message_created` с текстом `/start <payload>`:
```python
@router.message_created(StartCommand())
async def on_repeat_deeplink(event, start_payload: str = None):
    print(f"Repeat visit with payload: {start_payload}")
```

---

## I18n

```python
from aioscam import I18n

i18n = I18n(path="locales/", default_locale="ru")

@router.message_created(Command("start"))
async def cmd_start(event):
    await event.answer(i18n(event, "welcome"))        # локаль события

text = i18n.translate("en", "welcome")                # явная локаль, без события
```

Локаль события — это `event.data["locale"]`, если её задал обработчик или middleware (выбор
самого пользователя), иначе `user_locale` из события Max, иначе `default_locale`.
`event.data` живёт одно событие: храните выбор в своём хранилище и возвращайте его в
middleware — см. `examples/i18n_bot.py`.

Файл `locales/ru.json`:
```json
{
  "welcome": "Добро пожаловать!",
  "help": "Справка"
}
```

---

## Rate Limiter

```python
from aioscam import Bot
from aioscam.limiter import RateLimitConfig

bot = Bot(rate_limit=RateLimitConfig(
    rate=10.0,      # запросов в секунду
    burst=20,       # максимальный burst
    max_retries=3,  # попыток при 429
    backoff_base=1.0,
))

# Пресеты:
bot = Bot(rate_limit=RateLimitConfig.strict())   # 5 req/s
bot = Bot(rate_limit=RateLimitConfig.relaxed())  # 30 req/s
```

---

## Webhook

```python
await dp.handle_webhook(
    bot=bot,
    host="0.0.0.0",
    port=8080,
    path="/webhook",
    secret_token="your_secret",
)
```

`handle_webhook()` запускает встроенный сервер aiohttp; `AiohttpWebhookHandler` подключает тот же
обработчик к вашему приложению aiohttp. Для других веб-фреймворков класса-адаптера нет: разберите
тело запроса в `Update` и передайте его в `dp.feed_update()`. Extras `fastapi` и `litestar` только
устанавливают эти фреймворки. Пример для FastAPI:

```python
import hmac

from fastapi import FastAPI, Header, HTTPException, Request

from aioscam import Bot, Dispatcher
from aioscam.types import Update

SECRET = "my_secret"          # секрет, переданный в bot.subscribe_webhook(url, secret=SECRET)
app = FastAPI()
bot, dp = Bot(), Dispatcher()


@app.post("/webhook")
async def webhook(request: Request, x_max_bot_api_secret: str = Header(default="")):
    if not hmac.compare_digest(x_max_bot_api_secret.encode(), SECRET.encode()):
        raise HTTPException(status_code=401)
    try:
        update = Update(**await request.json())
    except Exception:
        return {"ok": True, "skipped": True}  # неразбираемое событие Max доставлял бы повторно
    await dp.feed_update(bot, update)  # ошибка обработчика даёт HTTP 500, и Max повторит доставку
    return {"ok": True}
```

Max ждёт ответ 30 секунд; долгую работу передавайте в свою очередь.

---

## WebApp (мини-приложения)

Max открывает мини-приложения (WebApp) как обычный HTML/CSS/JS внутри WebView клиента.
`aioscam.webapp` — серверная часть: проверка того, что присылает страница, и push-уведомления
обратно через SSE.

### Валидация `initData`

Каждая страница мини-приложения получает подписанную строку `initData` из `window.WebApp.initData`.
Проверяйте её на сервере перед тем как доверять содержимому:

```python
from aioscam.webapp import validate_init_data, WebAppSignatureError, WebAppExpiredError

try:
    data = validate_init_data(raw_init_data, bot_token, max_age=3600)
except WebAppSignatureError:
    ...  # подпись не совпала — данные подделаны или не тот bot_token
except WebAppExpiredError:
    ...  # auth_date старше max_age

print(data.user.id, data.start_param)
```

`validate_contact(...)` — аналогичная HMAC-проверка для payload из `requestContact()`.

### Push-уведомления в WebApp (SSE)

```python
from aioscam.webapp import EventStreamManager

events = EventStreamManager()

# в хендлере роута /api/events:
async def sse_handler(request):
    return await events.stream(request, user_id=data.user.id)

# в любом другом месте бота:
await events.publish(user_id=123, event="bot_message", data={"text": "привет из бота"})
await events.broadcast({"type": "announcement", "text": "деплой завершён"})
```

`EventSource` (браузерный API под SSE) не умеет ставить кастомные заголовки. Без сессий
страница передаёт `initData` через query-параметр: `GET /api/events?initData=<raw>`
(`WebAppMiddleware` принимает `initData` из `Authorization: MaxWebApp <raw>`, заголовка
`X-Webapp-Init-Data` или `?initData=` — именно в этом порядке). Адрес запроса попадает в журнал
веб-сервера, поэтому для боевых мини-приложений включайте
[сессии](#сессии-webapp-с-автообновлением): поток тогда открывается по одноразовому билету.

Поток закрывается вместе с правом, по которому он открыт: когда истекает `initData`
(`auth_date + max_age`) или заканчивается сессия. Перед закрытием сервер отправляет событие
`auth_expired`, чтобы страница отличала «доступ закончился» от «связь пропала». До 0.3.0 срок
проверялся только при подключении, и уже открытый поток работал сколько угодно.

### Защита `/api/*` роутов

```python
from aioscam.webapp.aiohttp import WebAppMiddleware

app.middlewares.append(WebAppMiddleware(bot_token=bot.token))
```

Middleware валидирует только запросы с путём, начинающимся на `/api`; всё остальное (включая
`/static/*` и HTML-страницы) остаётся без проверки и доступно публично. Коды ошибок разделены
намеренно: если `initData` вообще не было в запросе — middleware отвечает обычным 404
(неотличимым от незарегистрированного роута), а если `initData` пришло, но не прошло проверку
(неверная подпись, истёк срок, повреждённый формат) — 401. Слепой перебор путей, который не
отправляет `initData`, не может отличить `/api/me` от 404 на несуществующем пути.

### Главная страница

`HomePage` даёт корню сервера безопасный контент вместо хардкод `index.html`: имя/описание бота
(из `bot.get_me()`) и кнопку "Open in Max" — без JS, без намёка на `/api/*`. Реальный фронтенд
мини-приложения монтируйте под отдельным путём и именно его регистрируйте как Mini App URL в
Max bot dashboard — не голый корень:

```python
from aioscam.webapp.aiohttp import HomePage

app.router.add_get("/", HomePage(bot).handler)              # публичная landing-страница
app.router.add_get("/app", serve_index)                     # Mini App URL из dashboard
app.router.add_static("/app", path=str(STATIC_DIR))
```

`HomePage(bot, title=..., description=..., extra_head=..., extra_body=...)` позволяет переопределить
текст или добавить свою разметку/скрипты поверх дефолтного каркаса — см. `examples/webapp_bot.py`.

### Маскировка `/api/*` от сканеров

Разделение 404/401 уже скрывает факт существования роута от тех, кто не отправляет `initData`.
Чтобы поднять планку против сканеров по словарю (которые пробуют типовые имена `/api`, `/api/me`,
`/api/auth`), уберите API с известного префикса `/api` через `api_prefix` и добавьте
`WebAppFailGuard`, чтобы вовсе перестать отвечать адресам, которые систематически не проходят
проверку:

```python
from aioscam.webapp.aiohttp import WebAppFailGuard, WebAppMiddleware

guard = WebAppFailGuard(max_failures=20, window=60, ban_seconds=300)
app.middlewares.append(
    WebAppMiddleware(bot_token=bot.token, api_prefix="/a8f3e1", fail_guard=guard)
)
```

После `max_failures` неудачных проверок за `window` секунд каждый запрос с этого адреса получает
плоский 404 на `ban_seconds` — проверка подписи даже не выполняется. Это доп. рубеж защиты против
автоматического перебора, а не замена самой HMAC-проверки. Не забудьте, что запросы фронтенда
(`fetch`/`EventSource`) должны идти на тот же `api_prefix` — см. как это сделано в
`examples/webapp_bot.py` ниже.

Полный рабочий пример — REST-эндпоинты (`/api/auth`, `/api/contact`, `/api/send`), SSE-эндпоинт
и 4 фронтенд-страницы — в `examples/webapp_bot.py` + `examples/webapp/*.html`. Запустите его с
`WEBAPP_API_PREFIX=/your-secret`, и весь API переедет на новый префикс целиком: сервер на лету
подменяет строку `const API_PREFIX = "/api";` в каждой отдаваемой странице, так что фронтенд
узнаёт реальный префикс без шага сборки и без дублирования значения вручную.

---

## BotCapabilities

`GET /me` в Max API не отдаёт поле permissions/capabilities, поэтому `BotCapabilities` собирает
картину из профиля бота и конфигурации, чтобы не дать вам предположить наличие функций, которые
на самом деле не настроены:

```python
from aioscam.utils.capabilities import BotCapabilities

caps = await BotCapabilities.probe(bot, webapp_url="https://example.com/webapp")
caps.log_report(logger)  # структурированный баннер при старте, включая warnings
```

Фичи Bridge SDK (haptic, биометрия, NFC, QR, контакты) — клиентские: сервер не может знать
платформу пользователя, поэтому они не входят в этот отчёт; проверяйте `window.WebApp.platform`
на фронтенде.

---

## ChatRegistry — реестр чатов

В июне 2026 Max удалил `GET /chats`: бот больше не может спросить сервер, в каких чатах он
состоит. `ChatRegistry` восстанавливает это знание на стороне бота и хранит в SQLite
(`.aioscam/bot.db` — общая база всех компонентов фреймворка):

```python
from aioscam import Bot, Dispatcher, ChatRegistry

registry = ChatRegistry()
dp = Dispatcher(registry=registry)
await dp.start_polling(bot, backlog="collapse")

await registry.chats()      # все известные чаты — без единого API-запроса
await registry.groups()     # только группы (type="chat")
await registry.dialogs()    # диалоги
await registry.get(chat_id) # один чат
```

**Как реестр пополняется:**
- события `bot_added` / `bot_started` / `chat_title_changed` применяются автоматически;
  `bot_removed` / `dialog_removed` помечают чат удалённым (soft-delete, строка остаётся);
- **lazy-discovery** — любое событие из неизвестного чата регистрирует его;
- **persist marker** — позиция long polling сохраняется: после рестарта бот продолжает с
  места остановки, и события даунтайма (например, добавление в группу) не теряются;
- реестровые события применяются к базе **во всех** backlog-режимах, даже при `"skip"`.

**Ручная сверка** (у Max нет события «права изменились» — только периодическая проверка):

```python
stats = await registry.sync(bot)
# {'bootstrapped': N, 'checked': N, 'updated': N, 'removed': N}
```

`sync()` проверяет каждый известный чат через `GET /chats/{id}` (403/404 → removed) и
обновляет права бота через `GET /chats/{id}/members/me` с TTL-кэшем (по умолчанию час).
Новые чаты он не находит: Max удалил `GET /chats`, поэтому `bootstrapped` всегда 0, а
`sync(bot, bootstrap=True)` выдаёт `RemovedMethodError`.

Пример: `examples/registry_bot.py`.

---

## Опросы и квизы (PollManager)

В Max Bot API **нет нативных опросов** (в отличие от Telegram). `PollManager` эмулирует их
inline-кнопками: голоса в SQLite (переживают рестарт), live-бары в сообщении, локализованные
подсказки (ru/en в комплекте — уведомления на языке кликающего, текст сообщения на языке
создателя; сам контент опроса не переводится).

```python
from aioscam import PollManager

polls = PollManager()               # та же .aioscam/bot.db
polls.attach(dp, command="poll")    # хендлер голосов + команда /poll + StateGuard-allowlist
```

Пользователи создают опросы прямо из чата:

```
/poll Куда идём обедать? | Кафе | Столовая | Останемся
/poll priv Оценка релиза? | 5 | 4 | 3
/poll pub Кто за пятницу? | За | Против
```

Режимы видимости:

| Режим | Что видно в сообщении |
|-------|----------------------|
| `pub` | бары + имена проголосовавших под каждым вариантом |
| `anon` | только бары и цифры (по умолчанию) |
| `priv` | только «Проголосовало: N»; раскладку видит автор по кнопке «📊 Результаты» (privates-уведомление) |

Программно (bot-driven):

```python
poll_id = await polls.send_poll(bot, chat_id, "Вопрос?", ["Да", "Нет"],
                                visibility="pub", creator_id=admin_id)
# creator_id=None → «ничейный» опрос: кнопок управления нет, закрыть можно только кодом

await polls.send_quiz(bot, chat_id, "2+2?", ["3", "4"], correct_option=1,
                      explanation="Арифметика.")   # ✅/❌ мгновенно, приватно

results = await polls.results(poll_id)   # счётчики в любой момент
await polls.close_poll(bot, poll_id)     # завершить: клавиатура убирается,
                                         # квиз раскрывает правильный ответ
```

Механика голосования: одиночный выбор — голос можно перенести; `multiple=True` — тумблер;
квиз — один ответ навсегда. `attach()` добавляет payload-префикс опросов и команду `/poll`
в allowlist StateGuard — пользователь внутри FSM-диалога всё равно может голосовать.

Пример: `examples/poll_bot.py`.

---

## Миграция Max API v2 и сертификаты

**До 19 июля 2026** все боты обязаны переехать на `platform-api2.max.ru` — старые домены
(`platform-api.max.ru`, `botapi.max.ru`) отключаются. aioscam ≥0.2.2 делает это из коробки:

- дефолтный base URL — `platform-api2.max.ru`; `/answers` (ответы на callback) теперь на том
  же домене, отдельного callback-домена больше нет;
- новый сервер подписан сертификатом **Минцифры** (Russian Trusted CA), которого нет в
  системных хранилищах большинства не-российских ОС. Фреймворк **включает официальные
  сертификаты в пакет** (`aioscam/certs/`, скачаны с gosuslugi.ru) и доверяет им только для
  соединений бота — системное хранилище не затрагивается, ничего устанавливать не нужно;
- переопределение: `Bot(ssl_context=...)` / `AioScamClient(ssl_context=...)`;
- лимит нового сервера — 30 запросов/сек (дефолт RateLimiter — 10/с, с запасом);
- `GET /chats` удалён из API — `Bot.get_chats()` помечен deprecated, используйте
  [ChatRegistry](#chatregistry--реестр-чатов).

---

## Исключения и hint

Каждое исключение фреймворка несёт `.hint` — конкретную причину или фикс — он автоматически
добавляется при `str()`:

```python
try:
    bot = Bot()
except BotTokenError as e:
    print(e)  # "Bot token is not provided — pass token=... to Bot(), or set the MAX_BOT_TOKEN environment variable"
    print(e.hint)  # только hint
```

`ApiError`, `NetworkError`, `TimeoutError`, `RetryAfter`, `UnauthorizedError`, `ForbiddenError`,
`NotFoundError`, `BotTokenError`, `DispatcherError` и исключения `WebApp*`
(`WebAppSignatureError`, `WebAppExpiredError`, `WebAppMissingFieldError`, `WebAppParseError`,
`FeatureUnavailableError`) несут дефолтный hint — переопределяется через `hint=...` при raise,
если нужна более конкретная подсказка.

`ApiError.code` — код ошибки MAX: строка вида `not.found` или `chat.denied`, либо `None`.
Max просит различать ошибки по нему, а не по тексту сообщения. Часть методов сообщает об
отказе ответом HTTP 200 с `"success": false` — это тоже `ApiError`, а коды `not.found` и
`chat.denied` дают `NotFoundError` и `ForbiddenError`. Список таких методов —
в [справочнике API](../MAX_API_REFERENCE.md#ошибки-http-200-не-означает-успех).

---

## Конфигурация

| Переменная | Обязательно | Описание |
|------------|-------------|----------|
| `MAX_BOT_TOKEN` | ✅ | Токен бота |
| `AIOSCAM_ENV` | ❌ | `debug` / `test` / `prod` (умолч. `prod`) |

```python
from aioscam.config import get_config
config = get_config()
print(config.token, config.env)
```

---

## Лицензия

[PolyForm Noncommercial License 1.0.0](https://polyformproject.org/licenses/noncommercial/1.0.0) — бесплатно для личного, образовательного и некоммерческого использования. Коммерческое использование требует отдельного соглашения — свяжитесь с автором.
