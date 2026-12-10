"""BotCapabilities: what the startup report says about a GET /me answer. All requests are mocked."""

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from aioscam import Bot
from aioscam.client.response import Response
from aioscam.exceptions import UnauthorizedError
from aioscam.utils import BotCapabilities, FeatureAvailability
from aioscam.utils.capabilities import CommandInfo
from aioscam.webapp.init_data import FeatureUnavailableError

TOKEN = "caps-secret-token"

# GET /me as documented in December 2026: the deprecated "name" is absent.
PROFILE = {
    "user_id": 4242,
    "first_name": "Demo Bot",
    "username": "demo_bot",
    "is_bot": True,
    "last_activity_time": 1737500130100,
    "description": "Shows what the framework can do",
    "avatar_url": "https://example.com/avatar.png",
    "commands": [
        {"name": "start", "description": "Start the bot"},
        {"name": "help", "description": "Show help"},
    ],
}


def _bot(*results) -> Bot:
    """A real Bot whose transport answers with the given results, in order."""
    client = MagicMock()
    client.request = AsyncMock(side_effect=[Response(ok=True, result=result) for result in results])
    return Bot(token=TOKEN, client=client, auto_brand=False, auto_telemetry=False)


def _report(caps: BotCapabilities, caplog) -> list:
    log = logging.getLogger("aioscam.test_capabilities_report")
    with caplog.at_level(logging.INFO, logger=log.name):
        caps.log_report(log)
    return [(record.levelno, record.getMessage()) for record in caplog.records if record.name == log.name]


class TestProbeReadsTheProfile:
    async def test_profile_fields(self):
        caps = await BotCapabilities.probe(_bot(PROFILE), webapp_url="https://app.example.com")
        assert (caps.user_id, caps.username, caps.name) == (4242, "demo_bot", "Demo Bot")
        assert caps.description == "Shows what the framework can do"
        assert caps.avatar_url == "https://example.com/avatar.png"
        assert [(c.name, c.description) for c in caps.commands] == [
            ("start", "Start the bot"), ("help", "Show help"),
        ]

    async def test_command_with_a_null_description_is_reported_without_the_word_none(self):
        caps = await BotCapabilities.probe(_bot({**PROFILE, "commands": [{"name": "start", "description": None}]}))
        assert caps.commands[0].description == ""
        assert "None" not in str(caps.commands[0])

    async def test_legacy_name_field_is_still_preferred_while_max_sends_it(self):
        caps = await BotCapabilities.probe(_bot({**PROFILE, "name": "Legacy Name"}))
        assert caps.name == "Legacy Name"

    async def test_minimal_profile_gets_defaults(self):
        caps = await BotCapabilities.probe(_bot({"user_id": 1, "first_name": "B", "is_bot": True}))
        assert (caps.username, caps.description, caps.avatar_url, caps.commands) == ("", "", None, [])

    @pytest.mark.parametrize("commands", [None, [], ["start", {"description": "no name"}, 7]])
    async def test_missing_or_malformed_commands_give_a_warning_not_a_crash(self, commands):
        caps = await BotCapabilities.probe(_bot({**PROFILE, "commands": commands}))
        assert caps.commands == []
        assert any("set_my_commands" in warning for warning in caps.warnings)

    async def test_malformed_entries_do_not_hide_the_valid_ones(self):
        caps = await BotCapabilities.probe(_bot({**PROFILE, "commands": ["junk", {"name": "ok"}]}))
        assert [(c.name, c.description) for c in caps.commands] == [("ok", "")]
        assert not any("set_my_commands" in warning for warning in caps.warnings)

    async def test_commands_set_at_startup_are_the_ones_reported(self):
        # webapp_bot.py order: get_me() → set_my_commands() → probe().
        bot = _bot(
            {**PROFILE, "commands": []},
            {"success": True},
            {**PROFILE, "commands": [{"name": "fresh", "description": "Just registered"}]},
        )
        await bot.get_me()
        await bot.set_my_commands([{"name": "fresh", "description": "Just registered"}])
        caps = await BotCapabilities.probe(bot)
        assert [c.name for c in caps.commands] == ["fresh"]

    async def test_get_me_failure_is_reported_as_a_warning(self):
        bot = _bot()
        bot.client.request.side_effect = UnauthorizedError("Invalid access_token")
        caps = await BotCapabilities.probe(bot, webapp_url="https://app.example.com")
        assert caps.user_id == 0 and caps.commands == [] and caps.has_webapp is False
        assert len(caps.warnings) == 1 and "get_me() failed" in caps.warnings[0]
        assert "Invalid access_token" in caps.warnings[0]

    async def test_warnings_are_not_shared_between_probes(self):
        first = await BotCapabilities.probe(_bot({**PROFILE, "commands": []}))
        second = await BotCapabilities.probe(_bot(PROFILE), webapp_url="https://app.example.com")
        assert any("set_my_commands" in warning for warning in first.warnings)
        assert not any("set_my_commands" in warning for warning in second.warnings)


