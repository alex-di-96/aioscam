"""
live_checks.py — ручные проверки на настоящем клиенте MAX.

Автотесты проверяют, ЧТО бот отправляет. Как MAX это принимает и показывает,
видно только в клиенте. Этот модуль — набор команд `/check_*`: каждая делает
одно действие и пишет, на что смотреть. Результаты заносятся в чек-лист
приёмки релиза.

  /check           — список проверок
  /check_contact   — подпись контакта, отправленного кнопкой (Contact.verify)
  /check_markup    — как отображается разметка Markdown и HTML
  /check_notify    — сообщение с notify=False (без звука и уведомления)
  /check_callback  — всплывающее уведомление и автоответ на «забытую» кнопку
  /check_media     — приём видео/аудио и отправка его обратно (загрузка на сервер MAX)
  /check_members <user_id> — add_chat_members в групповом чате

ПОДКЛЮЧЕНИЕ
───────────
К демо-боту мини-приложения (тот же процесс и тот же токен):

    LIVE_CHECKS=1 python examples/webapp_bot.py

Отдельным ботом (нужен токен бота, который больше нигде не запущен — два
получателя событий с одним токеном отбирают события друг у друга):

    MAX_BOT_TOKEN=... python examples/live_checks.py

В своём боте:

    from live_checks import setup_live_checks
    setup_live_checks(dp)      # до подключения роутеров с «ловушками» всех сообщений

Личные данные (телефон, имя) в журнал не пишутся; телефон в ответе маскируется.
"""

import asyncio
import logging
import os
import time
from typing import Dict, Optional, Set

from aioscam import Bot, Command, Dispatcher, InputMediaBuffer, Router, UploadType
from aioscam.exceptions import ApiError, DownloadTooLargeError
from aioscam.middleware import CallbackAnswerMiddleware
from aioscam.types.attachment import Audio, Contact, Video
from aioscam.utils.formatting import TextFormat, escape_html
from aioscam.utils.keyboard import KeyboardBuilder

logger = logging.getLogger(__name__)

router = Router(name="live_checks")

# Сколько секунд после /check_media бот ждёт файл от этого пользователя.
MEDIA_WAIT_SECONDS = 300
# Больше этого бот не скачивает (защита диска и памяти тестового сервера).
MEDIA_MAX_BYTES = 30 * 1024 * 1024

# user_id -> момент, до которого бот ждёт от него видео/аудио
_media_waiting: Dict[int, float] = {}
# Ссылки на фоновые задачи: без них сборщик мусора может прервать задачу.
_background: Set[asyncio.Task] = set()


def _spawn(coro) -> None:
    task = asyncio.create_task(coro)
    _background.add(task)
    task.add_done_callback(_background.discard)


def _describe_error(exc: Exception) -> str:
    """Причина сбоя без тела ответа: класс, код и короткий текст."""
    parts = [type(exc).__name__]
    for name in ("status_code", "code"):
        value = getattr(exc, name, None)
        if value:
            parts.append(f"{name}={value}")
    text = str(exc).strip().splitlines()[0][:160] if str(exc).strip() else ""
    return " ".join(parts) + (f" — {text}" if text else "")


# ── /check ────────────────────────────────────────────────────────────────────

@router.message_created(Command("check"))
async def cmd_check(event):
    await event.answer(
        "Ручные проверки релиза. Каждая команда пишет, на что смотреть.\n\n"
        "/check_contact — подпись контакта\n"
        "/check_markup — отображение разметки\n"
        "/check_notify — сообщение без уведомления\n"
        "/check_callback — уведомление и автоответ на кнопку\n"
        "/check_media — видео/аудио туда и обратно\n"
        "/check_members <user_id> — добавление участника (в группе)",
        format="none",
    )


# ── LIVE-CONTACT ──────────────────────────────────────────────────────────────

