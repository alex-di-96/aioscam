"""
Every example in examples/ is started through its own entry point against a
loopback MAX API (tests/fake_max_api.py) and driven the way a person would:
commands, button presses, FSM steps. The fake API checks each request against
the documented contract; any connection outside loopback fails the test.

ai_bot.py is run the same way by tests/test_ai_end_to_end.py; the HTTP side of
webapp_bot.py by tests/test_webapp_demo_delivery.py; every /check_* command of
live_checks.py by tests/test_live_checks.py.
"""

import asyncio
import contextlib
import hashlib
import hmac
import os
import re
import runpy
import signal
import socket
import sys
from types import SimpleNamespace

import aiohttp
import pytest

import aioscam.config
from tests.fake_max_api import (
    BOT_ID, BOT_USERNAME, DIALOG_ID, EXAMPLES_DIR, GROUP_ID, TOKEN, USER_ID,
    Chat, FastSleep, forbid_external_network, load_example, logging_untouched,
    record_handler_errors, registered_commands, running, start_fake_max_api,
)

POLLING_EXAMPLES = [
    "callback_bot", "deep_link_bot", "deep_link_test_bot", "demo_bot", "echo_bot", "fsm_bot", "i18n_bot",
    "keyboard_bot", "keyboard_format_test_bot", "live_checks", "media_bot", "methods_bot", "middleware_bot",
    "poll_bot", "rate_limited_bot", "registry_bot", "router_bot",
]
OTHER_EXAMPLES = ["ai_bot", "run_bot", "webapp_bot", "webhook_bot"]

FRIEND = {"user_id": 8002, "chat_id": 55002, "first_name": "Пётр", "last_name": "Орлов"}


@pytest.fixture
async def offline(monkeypatch, tmp_path):
    forbid_external_network(monkeypatch)
    # Default databases (.aioscam/bot.db) and downloads are created relative to the working directory.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(aioscam.config, "_config", None)
    errors = record_handler_errors(monkeypatch)
    api = await start_fake_max_api()
    try:
        yield SimpleNamespace(api=api, monkeypatch=monkeypatch, errors=errors, tmp_path=tmp_path)
    finally:
        await api.server.close()
    assert errors == []
    assert api.violations == []


def _keep_files_out_of_the_repository(module, tmp_path, monkeypatch):
    if hasattr(module, "DOWNLOAD_DIR"):
        monkeypatch.setattr(module, "DOWNLOAD_DIR", tmp_path / "downloads")
    if hasattr(module, "DB_PATH"):
        monkeypatch.setattr(module, "DB_PATH", tmp_path / "demo_bot.db")
        monkeypatch.setattr(module, "DB_URL", f"sqlite+aiosqlite:///{tmp_path / 'demo_bot.db'}")


@contextlib.asynccontextmanager
async def launched(name, offline, **who):
    """Run examples/<name>.py through its main(); yields the module, the fake API and a Chat."""
    with logging_untouched():
        module = load_example(name, offline.monkeypatch)
        _keep_files_out_of_the_repository(module, offline.tmp_path, offline.monkeypatch)
        offline.monkeypatch.setattr(module, "asyncio", FastSleep(), raising=False)
        async with running(offline.api, module, offline.monkeypatch, offline.errors) as run:
            yield SimpleNamespace(module=module, api=offline.api, dp=run.dispatchers[0],
                                  chat=Chat(offline.api, offline.errors, **who))


def texts(messages):
    return [message.get("text") or "" for message in messages]


def test_every_example_has_a_test():
    on_disk = sorted(path.stem for path in EXAMPLES_DIR.glob("*.py"))
    assert on_disk == sorted(POLLING_EXAMPLES + OTHER_EXAMPLES)


# ── every polling example: start-up, every command, events without a user ─────

