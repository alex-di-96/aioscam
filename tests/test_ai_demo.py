import importlib.util
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest


def load_demo(monkeypatch):
    monkeypatch.setenv("MAX_BOT_TOKEN", "offline-demo")
    # The demo keeps WebApp sessions in .aioscam/bot.db by default; tests that
    # build its web app must not leave that file in the working directory.
    monkeypatch.setenv("WEBAPP_SESSION_DB", "")
    path = Path(__file__).parents[1] / "examples/webapp_bot.py"
    spec = importlib.util.spec_from_file_location("examples.webapp_bot", path)
    demo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(demo)
    demo.bot = MagicMock()
    demo.bot.close = AsyncMock()
    demo.bot.get_me = AsyncMock(return_value={"user_id": 9})
    demo._run_demo = AsyncMock()
    return demo


async def test_webapp_ai_opt_in_attaches_router_and_closes_client(monkeypatch):
    import examples.ai_bot as ai_bot

    demo = load_demo(monkeypatch)
    client = MagicMock()
    client.close = AsyncMock()
    monkeypatch.setenv("AI_ENABLED", "1")
    monkeypatch.setattr(ai_bot, "build_ai_client", lambda: (client, {7}))
    await demo.main()
    assert demo.dp._children[0].name == "ai"
    demo._run_demo.assert_awaited_once()
    client.close.assert_awaited_once()
    demo.bot.close.assert_awaited_once()


async def test_webapp_ai_startup_failure_still_closes_both_clients(monkeypatch):
    import examples.ai_bot as ai_bot

    demo = load_demo(monkeypatch)
    client = MagicMock()
    client.close = AsyncMock()
    monkeypatch.setenv("AI_ENABLED", "1")
    monkeypatch.setattr(ai_bot, "build_ai_client", lambda: (client, {7}))
    demo.bot.get_me.side_effect = RuntimeError("startup failed")
    with pytest.raises(RuntimeError, match="startup failed"):
        await demo.main()
    client.close.assert_awaited_once()
    demo.bot.close.assert_awaited_once()


async def test_webapp_ai_is_disabled_without_explicit_opt_in(monkeypatch):
    import examples.ai_bot as ai_bot

    demo = load_demo(monkeypatch)
    monkeypatch.delenv("AI_ENABLED", raising=False)
    monkeypatch.setattr(ai_bot, "build_ai_client", lambda: pytest.fail("AI must remain disabled"))
    await demo.main()
    assert not demo.dp._children
    demo.bot.get_me.assert_not_awaited()


def test_demo_requires_gateway_key_and_model_but_validates_optional_users(monkeypatch):
    from examples.ai_bot import build_ai_client

    monkeypatch.setenv("TIMEWEB_AI_API_KEY", "offline-key")
    monkeypatch.setenv("TIMEWEB_AI_MODEL", "offline/model")
    monkeypatch.setenv("AI_ALLOWED_USER_IDS", "invalid")
    with pytest.raises(ValueError, match="AI_ALLOWED_USER_IDS"):
        build_ai_client()
    monkeypatch.setenv("AI_ALLOWED_USER_IDS", "7")
    monkeypatch.setenv("TIMEWEB_AI_MODEL", "")
    with pytest.raises(ValueError, match="model"):
        build_ai_client()


@pytest.mark.parametrize("users", [None, "", "  "])
async def test_demo_starts_without_binding_to_a_user_id(monkeypatch, users):
    from examples.ai_bot import build_ai_client

    monkeypatch.setenv("TIMEWEB_AI_API_KEY", "offline-key")
    monkeypatch.setenv("TIMEWEB_AI_MODEL", "offline/model")
    if users is None:
        monkeypatch.delenv("AI_ALLOWED_USER_IDS", raising=False)
    else:
        monkeypatch.setenv("AI_ALLOWED_USER_IDS", users)
    client, allowed = build_ai_client()
    try:
        assert allowed is None
    finally:
        await client.close()


def test_nonempty_invalid_user_list_does_not_silently_open_access(monkeypatch):
    from examples.ai_bot import build_ai_client

    monkeypatch.setenv("AI_ALLOWED_USER_IDS", " , , ")
    with pytest.raises(ValueError, match="AI_ALLOWED_USER_IDS"):
        build_ai_client()