@router.message_created(Command("check_contact"))
async def cmd_check_contact(event):
    builder = KeyboardBuilder()
    builder.request_contact("📱 Поделиться контактом")
    await event.answer(
        "LIVE-CONTACT. Нажмите кнопку ниже и подтвердите отправку своего контакта.\n"
        "Затем, для сравнения, прикрепите ЛЮБОЙ контакт через скрепку 📎 — "
        "он проверку пройти не должен.",
        keyboard=builder.build().to_dict(),
        format="none",
    )


def has_contact(event):
    """Фильтр-функция: сообщение с контактом; сам контакт передаётся обработчику."""
    message = getattr(event, "message", None)
    attachments = (message.attachments if message else None) or []
    contact = next((a for a in attachments if isinstance(a, Contact)), None)
    return {"contact": contact} if contact else False


@router.message_created(has_contact)
async def on_contact(event, contact):
    token = event.bot.token
    signed = bool(contact.contact_hash)
    signature_ok = contact.is_signed_by(token)
    own = contact.user_id is not None and str(contact.user_id) == str(event.user_id)
    verified = contact.verify(token, sender_id=event.user_id)
    phone = contact.phone or ""
    masked = f"{phone[:2]}…{phone[-2:]}" if len(phone) >= 6 else "скрыт"

    def yes(flag: bool) -> str:
        return "да" if flag else "НЕТ"

    await event.answer(
        "LIVE-CONTACT, результат:\n"
        f"• подпись MAX в контакте есть: {yes(signed)}\n"
        f"• подпись верна для токена этого бота: {yes(signature_ok)}\n"
        f"• контакт принадлежит отправителю: {yes(own)}\n"
        f"• итог Contact.verify(): {'✅ подтверждён' if verified else '⚠️ не подтверждён'}\n"
        f"• телефон: {masked}\n\n"
        "Ожидается: для кнопки «Поделиться контактом» — все «да» и ✅; "
        "для контакта через скрепку — ⚠️.",
        format="none",  # в ответе данные пользователя — без разметки
    )


# ── LIVE-MARKUP ───────────────────────────────────────────────────────────────

@router.message_created(Command("check_markup"))
async def cmd_check_markup(event):
    name = "вы"
    user_id = event.user_id
    markdown = "\n".join([
        "LIVE-MARKUP 1/2 (Markdown). Каждая строка должна выглядеть так, как подписана:",
        TextFormat.bold("жирный"),
        TextFormat.italic("курсив"),
        TextFormat.underline("подчёркнутый"),
        TextFormat.strikethrough("зачёркнутый"),
        TextFormat.highlight("выделенный"),
        TextFormat.code("моноширинный"),
        TextFormat.link("ссылка", "https://dev.max.ru"),
        TextFormat.mention(f"упоминание ({name})", user_id),
        TextFormat.heading("заголовок"),
        TextFormat.quote("цитата"),
    ])
    await event.answer(markdown, format="markdown")

    html = "\n".join([
        "LIVE-MARKUP 2/2 (HTML):",
        "<b>жирный</b>", "<i>курсив</i>", "<u>подчёркнутый</u>", "<s>зачёркнутый</s>",
        "<code>моноширинный</code>", '<a href="https://dev.max.ru">ссылка</a>',
        # Экранирование: ниже должен быть виден текст со знаками, а не жирное слово.
        "экранирование: " + escape_html("<b>не жирный</b> & 5 < 7"),
    ])
    await event.answer(html, format="html")
    await event.answer(
        "Запишите в чек-лист, какие строки отобразились НЕ так, как подписаны "
        "(видны служебные знаки ++ ^^ # > или теги).",
        format="none",
    )


# ── LIVE-NOTIFY ───────────────────────────────────────────────────────────────