@pytest.mark.parametrize("name", POLLING_EXAMPLES)
async def test_every_command_of_the_example_answers(name, offline):
    async with launched(name, offline) as bot:
        commands = registered_commands(bot.dp)
        announced = [command["name"] for command in bot.api.commands or []]
        assert set(announced) <= set(commands), "the command menu offers a command nobody handles"

        for command in commands:
            if "cancel" in commands:
                await bot.chat.say("/cancel")  # leave the FSM dialog the previous command opened
            replies = await bot.chat.say("/" + command)
            assert replies and all(reply.get("text") or reply.get("attachments") for reply in replies), command

        # Since November 2026 bot_added carries no user; a message may have no text at all.
        await bot.chat.event(bot.api.bot_started())
        await bot.chat.event(bot.api.bot_added())
        await bot.chat.event(bot.api.bot_added(chat_id=-88001, is_channel=True))
        for text in ("", None):
            update = bot.api.user_message("x", attachments=[{"type": "location", "latitude": 55.7, "longitude": 37.6}])
            update["message"]["body"]["text"] = text
            await bot.chat.event(update)
        await bot.chat.say("просто текст")
        await asyncio.gather(*getattr(bot.module, "_background", ()))


# ── scenarios ────────────────────────────────────────────────────────────────

async def test_echo_bot_shows_typing_and_repeats_the_text(offline):
    async with launched("echo_bot", offline) as bot:
        mark = len(bot.api.calls)
        assert texts(await bot.chat.say("добрый день")) == ["🔁 добрый день"]
        assert [call[:2] for call in bot.api.calls[mark:]] == [
            ("POST", f"/chats/{DIALOG_ID}/actions"), ("POST", "/messages"),
        ]
        assert bot.api.calls[mark][3] == {"action": "typing_on"}
        assert texts(await bot.chat.say("Привет!")) == ["👋 Привет! Как дела?"]


async def test_callback_bot_answers_every_press(offline):
    async with launched("callback_bot", offline) as bot:
        await bot.chat.say("/start")
        expected = {
            "cb:message": {"message": {"text": "ℹ️ Это текстовый ответ на callback."}},
            "cb:notify": {"message": {"text": "🔔 Сообщение в чате."}, "notification": "Это всплывающий попап!"},
        }
        for payload in ("cb:message", "cb:notify", "cb:close", "cb:forgot"):
            answered = len(bot.api.answers)
            await bot.chat.press(payload)
            # cb:forgot is not answered by the handler: CallbackAnswerMiddleware closes the press.
            assert len(bot.api.answers) == answered + 1, payload
            if payload in expected:
                assert bot.api.answers[-1][1] == expected[payload]


async def test_deep_link_bot_recognises_the_inviter_on_first_and_repeated_visits(offline):
    async with launched("deep_link_bot", offline) as bot:
        first = texts(await bot.chat.event(bot.api.bot_started("ref_42")))
        again = texts(await bot.chat.say("/start ref_42"))
        assert "**42**" in first[0] and "**42**" in again[0]

        await bot.chat.event(bot.api.bot_started())
        (invite,) = texts(await bot.chat.press("get_invite_link"))
        assert f"https://max.ru/{BOT_USERNAME}?start=ref_{USER_ID}" in invite
        (group,) = texts(await bot.chat.say("/group"))
        assert "add_to_group=123456789" in group and "bot_added payload не содержит" in group


async def test_deep_link_test_bot_reports_the_payload(offline):
    async with launched("deep_link_test_bot", offline) as bot:
        assert texts(await bot.chat.event(bot.api.bot_started("ref_42"))) == ["Deep link received: ref_42"]
        (hello,) = texts(await bot.chat.event(bot.api.bot_started()))
        assert f"https://max.ru/{BOT_USERNAME}?start=test123" in hello


async def test_fsm_bot_registration_with_guard_hint_and_cancel(offline):
    async with launched("fsm_bot", offline) as bot:
        say = bot.chat.say
        await say("/register")
        (blocked,) = texts(await say("/status"))
        assert "Сейчас бот ждёт: ваше имя" in blocked
        await say("Анна")
        assert "введите число" in texts(await say("abc"))[0]
        await say("30")
        assert "Некорректный email" in texts(await say("bad"))[0]
        (done,) = texts(await say("a@b.ru"))
        assert "Регистрация завершена" in done and "Анна" in done and "30" in done and "a@b.ru" in done
        assert "`нет`" in texts(await say("/status"))[0]

        await say("/register")
        assert "отменена" in texts(await say("/cancel"))[0]
        assert "Нет активной регистрации" in texts(await say("/cancel"))[0]