class TestWebApp:
    async def test_configured_url(self):
        caps = await BotCapabilities.probe(_bot(PROFILE), webapp_url="https://app.example.com")
        assert caps.has_webapp is True and caps.webapp_url == "https://app.example.com"
        caps.require_webapp()  # must not raise

    async def test_registration_reminder_names_the_url(self):
        caps = await BotCapabilities.probe(_bot(PROFILE), webapp_url="https://app.example.com")
        reminders = [w for w in caps.warnings if "business.max.ru/self" in w]
        assert len(reminders) == 1 and "https://app.example.com" in reminders[0]

    async def test_no_reminder_when_the_profile_confirms_the_mini_app(self):
        profile = {**PROFILE, "web_app_info": {"url": "https://app.example.com"}}
        caps = await BotCapabilities.probe(_bot(profile), webapp_url="https://app.example.com")
        assert caps.warnings == []

    @pytest.mark.parametrize("webapp_url", [None, ""])
    async def test_missing_url(self, webapp_url):
        caps = await BotCapabilities.probe(_bot(PROFILE), webapp_url=webapp_url)
        assert caps.has_webapp is False
        assert any("WEBAPP_URL" in warning for warning in caps.warnings)
        with pytest.raises(RuntimeError, match="WEBAPP_URL"):
            caps.require_webapp()


class TestLogReport:
    async def test_full_report(self, caplog):
        caps = await BotCapabilities.probe(_bot(PROFILE), webapp_url="https://app.example.com")
        lines = _report(caps, caplog)
        text = "\n".join(message for _, message in lines)
        assert "@demo_bot (id=4242)" in text
        assert "Name:     Demo Bot" in text
        assert "Desc:     Shows what the framework can do" in text
        assert "Avatar:   set" in text
        assert "Commands: 2" in text
        assert "/start — Start the bot" in text and "/help — Show help" in text
        assert "WebApp:   https://app.example.com" in text

    async def test_warnings_are_logged_at_warning_level(self, caplog):
        caps = await BotCapabilities.probe(_bot({**PROFILE, "commands": []}))
        warnings = [message for level, message in _report(caps, caplog) if level == logging.WARNING]
        assert len(warnings) == len(caps.warnings) == 2
        assert any("set_my_commands" in message for message in warnings)
        assert any("WEBAPP_URL" in message for message in warnings)

    async def test_clean_profile_reports_no_warnings(self, caplog):
        profile = {**PROFILE, "web_app_info": {"url": "https://app.example.com"}}
        caps = await BotCapabilities.probe(_bot(profile), webapp_url="https://app.example.com")
        assert all(level == logging.INFO for level, _ in _report(caps, caplog))

    async def test_empty_profile_is_reported_as_such(self, caplog):
        caps = await BotCapabilities.probe(_bot({"user_id": 1, "first_name": "B", "is_bot": True}))
        text = "\n".join(message for _, message in _report(caps, caplog))
        assert "Avatar:   not set" in text
        assert "Commands: none" in text
        assert "WebApp:   not configured" in text
        assert "Desc:" not in text

    async def test_long_multiline_description_is_one_short_line(self, caplog):
        description = "First line\nsecond line " + "x" * 200
        caps = await BotCapabilities.probe(_bot({**PROFILE, "description": description}))
        (line,) = [message for _, message in _report(caps, caplog) if "Desc:" in message]
        assert "\n" not in line and "First line second line" in line
        assert len(line) == len("  Desc:     ") + 80

    async def test_report_after_a_failed_probe_shows_the_cause(self, caplog):
        bot = _bot()
        bot.client.request.side_effect = UnauthorizedError("Invalid access_token")
        lines = _report(await BotCapabilities.probe(bot), caplog)
        assert any(level == logging.WARNING and "get_me() failed" in message for level, message in lines)

    async def test_report_never_contains_the_token(self, caplog):
        caps = await BotCapabilities.probe(_bot(PROFILE), webapp_url="https://app.example.com")
        _report(caps, caplog)
        assert TOKEN not in caplog.text


class TestBridgeFeatures:
    def test_command_info_is_printed_as_a_menu_line(self):
        assert str(CommandInfo(name="start", description="Start the bot")) == "/start — Start the bot"

    def test_client_side_feature_is_never_promised_by_the_server(self):
        availability = BotCapabilities().check_bridge_feature("requestContact")
        assert isinstance(availability, FeatureAvailability)
        assert availability.always_available is False
        assert "requestContact" in availability.guidance and "iOS and Android" in availability.guidance
        assert "bridge.platform" in availability.guidance

    def test_custom_platforms_reach_the_guidance(self):
        availability = BotCapabilities().check_bridge_feature("PermissionsManager", "Android and web")
        assert "'PermissionsManager' requires Android and web" in availability.guidance

    def test_calling_a_client_feature_on_the_server_is_an_explicit_error(self):
        availability = BotCapabilities().check_bridge_feature("requestContact", "iOS and Android")
        with pytest.raises(FeatureUnavailableError) as error:
            availability.raise_if_server_side()
        assert error.value.feature == "requestContact"
        assert "iOS and Android" in str(error.value)