async def _notify_sequence(bot: Bot, chat_id: Optional[int], user_id: Optional[int]) -> None:
    try:
        await asyncio.sleep(10)
        await bot.send_message(chat_id=chat_id, user_id=user_id, format="none",
                               text="LIVE-NOTIFY 1/2: обычное сообщение — уведомление ДОЛЖНО быть.")
        await asyncio.sleep(10)
        await bot.send_message(chat_id=chat_id, user_id=user_id, format="none", notify=False,
                               text="LIVE-NOTIFY 2/2: notify=False — уведомления быть НЕ должно.")
    except Exception as exc:  # фоновая задача: сообщаем в журнал, не роняем бота
        logger.warning("LIVE-NOTIFY failed: %s", _describe_error(exc))


@router.message_created(Command("check_notify"))
async def cmd_check_notify(event):
    await event.answer(
        "LIVE-NOTIFY. Сверните MAX (или перейдите в другой чат) на 30 секунд.\n"
        "Через 10 секунд придёт обычное сообщение, ещё через 10 — сообщение с notify=False.\n"
        "Запишите: было ли уведомление/звук на первое и на второе; на каком устройстве.",
        format="none",
    )
    # В фоне: обработчик не должен 20 секунд задерживать остальных пользователей.
    _spawn(_notify_sequence(event.bot, event.chat_id, event.user_id))


# ── LIVE-CALLBACK ─────────────────────────────────────────────────────────────

@router.message_created(Command("check_callback"))
async def cmd_check_callback(event):
    builder = KeyboardBuilder(inline=True)
    builder.callback("🔔 С уведомлением", "live:notify")
    builder.row()
    builder.callback("🤷 Без ответа", "live:silent")
    await event.answer(
        "LIVE-CALLBACK.\n"
        "1) «С уведомлением» — должно всплыть короткое уведомление с текстом.\n"
        "2) «Без ответа» — обработчик нарочно не отвечает; индикатор загрузки на "
        "кнопке должен исчезнуть сам (CallbackAnswerMiddleware).",
        keyboard=builder.build().to_dict(),
        format="none",
    )


def _live_callback(expected: str):
    def _filter(event) -> bool:
        return (getattr(event, "callback_data", None) or "") == expected
    return _filter


@router.callback_query(_live_callback("live:notify"))
async def on_live_notify(event):
    await event.answer_callback(notification="LIVE-CALLBACK: уведомление показано")


@router.callback_query(_live_callback("live:silent"))
async def on_live_silent(event):
    # Нарочно без ответа: нажатие закрывает CallbackAnswerMiddleware.
    logger.info("LIVE-CALLBACK: handler left the press unanswered on purpose")


# ── LIVE-MEDIA ────────────────────────────────────────────────────────────────

@router.message_created(Command("check_media"))
async def cmd_check_media(event):
    _media_waiting[event.user_id] = time.monotonic() + MEDIA_WAIT_SECONDS
    await event.answer(
        "LIVE-MEDIA. В течение 5 минут пришлите КОРОТКОЕ видео (до 30 МБ), затем — "
        "голосовое или аудио. Бот скачает файл и отправит его обратно.\n"
        "Ожидается: файл вернулся и воспроизводится. Именно эта отправка не работала "
        "в предыдущей сборке (ошибка «Upload response is not valid JSON»).",
        format="none",
    )


def has_awaited_media(event):
    """Видео или аудио от пользователя, который недавно вызвал /check_media."""
    deadline = _media_waiting.get(getattr(event, "user_id", None))
    if deadline is None:
        return False
    if time.monotonic() > deadline:
        _media_waiting.pop(event.user_id, None)
        return False
    message = getattr(event, "message", None)
    attachments = (message.attachments if message else None) or []
    media = next((a for a in attachments if isinstance(a, (Video, Audio))), None)
    return {"media": media} if media else False