async def test_i18n_bot_keeps_the_chosen_language_for_that_user_only(offline):
    async with launched("i18n_bot", offline, locale="ru") as bot:
        assert "Привет" in texts(await bot.chat.say("/start"))[0]
        await bot.chat.say("/lang")
        await bot.chat.press("lang:en")
        assert bot.api.answers[-1][1] == {"message": {"text": "🌐 Language changed to English"}}
        assert "Hello" in texts(await bot.chat.say("/start"))[0]
        assert texts(await bot.chat.say("hi")) == ["🔁 hi"]
        assert "Привет" in texts(await bot.chat.say("/start", **FRIEND))[0]


async def test_keyboard_bot_hides_the_keyboard_and_offers_request_buttons(offline):
    async with launched("keyboard_bot", offline) as bot:
        await bot.chat.say("/hide")
        message = bot.api.bot_messages()[-1]
        text = message["text"]
        await bot.chat.press("do_hide")
        assert bot.api.keyboard(message["mid"]) == [] and message["text"] == text

        await bot.chat.say("/types")
        rows = bot.api.keyboard(bot.api.bot_messages()[-1]["mid"])
        assert [[button["type"] for button in row] for row in rows] == [
            ["link"], ["request_contact"], ["request_geo_location"],
        ]

        await bot.chat.say("/menu")
        await bot.chat.press("orders")
        assert bot.api.answers[-1][1] == {"message": {"text": "📦 Нет заказов"}}


async def test_keyboard_format_test_bot_sends_html_then_markdown(offline):
    async with launched("keyboard_format_test_bot", offline) as bot:
        sent = await bot.chat.say("/start")
        assert [message.get("format") for message in sent[:2]] == ["html", "markdown"]
        (long_button,) = sent[0]["attachments"][0]["payload"]["buttons"][0]
        assert 100 < len(long_button["text"]) <= 128


async def test_media_bot_uploads_each_type_and_downloads_what_it_receives(offline):
    files = {}
    for filename in ("pic.png", "clip.mp4", "song.mp3", "report.pdf"):
        files[filename] = offline.tmp_path / filename
        files[filename].write_bytes(b"offline " + filename.encode())

    async with launched("media_bot", offline) as bot:
        for command, filename, kind in (("/photo", "pic.png", "image"), ("/video", "clip.mp4", "video"),
                                        ("/audio", "song.mp3", "audio"), ("/doc", "report.pdf", "file"),
                                        ("/media", "clip.mp4", "video")):
            sent = await bot.chat.say(f"{command} {files[filename]}")
            assert not any("Ошибка" in text for text in texts(sent)), texts(sent)
            (attachment,) = sent[-1]["attachments"]
            assert attachment["type"] == kind
            upload = [issued for issued in bot.api.upload_tokens.values() if issued["type"] == kind][-1]
            assert (upload["filename"], upload["content"]) == (filename, files[filename].read_bytes())

        bot.api.files["incoming.jpg"] = b"JPEG bytes from MAX"
        received = {"type": "image", "payload": {"url": bot.api.file_url("incoming.jpg"), "token": "attachment-token"}}
        report = texts(await bot.chat.say("", attachments=[received]))
        assert "Скачано" in report[-1] and "19 B" in report[-1]
        assert (bot.module.DOWNLOAD_DIR / "download_image.jpg").read_bytes() == b"JPEG bytes from MAX"

        sticker = {"type": "sticker", "payload": {"code": "abc123", "url": "https://example.invalid/s"}}
        assert "`abc123`" in texts(await bot.chat.say("", attachments=[sticker]))[0]


async def test_media_bot_sends_an_image_built_in_memory(offline):
    pytest.importorskip("PIL")
    async with launched("media_bot", offline) as bot:
        sent = await bot.chat.say("/buffer_demo")
        assert sent[-1]["attachments"][0]["type"] == "image"
        assert [issued["filename"] for issued in bot.api.upload_tokens.values()] == ["green_square.png"]


