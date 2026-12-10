# MAX Bot API — справочник AioScam

Проверено по официальной документации **6–7 сентября 2026 года**, дополнено по сверкам
**10 ноября** (раздел [«Сверка 10 ноября 2026»](#сверка-10-ноября-2026)) и **7 декабря
2026 года** (раздел [«Сверка 7 декабря 2026»](#сверка-7-декабря-2026)).
Это описание контрактов API и их отображения на методы фреймворка; живые запросы к боту
при обновлении справочника не выполнялись.

## Соединение и доставка событий

Базовый адрес: `https://platform-api2.max.ru`. Токен передаётся в
`Authorization: <token>`, без префикса Bearer и без query-параметра.
AioScam добавляет поставляемые CA Минцифры в SSLContext своего клиента.
Общий лимит платформы — 30 запросов/с. [Обзор API](https://dev.max.ru/docs-api).

Для рабочего окружения MAX предписывает Webhook; Long Polling оставлен для разработки
и тестирования. Эти способы нельзя использовать одновременно.
Webhook должен быть доступен по HTTPS на порту 443 с доверенной полной цепочкой
сертификатов; за обратным прокси приложение может слушать локальный HTTP-порт.
При подписке передавайте `secret`, а при приёме проверяйте **`X-Max-Bot-Api-Secret`**.
Ответ HTTP 200 требуется в течение 30 секунд. При ошибке доставки возможны повторы —
прикладные операции должны учитывать дубли.
[Подписка и требования доставки](https://dev.max.ru/docs-api/methods/POST/subscriptions).

Общий `Dispatcher.feed_update()` обновляет реестр и вызывает обработчик. Исключение
обработчика выходит в адаптер, который отвечает HTTP 500; детали остаются в логах.
Долгие задачи следует передавать в надёжную очередь приложения, учитывая 30-секундный
предел ответа. Встроенной постоянной очереди и дедупликации webhook пока нет.

| AioScam | HTTP-контракт |
| --- | --- |
| `get_subscriptions()` | `GET /subscriptions`, результат содержит `subscriptions` |
| `subscribe_webhook(url, secret=..., update_types=[...])` | `POST /subscriptions`, параметры в JSON |
| `unsubscribe_webhook(url)` | `DELETE /subscriptions?url=...`, без JSON-тела |
| `get_updates(marker=..., types=[...])` | `GET /updates`; `types` передаются через запятую |

Список подписок содержит объекты с URL и настройками событий; диспетчер также принимает
старый формат со строками URL.
[GET /subscriptions](https://dev.max.ru/docs-api/methods/GET/subscriptions),
[DELETE /subscriptions](https://dev.max.ru/docs-api/methods/DELETE/subscriptions).

В Long Polling `limit` находится в диапазоне 1–1000, `timeout` — 0–90 секунд.
Ответный `marker` указывает на следующую страницу. Передача маркера подтверждает чтение
предыдущих событий. **Без маркера сервер возвращает только последнее обновление**:
`backlog="process"` не восстанавливает произвольную историю, если сохранённого маркера нет.
[GET /updates](https://dev.max.ru/docs-api/methods/GET/updates).

AioScam сохраняет уже полученную часть backlog при ошибке следующего запроса.
Обычная пачка завершается до сохранения её маркера; события одного пользователя в одном
чате обрабатываются последовательно. Реестр SQLite хранит чаты и маркер, но не является
надёжной очередью необработанных событий: гарантии exactly-once нет.

## Бот и команды

| AioScam | HTTP-контракт |
| --- | --- |
| `get_me()` | `GET /me` |
| `set_my_commands(commands)` | **`PATCH /me/commands`**, JSON `{"commands": [...]}` |

В июле 2026 команды получили отдельный endpoint. Максимум — 32 команды;
пустой список удаляет все команды.
[Редактирование команд](https://dev.max.ru/docs-api/methods/PATCH/me/commands).

## Сообщения и callback

| AioScam | HTTP и параметры |
| --- | --- |
| `send_message(...)` | `POST /messages`; query: `chat_id` или `user_id`, `disable_link_preview` |
| `edit_message(message_id, ...)` | `PUT /messages?message_id=...` |
| `delete_message(message_id)` | `DELETE /messages?message_id=...` |
| `get_message(message_id)` | `GET /messages/{messageId}` |
| `get_messages(...)` | `GET /messages`; query: `chat_id`, `message_ids`, `count`, `from`, `to`, `before`, `after` |
| `send_callback(callback_id, ...)` | `POST /answers?callback_id=...`, также `disable_link_preview` |
| `get_video(video_token)` | `GET /videos/{videoToken}` |

Для чтения списка сообщений нужен `chat_id` или список `message_ids`.
Размер страницы `count` — 1–100, ответ содержит массив `messages`.
В AioScam `from_time` и `to_time` соответствуют полям `from` и `to`
(Unix timestamp в миллисекундах). В схеме OpenAPI эта пара помечена устаревшей в пользу
`before` / `after` — они доступны как одноимённые аргументы; страница метода описывает
только `from` / `to`. Старый `limit` сохранён как псевдоним `count`.
Платформа не поддерживает `offset` и `types` в этом методе:
непустые старые аргументы теперь вызывают ValueError.
[Чтение сообщений](https://dev.max.ru/docs-api/methods/GET/messages).

JSON сообщения содержит `text`, `attachments`, `link`, `notify`, `format`.
Текст — до 4000 символов, формат — `markdown` или `html`.
При редактировании отсутствие `attachments` сохраняет вложения,
а `attachments=[]` удаляет их. В AioScam опущенный `keyboard` сохраняет вложения;
явный `keyboard=None` сохраняет прежний интерфейс удаления вложений, включая кнопки.
[NewMessageBody](https://dev.max.ru/docs-api/objects/NewMessageBody).

Клавиатура ответа на callback находится в **`message.attachments`**,
а не в отдельном поле `keyboard`. Метод принимает текст или словарь NewMessageBody
в аргументе `message`. `disable_link_preview` передаётся как query-параметр.
Совместимый аргумент `notification` оставлен для всплывающих ответов.
[Ответ на callback](https://dev.max.ru/docs-api/methods/POST/answers).

В диалоге бот удаляет только собственные сообщения. В группах и каналах бот
с соответствующими правами администратора может удалять чужие сообщения.
Ограничение удаления — два сообщения/с на чат.
[Удаление сообщений](https://dev.max.ru/docs-api/methods/DELETE/messages).

Для отправки действует отдельный лимит два сообщения/с на получателя.
Общий RateLimiter AioScam ограничивает запросы к API и повторяет HTTP 429,
но не ведёт отдельные очереди для каждого чата — их следует организовать в приложении.
Поле `disable_link_preview` не относится к JSON сообщения.
[Отправка сообщений](https://dev.max.ru/docs-api/methods/POST/messages).

## Чаты и реестр

`GET /chats` удалён с июня 2026. `POST /subscriptions` не возвращает готовый список
чатов — он подписывает на события, из которых приложение собирает идентификаторы.
`ChatRegistry` выполняет эту задачу и поддерживает soft-delete.
`sync()` сверяет только известные чаты; `bootstrap=True` выдаёт `RemovedMethodError`
до HTTP-запроса.
[Замена GET /chats](https://dev.max.ru/docs-api/methods/GET/chats).

| Операция | HTTP-контракт |
| --- | --- |
| Информация / изменение | `GET /chats/{chatId}`, `PATCH /chats/{chatId}` |
| Членство бота / выход | `GET /chats/{chatId}/members/me`, `DELETE /chats/{chatId}/members/me` |
| Участники | `GET /chats/{chatId}/members`; `count`, `marker`, `user_ids` |
| Добавление участников | `POST /chats/{chatId}/members`, тело `{"user_ids": [...]}`, до 100 ID; с 9 сентября 2026 метод «ограничен» (см. сверку) |
| Удаление участника | `DELETE /chats/{chatId}/members?user_id=...` |
| Администраторы | `GET /chats/{chatId}/members/admins`, `POST /chats/{chatId}/members/admins` |
| Снятие прав | `DELETE /chats/{chatId}/members/admins/{userId}` |
| Закреплённое сообщение | `GET`, `PUT`, `DELETE /chats/{chatId}/pin` |
| Действие бота | `POST /chats/{chatId}/actions` |

В августе в PATCH чата добавлено `description`; пустая строка удаляет описание.
Также поддерживаются `icon`, `title`, `pin`, `notify`.
[Изменение чата](https://dev.max.ru/docs-api/methods/PATCH/chats/-chatId-).
Поле `is_channel` события `bot_added` отличает канал от группы. С ноября 2026 в этом
событии нет поля `user`: `event.user_id` и `event.from_user` равны `None`,
`event.answer()` отвечает по `chat_id`.
[События](https://dev.max.ru/docs-api/objects/Update).

## Комментарии к постам — август 2026

| AioScam | HTTP-контракт |
| --- | --- |
| `get_comments(message_id, ...)` | `GET /messages/{messageId}/comments` |
| `get_comment(message_id, comment_id)` | `GET /messages/{messageId}/comments/{commentId}` |
| `send_comment(message_id, text, ...)` | `POST /messages/{messageId}/comments` |
| `edit_comment(message_id, comment_id, text, ...)` | `PUT /messages/{messageId}/comments?comment_id=...` |
| `delete_comment(message_id, comment_id)` | `DELETE /messages/{messageId}/comments?comment_id=...` |

Здесь `message_id` — ID родительского поста. Для списка доступны `comment_ids`
через запятую, `before` / `after` в миллисекундах и `count` 1–100.
[Список](https://dev.max.ru/docs-api/methods/GET/messages/-messageId-/comments),
[Один комментарий](https://dev.max.ru/docs-api/methods/GET/messages/-messageId-/comments/-commentId-).

Комментарии содержат текст, `format` и ссылку `link` на комментарий-ответ.
Вложения и пересылка комментариев не поддерживаются. Для отправки нужны включённые
комментарии и права `read_all_messages` / `write`. Превью ссылок отключает
query-параметр `disable_link_preview` (`send_comment(..., disable_link_preview=True)`):
он есть в схеме OpenAPI и Go SDK v3, на странице метода не описан.
[Отправка](https://dev.max.ru/docs-api/methods/POST/messages/-messageId-/comments).

Редактирование зависит от авторства и права `edit`; удаление чужих комментариев —
от прав `read_all_messages` / `delete`.
[Редактирование](https://dev.max.ru/docs-api/methods/PUT/messages/-messageId-/comments),
[Удаление](https://dev.max.ru/docs-api/methods/DELETE/messages/-messageId-/comments).
В отдельных curl-примерах документации встречаются несоответствия:
в реализации использованы заголовок endpoint и таблица параметров соответствующей страницы.

Для событий доступны декораторы `comment_created()`, `comment_edited()`,
`comment_removed()`. При создании и изменении родительский пост находится в
`event.message.recipient.post_id`. При удалении объекта `message` нет: доступны
`event.event.message_id`, `event.event.post_id`, `event.chat_id`, `event.user_id`.
[Форматы событий](https://dev.max.ru/docs-api/objects/Update).

```python
@router.comment_created()
async def on_comment(event):
    post_id = event.message.recipient.post_id
    await event.bot.send_comment(
        post_id, "Спасибо за комментарий!",
        reply_to_mid=event.message.body.mid,
    )
```

## Загрузка файлов

`POST /uploads?type=image|video|audio|file` выдаёт URL для последующей загрузки.
Multipart-файл отправляется на полученный URL в поле `data`.
Путь `/upload_url` не является текущим контрактом.

Ограничения: изображение — 50 МБ и 7680×7680 px; видео — 250 МБ;
аудио — 256 МБ и 60 минут; файл — 4 ГБ. **Имя файла любого типа — не длиннее
200 символов** (ноябрь 2026); AioScam обрезает более длинное имя, сохраняя расширение.
Один URL предназначен для одного файла. Для видео и аудио используется токен,
полученный при запросе URL; для файла и изображения — результат загрузки.
Ответ сервера загрузки: изображение — `{"photos": {"<id>": {"token": ...}}}`,
файл — `{"fileId": ..., "token": ...}`, **видео и аудио — `<retval>1</retval>`
(не JSON)**. Пока вложение обрабатывается, `POST /messages` отвечает
`attachment.not.ready` — AioScam повторяет отправку с растущей паузой.
По URL можно отправить только изображение (`send_photo(photo="https://...")`).
[Загрузка медиа](https://dev.max.ru/docs-api/methods/POST/uploads).

## Mini Apps и подпись

`initData` доступен через `window.WebApp.initData`, а также через параметр
**`WebAppData` во фрагменте URL**. Это два уровня кодирования: URL-фрагмент содержит
закодированную строку query-параметров. Backend получает внутреннюю строку.
Значения для HMAC декодируются ровно один раз; дубли параметров отклоняются.
После проверки подписи JSON разбирается без повторного URL-декодирования.
Браузер не передаёт фрагмент серверу автоматически — для его отправки нужен JavaScript.
[Валидация MAX](https://dev.max.ru/docs/webapps/validation).

## Совместимость

Изменение профиля бота и автобрендинг отключены и не входят в возможности FW.
Прежние точки входа оставлены только как заглушки совместимости без записи в MAX.
[Поведение старых вызовов](MAX_PROFILE_COMPATIBILITY.md).

`delete_chat()` и поиск чата по публичному имени сохранены, но эти операции не входят
в подтверждённый выше текущий публичный контракт; их работа зависит от сервера.
Путей `DELETE /chats/{chatId}` и `GET /chats/{chatLink}` нет ни в схеме OpenAPI, ни на
dev.max.ru; официальные SDK эти вызовы удалили (TypeScript — в августе, Go — в v3).

[Официальная история изменений API](https://dev.max.ru/docs-api/changelog-api).

## Сверка 10 ноября 2026

Источники: dev.max.ru (журнал изменений API и платформы, страницы методов), репозитории
организации `max-messenger` (Go SDK до v2.4.10, TypeScript SDK 1.1.0, `maxbot`,
`api-schema`). Датировка журнала MAX — с точностью до месяца. Что из этого проверено
только по документации, а не на живом боте, отмечено отдельно.

### Изменилось у MAX после 19 октября

| Что | Контракт | В AioScam |
| --- | --- | --- |
| Имя загружаемого файла (ноябрь) | не более 200 символов для любого типа | имя обрезается с сохранением расширения |
| `notify` в `POST`/`PUT /messages` (ноябрь) | `false` действует не везде: десктоп и iOS — в диалогах и группах; Android — в диалогах всегда, в группах только при свёрнутом приложении; веб-клиент не поддерживает; в каналах отключить нельзя | параметр `notify=` у `send_message` / `edit_message` |
| `POST /chats/{chatId}/members` | уведомление «будет удалён 30 сентября» снято; метод описан как «ограничен с 9 сентября»: до 100 ID, нужно право `add_remove_members`, в канал добавить нельзя, в ответе `failed_user_ids` и `failed_user_details` | `add_chat_members()` снова отправляет запрос |
| `video_type` у видео-вложения | `"video"` или `"video_message"`; есть только в Go SDK 2.4.6, в документации и схеме нет | `Video.video_type`, `Video.is_video_message` |
| Повторный вход по диплинку | при незавершённом диалоге бот сразу получает новый `bot_started` с payload | описано в `create_deep_link()` |
| Bridge: `PermissionsManager` (октябрь) | доступ к камере и микрофону, Android и веб | `bridge.permissions` в примере |
| Заголовки `X-Max-Client-Name/Version/Runtime` | их начали отправлять официальные Go и TS SDK; требований к сторонним клиентам нет | не отправляются |

Схема OpenAPI (`api-schema`) с 18 сентября не менялась и расходится с документацией:
в схеме есть `mark_seen` и `CallbackAnswer.notification`, которых нет в описании методов.

### Уточнённые контракты

**Разметка текста** ([таблица](https://dev.max.ru/docs-api/use-cases/sending-messages/text-formatting)).
Markdown: `*курсив*`/`_курсив_`, `**жирный**`/`__жирный__`, `~~зачёркнутый~~`,
`++подчёркнутый++`, `` `моноширинный` ``, `[ссылка](https://...)`,
`[Имя Фамилия](max://user/<user_id>)`, `^^выделенный^^`, `# заголовок`, `> цитата`.
HTML: `<i>/<em>`, `<b>/<strong>`, `<del>/<s>`, `<ins>/<u>`, `<pre>/<code>`, `<a href>`,
`<a href="max://user/<id>">`, `<mark>`, `<h1>`–`<h4>`, `<blockquote>`.
В комментариях ссылки и упоминания не поддерживаются. Синтаксис экранирования Markdown
не описан — пользовательский текст отправляйте с `format="none"` или в HTML через `escape_html()`.

**Элементы `markup`**: `{type, from, length, url?, user_link?, user_id?}`; типы —
`strong, emphasized, monospaced, link, strikethrough, underline, user_mention, heading,
highlighted, quote`. По коду официального фреймворка `maxbot` `from` и `length` считаются
в единицах UTF-16 (в документации — «в символах»): используйте `MessageEntity.extract(text)`.

**Контакт `request_contact`** ([клавиатуры](https://dev.max.ru/docs-api/use-cases/sending-messages/keyboard)).
`payload = {vcf_info, max_info, hash}`; `hash == HMAC-SHA256(токен бота, vcf_info)`.
Контакт, отправленный иначе (через 📎, из телефонной книги), поля `hash` не имеет и номер
не подтверждает. В AioScam — `Contact.verify(bot_token, sender_id=...)`.

**Кнопки**: `callback, link, request_geo_location, request_contact, open_app, message,
clipboard`. Типа `chat` в документации нет. До 210 кнопок, 30 рядов, 7 в ряду (3 — если в
ряду `link`, `open_app`, `request_geo_location` или `request_contact`); текст 1–128;
`payload` callback и clipboard — до 1024; `url` — до 2048. При пересылке сообщения в другой
чат кнопки не пересылаются.

**Вложения**: всего не более 12 (изображения, видео и одна клавиатура); один `file` плюс
не более одной клавиатуры; стикер — единственное вложение; один контакт плюс клавиатура.

**Лимиты**: 30 запросов/с на платформу; не более 2 сообщений в секунду в один чат
(отправка, правка, удаление, `POST /answers`). AioScam ограничивает общий поток и повторяет
запрос по 429; отдельного лимита на чат пока нет.

**Редактирование**: сообщение с `inline_keyboard` — без срока давности; остальные в диалоге с
ботом — в течение 7 суток; в группах и каналах — без срока.

**Команды** (`PATCH /me/commands`): до 32; имя 1–64, описание 1–128 символов.

**Webhook**: только HTTPS и порт 443; ответ 200 за 30 секунд; иначе до 10 повторов с растущим
интервалом (60 с, 150 с, 375 с, …); после 8 часов без успешного ответа подписка удаляется.
Секрет — `^[a-zA-Z0-9_-]{5,256}$`, заголовок `X-Max-Bot-Api-Secret`.

**Диплинки**: `?start=<payload>` — до 128 символов (длиннее — не передаётся);
`?startapp=<payload>` — до 512 символов из латиницы, цифр, `_`, `-`.

**initData**: алгоритм проверки не менялся; для `auth_date` MAX рекомендует интервал 1 час
(в AioScam значение по умолчанию `max_age=86400`, задавайте `max_age=3600` для операций,
меняющих данные).

### Не подтверждено на живом боте

Подпись контакта; что именно «ограничено» в `POST /chats/{chatId}/members`; поведение
`notify=False`; отображение `notification` из `POST /answers` (в описании метода поля нет);
ответ сервера на слишком длинное имя файла.

## Сверка 7 декабря 2026

Источники: журнал изменений API, страница [«Общее описание»](https://dev.max.ru/docs-api),
страницы методов, `api-schema` 0.0.34, Go SDK (ветки v2 и v3, тег v3.0.0-rc.1),
TypeScript SDK. Полный перечень источников и вершин —
в [сверке с командой MAX](UPSTREAM_REVIEW_AND_AI_PLAN.md#сверка-7-декабря-2026-перед-публикацией-030).

### Ошибки: HTTP 200 не означает успех

MAX возвращает ошибку одним из двух способов, в зависимости от метода.

| Ответ сервера | Методы | В AioScam |
| --- | --- | --- |
| HTTP 200 и тело `{"success": false, "code": "not.found", "message": "..."}` | `POST` и `DELETE /subscriptions`; `POST /chats/{chatId}/members`; `DELETE /chats/{chatId}/members/me`; `DELETE /chats/{chatId}/pin`; `DELETE /chats/{chatId}/members`; `POST /chats/{chatId}/actions`; `PUT` и `DELETE /messages` | `ApiError`; при `code` `not.found` — `NotFoundError`, при `chat.denied` — `ForbiddenError` |
| HTTP 4xx и тело `{"code": "...", "message": "..."}` | остальные | исключение по HTTP-статусу: 401, 403, 404, 429, прочие — `ApiError` |

MAX просит различать ошибки по `code`, а не по тексту `message`: текст может меняться.
Поле `code` — строка вида `some.error` (в документации названы `not.found`, `chat.denied`,
`proto.payload`), может отсутствовать или быть `null`. В исключении это `exc.code`, полный
ответ — `exc.response`. При 5xx тело в этом формате не возвращается.

```python
from aioscam.exceptions import ApiError, ForbiddenError, NotFoundError

try:
    await bot.delete_message(message_id)
except NotFoundError:
    pass  # сообщение уже удалено
except ForbiddenError:
    await event.answer("Боту не хватает прав в этом чате")
except ApiError as exc:
    logger.warning("MAX отказал: code=%s", exc.code)
```

Для `add_chat_members()` отказ содержит `failed_user_ids` и `failed_user_details`
(`error_code` — `add.participant.privacy` или `add.participant.not.found`); при отказе
они находятся в `exc.response`.

### Остальное

| Что | Контракт | В AioScam |
| --- | --- | --- |
| `bot_added` (ноябрь) | поле `user` больше не возвращается | событие обрабатывается без отправителя |
| `User.name` | «устаревшее поле, скоро будет удалено» | имя собирается из `first_name` / `last_name` |
| `GET /messages` | в схеме `from` / `to` устарели, добавлены `before` / `after` | аргументы `before=`, `after=`; старые сохранены |
| `POST /messages/{messageId}/comments` | query `disable_link_preview` (схема, Go SDK v3) | `send_comment(..., disable_link_preview=True)` |
| `GET /subscriptions` | элемент — `{url, time, update_types}` | `Subscription.time`, `Subscription.update_types` |
| `video_type` у видео | из Go SDK v3 удалён; в документации и схеме его не было | `Video.video_type` — необязательное поле чтения |

Не подтверждено на живом боте: набор значений `code`; как `before` / `after` соотносятся
с `from` / `to`; ответ сервера на `DELETE /chats/{chatId}` и `GET /chats/{chatLink}`.
