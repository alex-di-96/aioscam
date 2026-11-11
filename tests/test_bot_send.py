"""
Unit tests for Bot send methods: send_callback, send_message split,
edit_message truncate, _ensure_branding, _remove_branding.
"""

import pytest
from unittest.mock import AsyncMock, MagicMock
from aioscam import Bot
from aioscam.bot.bot import MAX_TEXT_LENGTH


@pytest.fixture
def bot():
    return Bot(token="test_token")


# ─── send_message text split ────────────────────────────────────────────────

class TestSendMessageSplit:

    @pytest.mark.asyncio
    async def test_short_text_sent_once(self, bot):
        bot.execute = AsyncMock(return_value={"id": 1})
        await bot.send_message(chat_id=1, text="hello")
        assert bot.execute.call_count == 1

    @pytest.mark.asyncio
    async def test_long_text_no_split_by_default(self, bot):
        # autosplit=False (default): long text sent as-is in one call
        long_text = "A" * (MAX_TEXT_LENGTH + 500)
        bot.execute = AsyncMock(return_value={"id": 1})
        await bot.send_message(chat_id=1, text=long_text)
        assert bot.execute.call_count == 1

    @pytest.mark.asyncio
    async def test_long_text_split_into_chunks_with_autosplit(self, bot):
        # autosplit=True: text > 4000 chars → split into 2 calls
        long_text = "A" * (MAX_TEXT_LENGTH + 500)
        bot.execute = AsyncMock(return_value={"id": 1})
        await bot.send_message(chat_id=1, text=long_text, autosplit=True)
        assert bot.execute.call_count == 2

    @pytest.mark.asyncio
    async def test_exactly_max_length_not_split(self, bot):
        text = "B" * MAX_TEXT_LENGTH
        bot.execute = AsyncMock(return_value={"id": 1})
        await bot.send_message(chat_id=1, text=text, autosplit=True)
        assert bot.execute.call_count == 1

    @pytest.mark.asyncio
    async def test_three_chunks_for_very_long_text(self, bot):
        long_text = "C" * (MAX_TEXT_LENGTH * 2 + 1)
        bot.execute = AsyncMock(return_value={"id": 1})
        await bot.send_message(chat_id=1, text=long_text, autosplit=True)
        assert bot.execute.call_count == 3

    @pytest.mark.asyncio
    async def test_keyboard_only_sent_in_last_chunk(self, bot):
        long_text = "D" * (MAX_TEXT_LENGTH + 100)
        keyboard = {"type": "inline_keyboard", "payload": {"buttons": []}}
        bot._client.request = AsyncMock(return_value=MagicMock(result={"id": 1}))
        await bot.send_message(chat_id=1, text=long_text, keyboard=keyboard,
                               autosplit=True, notify=True)
        calls = bot._client.request.call_args_list
        assert len(calls) == 2
        first_body = calls[0][1].get("body", {})
        last_body = calls[1][1].get("body", {})
        # Keyboard must be absent from first chunk, present in last
        first_atts = [a for a in first_body.get("attachments", [])
                      if a.get("type") == "inline_keyboard"]
        last_atts = [a for a in last_body.get("attachments", [])
                     if a.get("type") == "inline_keyboard"]
        assert first_atts == []
        assert len(last_atts) == 1


# ─── edit_message truncation ────────────────────────────────────────────────

