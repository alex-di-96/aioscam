"""
examples/live_checks.py — the commands used for manual acceptance in a real
MAX client. These tests make sure every check does what its instruction
says before a person is asked to press the buttons.
"""

import asyncio
import hashlib
import hmac
import importlib.util
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from aioscam import Bot, Dispatcher, UploadType
from aioscam.client.response import Response
from aioscam.exceptions import ApiError
from aioscam.types.attachment import InputMediaBuffer
from aioscam.types.update import Update

TOKEN = "live-check-token"
VCF = "BEGIN:VCARD\r\nVERSION:3.0\r\nTEL;TYPE=cell:79990001122\r\nFN:Ivan Ivanov\r\nEND:VCARD\r\n"
USER, CHAT = 7, 10


@pytest.fixture
def checks(monkeypatch):
    monkeypatch.setenv("MAX_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("AIOSCAM_NO_DOTENV", "1")
    path = Path(__file__).parents[1] / "examples/live_checks.py"
    spec = importlib.util.spec_from_file_location("live_checks_under_test", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    yield module
    sys.modules.pop(spec.name, None)


@pytest.fixture
def run(checks):
    """Feed updates through a real Dispatcher; return (feed, calls) for a mocked HTTP layer."""
    bot = Bot(token=TOKEN, auto_telemetry=False)
    bot._client.request = AsyncMock(return_value=Response(ok=True, result={"message": {"body": {"mid": "m"}}}))
    dp = Dispatcher()
    checks.setup_live_checks(dp)

    async def feed(update):
        await dp.feed_update(bot, update)

    def calls(path=None):
        """Recorded requests as (path, body), optionally for one API path."""
        found = []
        for call in bot._client.request.call_args_list:
            request_path = call.args[0]
            if path is None or request_path == path:
                found.append((request_path, call.kwargs.get("body") or {}))
        return found

    return feed, calls, bot


def message(text="", attachments=None, user_id=USER, chat_id=CHAT) -> Update:
    body = {"mid": "mid.in", "text": text}
    if attachments:
        body["attachments"] = attachments
    return Update(update_type="message_created", timestamp=1, message={
        "sender": {"user_id": user_id, "first_name": "Ivan"},
        "recipient": {"chat_id": chat_id, "chat_type": "dialog"},
        "body": body,
    })


def callback(payload, user_id=USER, chat_id=CHAT) -> Update:
    # Every press has its own id in MAX; the bot remembers which ids it answered.
    return Update(update_type="message_callback", timestamp=1,
                  callback={"callback_id": f"cb-{payload}", "payload": payload,
                            "user": {"user_id": user_id, "first_name": "Ivan"}},
                  message={"recipient": {"chat_id": chat_id, "chat_type": "dialog"},
                           "body": {"mid": "mid.kb", "text": "menu"}})


def contact(user_id=USER, sign_with=TOKEN) -> dict:
    payload = {"vcf_info": VCF, "max_info": {"user_id": user_id, "first_name": "Ivan"}}
    if sign_with:
        payload["hash"] = hmac.new(sign_with.encode(), VCF.encode(), hashlib.sha256).hexdigest()
    return {"type": "contact", "payload": payload}


def sent_texts(calls) -> list:
    return [body["text"] for _, body in calls("/messages")]


def sent_bodies(calls) -> list:
    return [body for _, body in calls("/messages")]


async def test_check_lists_every_command(run):
    feed, calls, _ = run
    await feed(message("/check"))
    (text,) = sent_texts(calls)
    for command in ("/check_contact", "/check_markup", "/check_notify",
                    "/check_callback", "/check_media", "/check_members"):
        assert command in text


async def test_contact_shared_with_the_button_is_reported_as_verified(run):
    feed, calls, _ = run
    await feed(message("/check_contact"))
    buttons = sent_bodies(calls)[0]["attachments"][0]["payload"]["buttons"]
    assert buttons[0][0]["type"] == "request_contact"

    await feed(message(attachments=[contact()]))
    report = sent_texts(calls)[-1]
    assert "✅ подтверждён" in report
    assert report.count("да") >= 3 and "НЕТ" not in report
    # The phone is masked: the full number must never be echoed into the chat.
    assert "79990001122" not in report and "79…22" in report


@pytest.mark.parametrize("attachment,expected_no", [
    (contact(sign_with=None), 2),                 # attached through the paperclip: no signature
    (contact(sign_with="another-bot-token"), 1),  # signed for a different bot
    (contact(user_id=8), 1),                      # somebody else's signed contact
])
async def test_other_contacts_are_reported_as_not_verified(run, attachment, expected_no):
    feed, calls, _ = run
    await feed(message(attachments=[attachment]))
    report = sent_texts(calls)[-1]
    assert "⚠️ не подтверждён" in report
    assert report.count("НЕТ") >= expected_no


async def test_markup_check_sends_the_documented_syntax(run):
    feed, calls, _ = run
    await feed(message("/check_markup"))
    markdown, html, note = sent_bodies(calls)
    assert markdown["format"] == "markdown"
    for sample in ("++подчёркнутый++", "^^выделенный^^", f"max://user/{USER}", "# заголовок", "> цитата"):
        assert sample in markdown["text"], sample
    assert html["format"] == "html"
    assert "&lt;b&gt;не жирный&lt;/b&gt; &amp; 5 &lt; 7" in html["text"]
    assert "format" not in note  # the closing note is plain text


async def test_notify_check_sends_a_normal_and_a_silent_message(run, checks, monkeypatch):
    feed, calls, _ = run
    real_sleep = asyncio.sleep
    monkeypatch.setattr(checks.asyncio, "sleep", lambda _seconds: real_sleep(0))
    await feed(message("/check_notify"))
    for _ in range(20):  # let the background sequence finish
        await real_sleep(0)
    await asyncio.gather(*checks._background)

    instruction, first, second = sent_bodies(calls)
    assert "notify" not in instruction and "notify" not in first
    assert second["notify"] is False
    assert not checks._background  # the finished task is not kept forever


async def test_callback_check_shows_a_notification_and_auto_answers_the_silent_button(run):
    feed, calls, _ = run
    await feed(message("/check_callback"))
    buttons = sent_bodies(calls)[0]["attachments"][0]["payload"]["buttons"]
    assert [row[0]["payload"] for row in buttons] == ["live:notify", "live:silent"]

    await feed(callback("live:notify"))
    (answer,) = calls("/answers")
    assert answer[1]["notification"] == "LIVE-CALLBACK: уведомление показано"

    await feed(callback("live:silent"))
    answers = calls("/answers")
    # The handler did not answer; the middleware installed by setup_live_checks did.
    assert len(answers) == 2
    assert not answers[1][1].get("notification")  # a silent answer: no popup text


@pytest.mark.parametrize("kind,upload_type,sender", [
    ("video", UploadType.VIDEO, "send_video"),
    ("audio", UploadType.AUDIO, "send_audio"),
])
async def test_media_check_downloads_and_sends_the_file_back(run, checks, kind, upload_type, sender):
    feed, calls, bot = run
    bot.download_file_bytes = AsyncMock(return_value=b"x" * 4096)
    setattr(bot, sender, AsyncMock(return_value={}))
    attachment = {"type": kind, "payload": {"url": "https://files.example/x", "token": "tok"}}

    await feed(message("/check_media"))
    await feed(message(attachments=[attachment]))

    bot.download_file_bytes.assert_awaited_once()
    assert bot.download_file_bytes.call_args.kwargs["max_bytes"] == checks.MEDIA_MAX_BYTES
    sent = getattr(bot, sender).call_args.kwargs
    buffer = sent[kind]
    assert isinstance(buffer, InputMediaBuffer) and buffer.type == upload_type
    assert (sent["chat_id"], sent["user_id"]) == (CHAT, USER)
    assert "✅" in sent_texts(calls)[-1]


async def test_media_is_ignored_until_the_check_is_requested(run):
    """Otherwise the test bot would echo every video anyone sends it."""
    feed, calls, bot = run
    bot.download_file_bytes = AsyncMock(return_value=b"x")
    await feed(message(attachments=[{"type": "video", "payload": {"url": "https://files.example/x", "token": "t"}}]))
    bot.download_file_bytes.assert_not_awaited()
    assert calls("/messages") == []


async def test_media_check_reports_a_failure_without_the_response_body(run):
    feed, calls, bot = run
    bot.download_file_bytes = AsyncMock(return_value=b"x" * 10)
    bot.send_video = AsyncMock(side_effect=ApiError("Upload response is not valid JSON", code=400,
                                                    response={"secret": "body-must-not-leak"}))
    await feed(message("/check_media"))
    await feed(message(attachments=[{"type": "video", "payload": {"url": "https://files.example/x", "token": "t"}}]))
    report = sent_texts(calls)[-1]
    assert "⚠️ сбой" in report and "ApiError" in report and "code=400" in report
    assert "body-must-not-leak" not in report


async def test_members_check_calls_the_api_and_reports_the_outcome(run):
    feed, calls, bot = run
    await feed(message("/check_members"))
    assert "<user_id>" in sent_texts(calls)[-1]

    bot.add_chat_members = AsyncMock(return_value={"success": True})
    await feed(message("/check_members 42"))
    bot.add_chat_members.assert_awaited_once_with(CHAT, [42])
    assert "успехом" in sent_texts(calls)[-1]

    bot.add_chat_members = AsyncMock(side_effect=ApiError("method is restricted", code=403))
    await feed(message("/check_members 42"))
    assert "MAX отказал" in sent_texts(calls)[-1] and "code=403" in sent_texts(calls)[-1]


async def test_web_demo_includes_the_checks_only_when_asked(monkeypatch):
    """LIVE_CHECKS=1 adds the commands to the WebApp demo, ahead of its catch-all router."""
    from tests.test_ai_demo import load_demo

    monkeypatch.delenv("AI_ENABLED", raising=False)
    monkeypatch.delenv("LIVE_CHECKS", raising=False)
    plain = load_demo(monkeypatch)
    await plain.main()
    assert [child.name for child in plain.dp._children] == []

    monkeypatch.setenv("LIVE_CHECKS", "1")
    with_checks = load_demo(monkeypatch)
    await with_checks.main()
    assert [child.name for child in with_checks.dp._children] == ["live_checks"]