async def test_methods_bot_runs_method_objects(offline):
    async with launched("methods_bot", offline) as bot:
        (me,) = texts(await bot.chat.say("/me"))
        assert f"ID: {BOT_ID}" in me and BOT_USERNAME in me
        sent = texts(await bot.chat.say("/send"))
        assert "SendMessage()" in sent[0] and "Path: /messages" in sent[1]
        await bot.chat.say("/updates")
        assert bot.api.requests("GET", "/updates")[-1][2] == {"limit": "1", "timeout": "1"}


async def test_middleware_bot_turns_a_handler_error_into_a_reply(offline):
    async with launched("middleware_bot", offline) as bot:
        (reply,) = texts(await bot.chat.say("/error"))
        assert "RuntimeError" in reply and "намеренная тестовая ошибка" in reply
        assert texts(await bot.chat.say("/slow")) == ["⏳ Готово! Это заняло 2 секунды."]


async def test_poll_bot_counts_votes_and_closes_the_poll(offline):
    async with launched("poll_bot", offline) as bot:
        await bot.chat.say("/poll Любимый язык? | Python | Go")
        poll = bot.api.bot_messages()[-1]
        first, second, close = bot.api.button_payloads(poll["mid"])
        await bot.chat.press(first)
        assert bot.api.answers[-1][1] == {"notification": "Голос учтён"}
        assert "100% (1) Python" in poll["text"]
        await bot.chat.press(second, user_id=FRIEND["user_id"], first_name="Пётр")
        assert "50% (1) Python" in poll["text"] and "50% (1) Go" in poll["text"]
        await bot.chat.press(close)
        assert "Опрос завершён" in poll["text"] and bot.api.keyboard(poll["mid"]) == []

        await bot.chat.say("/quiz")
        quiz = bot.api.bot_messages()[-1]
        await bot.chat.press(bot.api.button_payloads(quiz["mid"])[0])
        assert "Правильный ответ: platform-api2.max.ru" in bot.api.answers[-1][1]["notification"]
        assert "Ответили: 1" in quiz["text"]


async def test_rate_limited_bot_delivers_the_burst_in_order(offline):
    async with launched("rate_limited_bot", offline) as bot:
        sent = texts(await bot.chat.say("/burst"))
        assert sent[1:11] == [f"📨 Сообщение {number}/10" for number in range(1, 11)]
        assert len(sent) == 12


async def test_registry_bot_learns_chats_from_events_and_reconciles_them(offline):
    async with launched("registry_bot", offline) as bot:
        bot.api.chats[DIALOG_ID] = {"chat_id": DIALOG_ID, "type": "dialog", "status": "active"}
        bot.api.chats[GROUP_ID] = {"chat_id": GROUP_ID, "type": "chat", "status": "active", "title": "Команда",
                                   "participants_count": 3}
        await bot.chat.say("/start")
        await bot.chat.event(bot.api.bot_added())
        (known,) = texts(await bot.chat.say("/chats"))
        assert "Известно чатов: 2" in known and f"id {GROUP_ID} (chat)" in known

        mark = len(bot.api.calls)
        (report,) = texts(await bot.chat.say("/sync"))
        assert "проверено: 2 · обновлено: 2 · удалено: 0" in report and "bootstrap" not in report
        # Reconciliation looks up known chats one by one; the removed GET /chats is never called.
        assert [call[:2] for call in bot.api.calls[mark:-1]] == [
            ("GET", f"/chats/{DIALOG_ID}"), ("GET", f"/chats/{GROUP_ID}"), ("GET", f"/chats/{GROUP_ID}/members/me"),
        ]
        assert "👥 Команда (chat) · бот админ" in texts(await bot.chat.say("/chats"))[0]

        await bot.chat.event({"update_type": "bot_removed", "timestamp": 1, "chat_id": GROUP_ID, "is_channel": False,
                              "user": {"user_id": 5, "first_name": "Админ"}})
        assert "Известно чатов: 1" in texts(await bot.chat.say("/chats"))[0]


async def test_router_bot_routes_by_router_order_and_text_filters(offline):
    async with launched("router_bot", offline) as bot:
        expected = {
            "/admin": "👑 Админ панель", "/stats": "👑 Админ панель", "!deploy": "⚙️ Выполняю: !deploy",
            "нужна помощь": "💡 Для помощи используйте /help", "help me": "💡 Для помощи используйте /help",
            "/help": "📖 Справка", "Привет!": "👋 Привет! Как дела?",
        }
        for text, reply in expected.items():
            (answer,) = texts(await bot.chat.say(text))
            assert answer.startswith(reply), text
        assert await bot.chat.say("ничего из перечисленного") == []


