# Сверка с командой MAX и план AioScam

## Сверка 10 ноября 2026 (релиз 0.3.0)

Источники те же — организация `max-messenger` и dev.max.ru; патчи и тексты страниц
прочитаны непосредственно. Журналы изменений MAX датированы месяцем, поэтому для части
правок документации известен только интервал «5 октября — 9 ноября».

| Источник | Проверенная вершина | Дата | Что нового |
|---|---|---|---|
| [Go SDK, v2](https://github.com/max-messenger/max-bot-api-client-go) | `7858c78efc62` (v2.4.10) | 2026-11-05 | `video_type` у вложения (v2.4.6); заголовки `X-Max-Client-*`; `markup` в теле сообщения; инструкция по CA |
| [TypeScript SDK](https://github.com/max-messenger/max-bot-api-client-ts) | `81af74c50f99` (1.1.0) | 2026-11-05 | те же заголовки `X-Max-Client-*`; контракт API не менялся |
| [OpenAPI](https://github.com/max-messenger/api-schema) | `1a4a502fab09` | 2026-09-18 | без изменений; расходится с документацией (`mark_seen`, `notification`) |
| [Python-репозиторий](https://github.com/max-messenger/max-botapi-python) | `4a286baa06d3` | 2025-07-30 | без изменений; нового официального Python SDK нет |
| [maxbot (Go-фреймворк MAX)](https://github.com/max-messenger/maxbot) | `06b71f88c49e` | 2026-11-06 | форматтер: смещения `markup` в UTF-16, канонический синтаксис разметки |
| [Журнал API](https://dev.max.ru/docs-api/changelog-api) | — | ноябрь 2026 | имя файла ≤ 200 символов; уточнён `notify` |
| [Журнал платформы](https://dev.max.ru/docs/changelog-platform/) | — | октябрь 2026 | Bridge `PermissionsManager` (камера, микрофон) |

Новые репозитории организации после 19 октября: `max-front-app` (шаблон мини-приложения),
`stg`, `stg-lite` (Go-шаблоны сервисов) — к контракту Bot API не относятся.

| Изменение MAX | Состояние в AioScam 0.3.0 |
|---|---|
| Имя загружаемого файла ≤ 200 символов | Обрезается с сохранением расширения до отправки |
| `notify`: действие зависит от платформы, в каналах не отключается | Параметр `notify=` у `send_message` / `edit_message`, описание в докстринге |
| `POST /chats/{chatId}/members` — «ограничен», уведомление об удалении снято | `add_chat_members()` снова отправляет запрос (1–100 ID) |
| `video_type` (`video` / `video_message`) | `Video.video_type`, `Video.is_video_message`; в запросах не отправляется |
| Смещения `markup` в единицах UTF-16 (по коду `maxbot`) | `MessageEntity.extract()`; поля `user_link`, `user_id`; `MarkupType` |
| Подпись контакта `request_contact` | `Contact.verify()` — реализовано по документации |
| Повторный `bot_started` при входе по диплинку в активный диалог | Описано в `create_deep_link()`; длина payload проверяется |
| Bridge `PermissionsManager` | `bridge.permissions` в `examples/webapp/max-bridge.js` |
| Заголовки `X-Max-Client-Name/Version/Runtime` в официальных SDK | Не отправляются: требований к сторонним клиентам MAX не публиковал; вопрос открыт |

Сопутствующие находки ревью (не перенос коммитов MAX): загрузка видео и аудио падала на
ответе `<retval>1</retval>`; `Underline` и `Mention` выдавали синтаксис, не совпадающий с
официальной таблицей разметки. Обе исправлены, подробности — в [ROADMAP](../ROADMAP.md).

Не проверено на живом боте: подпись контакта, фактическое ограничение
`POST /chats/{chatId}/members`, поведение `notify=False`, отображение `notification`
из `POST /answers`. Полный справочник: [MAX_API_REFERENCE.md](MAX_API_REFERENCE.md#сверка-10-ноября-2026).

---

## Сверка 19 октября 2026


Дата: 2026-10-19. Источники — официальная организация `max-messenger`,
действующая документация MAX и Timeweb. Сторонний `love-apples/maxapi`
не использовался как источник актуальных изменений платформы.

## Проверенные версии

Списки коммитов получены непосредственно через GitHub API; для перечисленных
изменений прочитаны сами патчи. GitHub HTML истории местами возвращал старую
закэшированную страницу, поэтому дата последнего коммита взята из API.

| Источник | Проверенная вершина | Дата |
|---|---|---|
| [MAX Go SDK, v2](https://github.com/max-messenger/max-bot-api-client-go) | `f32c28a245b0` | 2026-10-16 |
| [MAX TypeScript SDK, main](https://github.com/max-messenger/max-bot-api-client-ts) | `adcc479203ac` | 2026-10-08 |
| [OpenAPI](https://github.com/max-messenger/api-schema) | `1a4a502fab09` | 2026-09-18 |
| [Python-репозиторий в организации MAX](https://github.com/max-messenger/max-botapi-python) | `4a286baa06d3` | 2025-07-30 |

Python-репозиторий MAX не обновлялся с июля 2025 года, поэтому для актуальных
контрактов используются [changelog MAX](https://dev.max.ru/docs-api/changelog-api),
официальная [схема](https://github.com/max-messenger/api-schema/blob/1a4a502fab09/schema.yaml)
и свежие Go/TS-коммиты. Наличие метода в схеме не отменяет более позднего
ограничения, опубликованного в changelog.

## Изменения, полезные нашему варианту

| Коммит MAX | Суть | Состояние в AioScam |
|---|---|---|
| [Go f32c28a](https://github.com/max-messenger/max-bot-api-client-go/commit/f32c28a245b0) | Не переставлять `from`/`to`: у API обратная временная семантика | Уже правильно; добавлена регрессия с `from > to` |
| [Go 42994d7](https://github.com/max-messenger/max-bot-api-client-go/commit/42994d7667b7) | Длительность вложения | Поля уже читались, но терялись при вложенной сериализации; исправлено через SerializeAsAny, проверены audio/video |
| [Go 13264f8](https://github.com/max-messenger/max-bot-api-client-go/commit/13264f872c74) | Callback payload берётся из callback | Наш callback_data уже корректен; добавлен тест конкурирующего top-level payload и автора клика |
| [Go b3b7025](https://github.com/max-messenger/max-bot-api-client-go/commit/b3b7025d53ee) | Description при редактировании чата | Уже реализовано в локальном edit_chat; повторно не переносилось |
| [TS 599cfc5](https://github.com/max-messenger/max-bot-api-client-ts/commit/599cfc55434e), [c948432](https://github.com/max-messenger/max-bot-api-client-ts/commit/c948432f98b6) | Неполные message_created, body/text null | Core уже устойчив; добавлены тесты. Исправлен наш WebApp catch-all и получение user_id у типизированного sender |
| [TS 23bc990](https://github.com/max-messenger/max-bot-api-client-ts/commit/23bc9907d32e) | Дождаться next(), вызванного без await, сохранить перехват ошибок | Добавлен отслеживаемый awaitable; тесты порядка выполнения, ошибок, двойного next, create_task и отмены |
| [TS 18e1ca2](https://github.com/max-messenger/max-bot-api-client-ts/commit/18e1ca2803ee) | Удаление GET /chats | Уже есть RemovedMethodError и ChatRegistry без bootstrap через удалённый endpoint |
| [Changelog, октябрь](https://dev.max.ru/docs-api/changelog-api) | bot_admin_permissions_changed только через webhook | Тип, router и registry уже были; добавлены сквозной тест и локальный запрет этого типа в polling |

Дополнительно исправлен реально неработавший параметр `Command(prefixes=...)`:
парсер учитывает заданные префиксы и границу имени команды. `/ai-reset` не
становится платным вызовом `/ai`. Это наша сопутствующая находка, не заявлена
как прямой перенос конкретного коммита MAX.

## Что сделано в AioScam

1. Добавлен опциональный `aioscam.ai.OpenAIChat` поверх AsyncOpenAI: явные
   провайдер/ключ/модель, endpoint Gateway, лимиты, тайм-аут, типизированные ошибки,
   закрытие клиента, отсутствие неявных повторов и переключения провайдера.
2. Добавлен `ChatAssistant`: разделение по bot/chat/user, ограниченная RAM-история,
   последовательные запросы одного диалога, bounded queue, сброс и LRU.
3. Добавлен `create_ai_router`: `/ai`, `/ai_reset`, кнопки проверки/сброса,
   необязательный список доступа, plain text и разбиение длинного ответа.
   Доступ по умолчанию открыт всем пользователям бота; идентификаторов в коде нет,
   список задаёт владелец бота через конфигурацию.
4. Добавлен отдельный `examples/ai_bot.py`; WebApp-демо подключает тот же роутер
   только с `AI_ENABLED=1`. Проверяется реальное подключение примера и cleanup.
5. Добавлены HTTP-контрактные, concurrency/cancellation и dispatcher-тесты;
   opt-in live-тест Gateway подготовлен отдельно.
6. Добавлен сквозной offline-сценарий с настоящими локальными HTTP-серверами
   и полным запуском AI-примера через polling.
   Проверяются команды/клики, контекст/reset, HTTP-ошибки, восстановление, отмена,
   busy reset и закрытие обоих клиентов; внешние соединения запрещены socket guard.

Настройка и точные команды: [AI Gateway](AI_GATEWAY.md).

При проверке на живом боте 2026-10-22 обнаружено дополнительное ограничение: старый
`PATCH /me` для обновления описания возвращает 404. С 25 октября запись профиля
и автобрендинг оставлены заглушками и сняты с описания возможностей; адаптер
кабинета в текущий план не входит.
[Совместимость старых вызовов](MAX_PROFILE_COMPATIBILITY.md).

Проверка кода на момент этой сверки: **928 passed, 6 skipped** на Python 3.12.3
(полный offline-прогон; шесть пропусков — опциональный Pillow; платный live-тест
Gateway исключён через `--ignore=tests/live`). Цифры релиза 0.3.0, включая прогон
на Python 3.9, — в [ROADMAP](../ROADMAP.md).

## Этапы после сверки

### 1. Живой тест Gateway — выполнен 2026-10-19

Модель `openai/gpt-6-luna`: 1 passed за 15.50s, три генерации по 64 токена
с `max_completion_tokens`, контекст 7 → 14 и сброс истории. Условия теста:

- Отдельный ключ Gateway и ID модели из кабинета Timeweb.
- `models.list` и не больше трёх коротких генераций с лимитом 64 токена.
- Модель не меняется автоматически; ошибка не обходится скрытым повторным
  платным запросом.
- Критерий: непустой текст, доступная модель, сохранение тестового контекста,
  успешный сброс; без сообщений пользователям MAX.

### 2. Проверка через MAX — вручную на тестовом боте

- Вызвать `/ai`, нажать «Проверить AI», задать вопрос с контекстом, нажать сброс
  и проверить новый разговор.
- Чужой пользователь, ошибка провайдера и длинный ответ проверяются mocked-тестами;
  ключ не тратится на искусственное исчерпание квоты.
- Два polling-процесса с одним токеном не запускаются.
- Критерий: callback не зависает, ответ приходит тому же пользователю и чату,
  история изолирована, сброс работает, команды WebApp-примера сохраняются.

### 3. Доработки следующих итераций

- Streaming/Responses/tools — отдельные адаптеры с фикстурами реальных форматов
  выбранных моделей; текущий текстовый MVP не обещает их поддержку.
- Постоянная история AI с TTL — сделано в 0.3.0 (`SQLiteHistoryStore`,
  см. [AI Gateway](AI_GATEWAY.md#постоянная-история)). Постоянное хранилище FSM
  остаётся открытым пунктом.
- Надёжная очередь webhook с дедупликацией и проверкой восстановления после сбоя.
- Отдельный лимит отправки на получателя; проверить итоговый порядок исходящих
  сообщений при параллельных запросах и ограничении частоты MAX.
