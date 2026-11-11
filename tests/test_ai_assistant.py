import asyncio
from unittest.mock import AsyncMock

import pytest

from aioscam.ai import AIBusyError, AIRequestError, ChatAssistant, ConversationKey

KEY = ConversationKey(1, 10, 100)


def assistant(**kwargs):
    client = AsyncMock()
    client.complete.return_value = "answer"
    return ChatAssistant(client, **kwargs)


async def test_history_uses_whole_turns_and_is_detached():
    ai = assistant(system_prompt="system", max_turns=2)
    for text in ["one", "two", "three"]:
        await ai.ask(KEY, text)
    messages = ai.client.complete.call_args.args[0]
    assert [m["content"] for m in messages] == ["system", "one", "answer", "two", "answer", "three"]
    assert [m["content"] for m in ai.history(KEY)] == ["two", "answer", "three", "answer"]
    snapshot = ai.history(KEY)
    snapshot[0]["content"] = "changed"
    assert ai.history(KEY)[0]["content"] == "two"


@pytest.mark.parametrize(
    "other", [ConversationKey(2, 10, 100), ConversationKey(1, 20, 100), ConversationKey(1, 10, 200)]
)
async def test_bot_chat_and_user_history_are_isolated(other):
    ai = assistant()
    await ai.ask(KEY, "private")
    await ai.ask(other, "different")
    assert [m["content"] for m in ai.client.complete.call_args.args[0]][-1] == "different"
    assert "private" not in str(ai.client.complete.call_args.args[0])
    await ai.reset(other)
    assert ai.history(other) == [] and ai.history(KEY)


@pytest.mark.parametrize("failure", [AIRequestError("provider failed"), asyncio.CancelledError()])
async def test_failure_or_cancellation_does_not_commit_partial_turn(failure):
    ai = assistant()
    await ai.ask(KEY, "saved")
    before = ai.history(KEY)
    ai.client.complete.side_effect = failure
    with pytest.raises(type(failure)):
        await ai.ask(KEY, "not saved")
    assert ai.history(KEY) == before
    assert ai._conversations[KEY].users == 0


async def test_same_conversation_serializes_but_other_users_can_progress():
    ai = assistant()
    started = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def complete(messages):
        text = messages[-1]["content"]
        calls.append(text)
        if text == "first":
            started.set()
            await release.wait()
        if text == "second":
            assert any(m["content"] == "first answer" for m in messages)
        return text + " answer"

    ai.client.complete.side_effect = complete
    first = asyncio.create_task(ai.ask(KEY, "first"))
    await started.wait()
    second = asyncio.create_task(ai.ask(KEY, "second"))
    other = ConversationKey(1, 10, 200)
    assert await ai.ask(other, "other") == "other answer"
    assert "second" not in calls
    release.set()
    await asyncio.gather(first, second)
    assert calls == ["first", "other", "second"]


async def test_reset_waits_for_inflight_generation():
    ai = assistant()
    started = asyncio.Event()
    release = asyncio.Event()

    async def complete(messages):
        started.set()
        await release.wait()
        return "answer"

    ai.client.complete.side_effect = complete
    pending = asyncio.create_task(ai.ask(KEY, "first"))
    await started.wait()
    reset = asyncio.create_task(ai.reset(KEY))
    await asyncio.sleep(0)
    assert not reset.done()
    release.set()
    await asyncio.gather(pending, reset)
    assert ai.history(KEY) == []


async def test_lru_evicts_only_idle_conversations_and_never_grows():
    ai = assistant(max_conversations=2)
    keys = [ConversationKey(1, 1, n) for n in range(3)]
    await ai.ask(keys[0], "one")
    await ai.ask(keys[1], "two")
    await ai.ask(keys[0], "recent")
    await ai.ask(keys[2], "three")
    assert ai.history(keys[1]) == []
    assert len(ai._conversations) == 2


async def test_all_busy_slots_reject_new_keys_and_pending_queue_is_bounded():
    ai = assistant(max_conversations=1, max_pending_per_conversation=1)
    started = asyncio.Event()
    release = asyncio.Event()

    async def complete(messages):
        started.set()
        await release.wait()
        return "answer"

    ai.client.complete.side_effect = complete
    task = asyncio.create_task(ai.ask(KEY, "first"))
    await started.wait()
    try:
        with pytest.raises(AIBusyError):
            await ai.ask(ConversationKey(1, 1, 200), "new")
        with pytest.raises(AIBusyError):
            await ai.ask(KEY, "queued")
        assert len(ai._conversations) == 1
    finally:
        release.set()
        await task


async def test_cancelled_queued_request_releases_reservation():
    ai = assistant()
    started = asyncio.Event()
    release = asyncio.Event()

    async def complete(messages):
        started.set()
        await release.wait()
        return "answer"

    ai.client.complete.side_effect = complete
    task = asyncio.create_task(ai.ask(KEY, "first"))
    await started.wait()
    queued = asyncio.create_task(ai.ask(KEY, "queued"))
    await asyncio.sleep(0)
    queued.cancel()
    with pytest.raises(asyncio.CancelledError):
        await queued
    assert ai._conversations[KEY].users == 1
    release.set()
    await task
    assert ai._conversations[KEY].users == 0


async def test_character_budget_trims_history_in_whole_turns():
    ai = assistant(system_prompt="sys", max_history_chars=20)
    ai.client.complete.return_value = "123456"
    await ai.ask(KEY, "abcdef")
    await ai.ask(KEY, "ghijkl")
    sent = ai.client.complete.call_args.args[0]
    assert [m["content"] for m in sent] == ["sys", "ghijkl"]
    assert sum(len(m["content"]) for m in ai.history(KEY)) <= 17


@pytest.mark.parametrize("text", ["", "   ", "x" * 9])
async def test_invalid_or_oversized_input_does_not_create_history(text):
    ai = assistant(max_input_chars=8)
    with pytest.raises(ValueError):
        await ai.ask(KEY, text)
    assert not ai._conversations
    ai.client.complete.assert_not_awaited()


def test_identity_must_include_bot_chat_and_user():
    ai = assistant()
    with pytest.raises(TypeError):
        ai._reserve("user-only")