# ── demo_bot ─────────────────────────────────────────────────────────────────

async def test_demo_bot_menu_buttons_lead_somewhere(offline):
    async with launched("demo_bot", offline) as bot:
        await bot.chat.say("/start")
        menu = bot.api.button_payloads(bot.api.bot_messages()[-1]["mid"])
        assert menu == ["action:register", "action:quiz", "action:feedback", "action:stats", "action:image",
                        "action:invite", "action:settings", "action:help"]
        for payload in menu:
            await bot.chat.say("/cancel")
            await bot.chat.say("/start")
            mark, answered = len(bot.api.calls), len(bot.api.answers)
            await bot.chat.press(payload)
            assert len(bot.api.answers) == answered + 1, payload
            changed = [call for call in bot.api.calls[mark:] if call[:2] in (("POST", "/messages"), ("PUT", "/messages"))]
            assert changed, f"{payload} neither sent nor edited a message"


async def test_demo_bot_quiz_is_played_with_buttons(offline):
    async with launched("demo_bot", offline) as bot:
        await bot.chat.say("/start")
        menu = bot.api.bot_messages()[-1]
        await bot.chat.press("action:quiz")
        for answer in ("quiz:1:B", "quiz:2:C", "quiz:3:C"):
            assert answer in bot.api.button_payloads(menu["mid"])
            # The quiz runs inside an FSM state; the state guard must let its buttons through.
            assert await bot.chat.press(answer) == []
        assert "Ваш счет: **3/3**" in menu["text"]
        assert bot.api.button_payloads(menu["mid"]) == ["action:start_menu"]
        assert "Добро пожаловать" in texts(await bot.chat.press("action:start_menu"))[0]


async def test_demo_bot_quiz_and_feedback_by_text(offline):
    async with launched("demo_bot", offline) as bot:
        await bot.chat.say("/quiz")
        for answer in ("B", "C", "A"):
            (reply,) = texts(await bot.chat.say(answer))
        assert "2/3" in reply

        await bot.chat.say("/start")
        menu = bot.api.bot_messages()[-1]
        await bot.chat.press("action:feedback")
        assert texts(await bot.chat.press("feedback:5")) == ["✍️ Опишите, что вам понравилось / не понравилось:"]
        assert "5/5" in menu["text"]
        (thanks,) = texts(await bot.chat.say("Всё отлично"))
        assert "Спасибо, Иван Петров" in thanks and "**5/5**" in thanks
        # Outside a dialog plain text reaches the catch-all handler, which must stay silent.
        assert await bot.chat.say("Всё отлично") == []


async def test_demo_bot_registration_ends_only_with_a_contact_signed_for_this_bot(offline):
    vcf = "BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Иван Петров\r\nTEL;TYPE=cell:79990001122\r\nEND:VCARD"

    def contact(signature=None):
        payload = {"vcf_info": vcf, "max_info": {"user_id": USER_ID, "first_name": "Иван"}}
        if signature:
            payload["hash"] = signature
        return [{"type": "contact", "payload": payload}]

    async with launched("demo_bot", offline) as bot:
        for step in ("/register", "Анна", "30", "a@b.ru"):
            sent = await bot.chat.say(step)
        (button,) = sent[-1]["attachments"][0]["payload"]["buttons"][0]
        assert button["type"] == "request_contact"

        (refused,) = texts(await bot.chat.say("", attachments=contact()))  # attached by hand: no signature
        assert "не подтверждён" in refused
        signature = hmac.new(TOKEN.encode(), vcf.encode(), hashlib.sha256).hexdigest()
        (done,) = await bot.chat.say("", attachments=contact(signature))
        assert "Регистрация завершена" in done["text"] and "Анна" in done["text"] and "a@b.ru" in done["text"]
        assert "79…22" in done["text"] and "79990001122" not in done["text"]
        assert "format" not in done  # user data is sent without markup
        assert "Справка" in texts(await bot.chat.say("/help"))[0]  # the dialog is over