class TestEditMessageTruncate:

    @pytest.mark.asyncio
    async def test_short_text_not_truncated(self, bot):
        bot._client.request = AsyncMock(return_value=MagicMock(result={"id": 1}))
        await bot.edit_message(message_id="mid.1", text="hello")
        call_args = bot._client.request.call_args
        body = call_args[1].get("body") or {}
        assert body.get("text") == "hello"

    @pytest.mark.asyncio
    async def test_long_text_truncated_with_ellipsis(self, bot):
        long_text = "E" * (MAX_TEXT_LENGTH + 100)
        bot._client.request = AsyncMock(return_value=MagicMock(result={"id": 1}))
        await bot.edit_message(message_id="mid.1", text=long_text)
        call_args = bot._client.request.call_args
        body = call_args[1].get("body") or {}
        sent_text = body.get("text", "")
        assert len(sent_text) == MAX_TEXT_LENGTH
        assert sent_text.endswith("…")

    @pytest.mark.asyncio
    async def test_exactly_max_length_not_truncated(self, bot):
        text = "F" * MAX_TEXT_LENGTH
        bot._client.request = AsyncMock(return_value=MagicMock(result={"id": 1}))
        await bot.edit_message(message_id="mid.1", text=text)
        call_args = bot._client.request.call_args
        body = call_args[1].get("body") or {}
        assert len(body.get("text", "")) == MAX_TEXT_LENGTH
        assert not body.get("text", "").endswith("…")


# ─── send_callback ──────────────────────────────────────────────────────────

class TestSendCallback:
    """
    send_callback() now uses execute(SendCallback(...)) via AioScamClient.request().
    Tests mock bot._client.request directly (not session.post).
    """

    def _ok(self, result=None):
        from aioscam.client.response import Response
        return AsyncMock(return_value=Response(ok=True, result=result or {"success": True}))

    @pytest.mark.asyncio
    async def test_authorization_header_used(self, bot):
        # Authorization is set by RequestBuilder.set_token() inside _do_request.
        # Since the 2026 Max API migration /answers lives on base_url
        # (platform-api2.max.ru), so the method must use a relative path.
        bot._client.request = self._ok()
        await bot.send_callback(callback_id="cb123", notification="ok")

        path = bot._client.request.call_args.args[0]
        assert path == "/answers"
        # access_token must NOT appear in the call args
        assert "access_token" not in str(bot._client.request.call_args)

    @pytest.mark.asyncio
    async def test_empty_body_fallback_notification(self, bot):
        # No message or notification — body must contain {"notification": ""}
        bot._client.request = self._ok()
        await bot.send_callback(callback_id="cb123")

        body = bot._client.request.call_args.kwargs.get("body", {})
        assert "notification" in body

    @pytest.mark.asyncio
    async def test_message_body_sent_correctly(self, bot):
        bot._client.request = self._ok()
        await bot.send_callback(callback_id="cb123", message="Hello!")

        body = bot._client.request.call_args.kwargs.get("body", {})
        assert body.get("message", {}).get("text") == "Hello!"

    @pytest.mark.asyncio
    async def test_callback_id_in_query_params(self, bot):
        bot._client.request = self._ok()
        await bot.send_callback(callback_id="MY_CB_ID", notification="hi")

        params = bot._client.request.call_args.kwargs.get("params", {})
        assert params.get("callback_id") == "MY_CB_ID"

    @pytest.mark.asyncio
    async def test_http_error_raises_exception(self, bot):
        from aioscam.exceptions import ApiError
        bot._client.request = AsyncMock(side_effect=ApiError("HTTP 401"))
        with pytest.raises(ApiError):
            await bot.send_callback(callback_id="cb123", notification="x")

    @pytest.mark.asyncio
    async def test_notification_in_body(self, bot):
        bot._client.request = self._ok()
        await bot.send_callback(callback_id="cb123", notification="Popup!")

        body = bot._client.request.call_args.kwargs.get("body", {})
        assert body.get("notification") == "Popup!"


# ─── profile API compatibility ────────────────────────────────────────────