@router.message_created(has_awaited_media)
async def on_media(event, media):
    is_video = isinstance(media, Video)
    kind = "видео" if is_video else "аудио"
    url = media.get_best_url() if is_video else media.get_url()
    token = media.get_token()
    if not url:
        await event.answer(f"LIVE-MEDIA: во вложении ({kind}) нет ссылки для скачивания.", format="none")
        return

    await event.answer(f"LIVE-MEDIA: получено {kind}, скачиваю и отправляю обратно…", format="none")
    started = time.monotonic()
    try:
        data = await event.bot.download_file_bytes(url, token or "", max_bytes=MEDIA_MAX_BYTES)
        if not data:
            await event.answer("LIVE-MEDIA: ⚠️ файл не скачался (пустой ответ).", format="none")
            return
        downloaded = time.monotonic() - started
        if is_video:
            buffer = InputMediaBuffer(data, "live-check.mp4", UploadType.VIDEO)
            await event.bot.send_video(chat_id=event.chat_id, user_id=event.user_id, video=buffer,
                                       caption="LIVE-MEDIA: видео отправлено обратно", format="none")
        else:
            buffer = InputMediaBuffer(data, "live-check.mp3", UploadType.AUDIO)
            await event.bot.send_audio(chat_id=event.chat_id, user_id=event.user_id, audio=buffer,
                                       caption="LIVE-MEDIA: аудио отправлено обратно", format="none")
    except DownloadTooLargeError:
        await event.answer(f"LIVE-MEDIA: файл больше {MEDIA_MAX_BYTES // (1024 * 1024)} МБ — "
                           "пришлите короче.", format="none")
        return
    except Exception as exc:
        logger.warning("LIVE-MEDIA failed: %s", _describe_error(exc))
        await event.answer(f"LIVE-MEDIA: ⚠️ сбой — {_describe_error(exc)}", format="none")
        return

    extra = f", video_type={media.video_type}" if is_video and media.video_type else ""
    await event.answer(
        f"LIVE-MEDIA: ✅ {kind} {len(data) // 1024} КБ{extra}; скачивание "
        f"{downloaded:.1f} с, всего {time.monotonic() - started:.1f} с.\n"
        "Проверьте, что присланный обратно файл воспроизводится.",
        format="none",
    )


# ── LIVE-MEMBERS ──────────────────────────────────────────────────────────────

@router.message_created(Command("check_members"))
async def cmd_check_members(event, command_args: str = ""):
    target = (command_args or "").strip()
    if not target.isdigit():
        await event.answer(
            "LIVE-MEMBERS. Выполняется в ГРУППОВОМ чате, где бот — администратор:\n"
            "/check_members <user_id> — id пользователя, которого можно добавить в этот чат.",
            format="none",
        )
        return
    try:
        result = await event.bot.add_chat_members(event.chat_id, [int(target)])
    except ApiError as exc:
        await event.answer(f"LIVE-MEMBERS: MAX отказал — {_describe_error(exc)}", format="none")
        return
    except Exception as exc:
        await event.answer(f"LIVE-MEMBERS: ⚠️ сбой — {_describe_error(exc)}", format="none")
        return
    await event.answer(
        f"LIVE-MEMBERS: MAX ответил успехом: {str(result)[:200]}\n"
        "Проверьте, появился ли пользователь в списке участников.",
        format="none",
    )


# ── Подключение ───────────────────────────────────────────────────────────────

def setup_live_checks(dp: Dispatcher) -> Router:
    """
    Подключить проверки к диспетчеру.

    Вызывать ДО подключения роутеров, которые ловят все сообщения подряд:
    роутеры опрашиваются в порядке подключения. Добавляет
    CallbackAnswerMiddleware — без него проверка «кнопка без ответа» бессмысленна;
    на обработчики, которые отвечают сами, он не влияет.
    """
    dp.add_middleware(CallbackAnswerMiddleware())
    dp.include_router(router)
    return router


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    if not os.environ.get("MAX_BOT_TOKEN"):
        raise RuntimeError("MAX_BOT_TOKEN is not set")
    bot = Bot()
    dp = Dispatcher()
    setup_live_checks(dp)
    try:
        await dp.start_polling(bot, handle_signals=True)
    finally:
        await bot.close()


if __name__ == "__main__":
    asyncio.run(main())