async def test_demo_bot_invite_link_brings_a_friend_and_tells_the_inviter(offline):
    async with launched("demo_bot", offline) as bot:
        await bot.chat.say("/start")
        (invite,) = texts(await bot.chat.press("action:invite"))
        payload = re.search(rf"https://max\.ru/{BOT_USERNAME}\?start=([\w-]+)", invite).group(1)
        assert str(USER_ID) not in payload and str(DIALOG_ID) not in payload

        friend = {key: FRIEND[key] for key in ("user_id", "chat_id", "first_name", "last_name")}
        sent = await bot.chat.event(bot.api.bot_started(payload, **friend))
        welcome = [message for message in sent if message["_query"].get("chat_id") == str(FRIEND["chat_id"])]
        notice = [message for message in sent if message["_query"] == {"chat_id": str(DIALOG_ID)}]
        assert welcome and "Иван Петров" in welcome[0]["text"]
        assert len(notice) == 1 and "Пётр Орлов" in notice[0]["text"]


async def test_demo_bot_processes_a_photo_and_sends_it_back(offline):
    image = pytest.importorskip("PIL.Image")
    import io

    source = io.BytesIO()
    image.new("RGB", (40, 30), color=(200, 0, 0)).save(source, format="JPEG")

    async with launched("demo_bot", offline) as bot:
        await bot.chat.say("/start")
        (ask,) = texts(await bot.chat.press("action:image"))
        assert "Пришлите изображение" in ask
        assert "Жду **изображение**" in texts(await bot.chat.say("это текст, а не фото"))[0]

        bot.api.files["photo.jpg"] = source.getvalue()
        photo = {"type": "image", "payload": {"url": bot.api.file_url("photo.jpg"), "token": "attachment-token"}}
        sent = await bot.chat.say("", attachments=[photo])
        kinds = sorted(attachment["type"] for attachment in sent[-1]["attachments"])
        assert kinds == ["image", "inline_keyboard"]
        (upload,) = bot.api.upload_tokens.values()
        assert image.open(io.BytesIO(upload["content"])).size == (800, 600)
        assert "Справка" in texts(await bot.chat.say("/help"))[0]  # the dialog is over