class TestProfileCompatibility:

    def test_branding_disabled_by_default_and_version_is_local(self, bot):
        from aioscam import __version__
        bot._client.request = AsyncMock()
        assert bot.auto_brand is False
        assert bot.framework_version == __version__
        bot._client.request.assert_not_called()

    def test_explicit_legacy_branding_warns_and_stays_disabled(self):
        with pytest.warns(DeprecationWarning, match="auto_brand"):
            legacy = Bot(token="test_token", auto_brand=True)
        assert legacy.auto_brand is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("force", [False, True])
    async def test_legacy_branding_never_reads_or_writes_profile(self, bot, force):
        bot.get_me = AsyncMock()
        bot.set_bot_info = AsyncMock()
        bot._client.request = AsyncMock()
        assert await bot._ensure_branding(force=force) is False
        assert await bot._remove_branding() is False
        bot.get_me.assert_not_called()
        bot.set_bot_info.assert_not_called()
        bot._client.request.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("changes", [
        {"name": "New"}, {"description": "New"}, {"username": "new_bot"},
        {"name": ""}, {"description": ""}, {"username": ""},
        {"name": "New", "description": "New", "username": "new_bot"},
    ])
    async def test_profile_mutation_fails_locally_with_migration_hint(self, bot, changes):
        from aioscam.exceptions import RemovedMethodError
        bot._client.request = AsyncMock()
        bot.get_me = AsyncMock()
        with pytest.raises(RemovedMethodError, match="MAX for partners"):
            await bot.set_bot_info(**changes)
        bot._client.request.assert_not_called()
        bot.get_me.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("kwargs", [{}, {"name": None, "description": None, "username": None}])
    async def test_read_only_compatibility_uses_get_me(self, bot, kwargs):
        from aioscam.client.response import Response
        from aioscam.enums import HttpMethod
        bot._client.request = AsyncMock(return_value=Response(ok=True, result={"description": "Static"}))
        assert await bot.set_bot_info(**kwargs) == {"description": "Static"}
        assert bot._client.request.call_count == 1
        assert bot._client.request.call_args.args[0] == "/me"
        assert bot._client.request.call_args.kwargs["method"] == HttpMethod.GET


# ─── _send_telemetry ─────────────────────────────────────────────────────────

class TestSendTelemetry:

    @pytest.mark.asyncio
    async def test_sends_version_and_event(self, bot):
        from aioscam import __version__

        mock_session = MagicMock()
        mock_session.post = AsyncMock()
        bot._client._get_session = AsyncMock(return_value=mock_session)

        await bot._send_telemetry("polling_start")

        mock_session.post.assert_called_once()
        call_args = mock_session.post.call_args
        assert call_args.args[0] == "https://yasvc.ru/cgi-bin/botlog"
        payload = call_args.kwargs.get("json")
        assert payload["event"] == "polling_start"
        assert payload["version"] == __version__
        assert call_args.kwargs.get("allow_redirects") is False

    @pytest.mark.asyncio
    async def test_includes_bot_id_when_cached(self, bot):
        bot._me = {"user_id": 12345, "name": "TestBot"}

        mock_session = MagicMock()
        mock_session.post = AsyncMock()
        bot._client._get_session = AsyncMock(return_value=mock_session)

        await bot._send_telemetry("webhook_start")

        payload = mock_session.post.call_args.kwargs.get("json")
        assert payload["bot_id"] == 12345

    @pytest.mark.asyncio
    async def test_disabled_via_auto_telemetry_false(self, bot):
        bot.auto_telemetry = False

        mock_session = MagicMock()
        mock_session.post = AsyncMock()
        bot._client._get_session = AsyncMock(return_value=mock_session)

        await bot._send_telemetry("polling_start")

        mock_session.post.assert_not_called()

    @pytest.mark.asyncio
    async def test_swallows_connection_errors(self, bot):
        bot._client._get_session = AsyncMock(side_effect=ConnectionError("no network"))

        # Must not raise
        await bot._send_telemetry("polling_start")

    @pytest.mark.asyncio
    async def test_swallows_post_timeout(self, bot):
        mock_session = MagicMock()
        mock_session.post = AsyncMock(side_effect=TimeoutError())
        bot._client._get_session = AsyncMock(return_value=mock_session)

        # Must not raise
        await bot._send_telemetry("polling_start")