async def test_demo_bot_remembers_users_in_its_database(offline):
    pytest.importorskip("sqlalchemy")
    pytest.importorskip("aiosqlite")
    import sqlite3

    async with launched("demo_bot", offline) as bot:
        # The demo records a user when the dialog is opened (bot_started), not on a later /start.
        await bot.chat.event(bot.api.bot_started())
        await bot.chat.event(bot.api.bot_started(**FRIEND))
        await bot.chat.say("/start")
        await bot.chat.press("action:settings")
        await bot.chat.press("lang:en")
        database = bot.module.DB_PATH
    assert database.parent == offline.tmp_path
    with contextlib.closing(sqlite3.connect(database)) as connection:
        (table,) = [name for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        rows = connection.execute(f"SELECT user_id, first_name, locale FROM {table} ORDER BY user_id").fetchall()
    assert rows == [(USER_ID, "Иван", "en"), (FRIEND["user_id"], "Пётр", "ru")]


async def test_demo_bot_deletes_its_own_message(offline):
    async with launched("demo_bot", offline) as bot:
        sent = texts(await bot.chat.say("/delete"))
        assert sent[-1] == "✅ Сообщение удалено!"
        doomed = [mid for mid, message in bot.api.messages.items() if "будет удалено" in message["text"]]
        assert doomed and set(doomed) <= set(bot.api.deleted)


def test_run_bot_passes_the_environment_mode_to_the_demo(monkeypatch, tmp_path):
    seen = {}

    async def demo_main():
        seen["mode"] = os.environ.get("AIOSCAM_ENV")

    monkeypatch.setenv("AIOSCAM_ENV", "prod")
    monkeypatch.setattr(sys, "argv", ["run_bot.py", "--env", "debug"])
    with logging_untouched():
        demo_bot = load_example("demo_bot", monkeypatch)  # dummy token, no .env
        monkeypatch.setitem(sys.modules, "demo_bot", demo_bot)  # what run_bot.py imports
        monkeypatch.setattr(demo_bot, "main", demo_main)
        monkeypatch.setattr(demo_bot, "PID_FILE", str(tmp_path / "demo.pid"))
        runpy.run_path(str(EXAMPLES_DIR / "run_bot.py"), run_name="__main__")
    assert seen == {"mode": "debug"}
    assert not (tmp_path / "demo.pid").exists()


# ── examples that are not plain polling bots ─────────────────────────────────

def _free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


async def test_webapp_bot_serves_http_and_answers_chat_commands(offline):
    port = _free_port()
    env = {"API_HOST": "127.0.0.1", "API_PORT": str(port), "WEBAPP_SESSION_DB": "", "WEBAPP_ORIGIN": "*"}
    for name in ("AI_ENABLED", "LIVE_CHECKS"):
        offline.monkeypatch.delenv(name, raising=False)
    with logging_untouched():
        module = load_example("webapp_bot", offline.monkeypatch, env)
        await module.bot.close()
        module.bot = offline.api.bot()  # the example creates its Bot at import time
        async with running(offline.api, module, offline.monkeypatch, offline.errors):
            chat = Chat(offline.api, offline.errors)
            assert [command["name"] for command in offline.api.commands] == ["start", "webapp", "echo", "status"]
            assert "/webapp" in texts(await chat.say("/start"))[0]
            (opener,) = await chat.say("/webapp")
            (button,) = opener["attachments"][0]["payload"]["buttons"][0]
            assert (button["type"], button["web_app"], button["contact_id"]) == ("open_app", BOT_USERNAME, BOT_ID)
            assert texts(await chat.say("/status")) == ["📭 Нет активных WebApp-сессий"]
            assert texts(await chat.say("/echo привет")) == ["🔁 привет"]
            assert await chat.say("обычный текст") == []

            async with aiohttp.ClientSession() as http:
                async with http.get(f"http://127.0.0.1:{port}/health") as health:
                    assert health.status == 200
                async with http.get(f"http://127.0.0.1:{port}/api/me") as anonymous:
                    assert anonymous.status == 404  # the API does not reveal itself without initData


async def test_webhook_bot_subscribes_serves_and_unsubscribes(offline):
    port = _free_port()
    url, secret = "https://bot.example/hook", "offline_secret_1"
    env = {"HOST": "127.0.0.1", "PORT": str(port), "WEBHOOK_PATH": "/hook", "WEBHOOK_URL": url,
           "WEBHOOK_SECRET": secret}
    api = offline.api
    with logging_untouched():
        module = load_example("webhook_bot", offline.monkeypatch, env)
        offline.monkeypatch.setattr(module, "Bot", lambda **kwargs: api.bot(**kwargs))
        task = asyncio.ensure_future(module.main())
        try:
            async with aiohttp.ClientSession() as http:
                endpoint = f"http://127.0.0.1:{port}/hook"
                for _ in range(500):  # until the example has subscribed and is listening
                    if task.done():
                        break
                    if api.subscriptions and signal.getsignal(signal.SIGTERM) is not signal.SIG_DFL:
                        with contextlib.suppress(aiohttp.ClientConnectionError):
                            async with http.get(endpoint):
                                break
                    await asyncio.sleep(0.02)
                if task.done():
                    task.result()  # re-raises what stopped the example
                    raise AssertionError("webhook_bot.main() returned before serving")
                assert api.requests("POST", "/subscriptions")[-1][3] == {"url": url, "secret": secret}

                update = api.user_message("/info")
                async with http.post(endpoint, json=update) as forged:
                    assert forged.status == 401
                assert api.sent() == []
                async with http.post(endpoint, json=update, headers={"X-Max-Bot-Api-Secret": secret}) as delivered:
                    assert delivered.status == 200
                (info,) = texts(api.sent())
                assert url in info and "✅ да" in info

            # The example stops on SIGTERM. Without its handler the signal would end the test run.
            assert signal.getsignal(signal.SIGTERM) is not signal.SIG_DFL
            signal.raise_signal(signal.SIGTERM)
            await asyncio.wait_for(task, timeout=10)
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    assert api.requests("DELETE", "/subscriptions")[-1][2] == {"url": url}
    assert api.subscriptions == []
