"""Explicitly opt-in paid checks; no MAX messages, deployment or real user data."""

import os

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_TIMEWEB_AI_TESTS") != "1", reason="Set RUN_TIMEWEB_AI_TESTS=1 for paid Timeweb Gateway checks"
)


async def test_gateway_models_short_answer_and_conversation():
    from aioscam.ai import ChatAssistant, ConversationKey, OpenAIChat

    key = os.environ.get("TIMEWEB_AI_API_KEY", "")
    model = os.environ.get("TIMEWEB_AI_MODEL", "")
    if not key or not model:
        pytest.fail("TIMEWEB_AI_API_KEY and TIMEWEB_AI_MODEL must be configured", pytrace=False)
    async with OpenAIChat.timeweb(
        api_key=key,
        model=model,
        max_output_tokens=64,
        timeout=45,
        max_retries=0,
        token_parameter=os.environ.get("AI_TOKEN_PARAMETER", "max_tokens"),
    ) as client:
        assert model in await client.list_models(), "Selected model is absent from the Gateway model list"
        assert (await client.complete([{"role": "user", "content": "Ответь только словом: OK"}])).strip()
        assistant = ChatAssistant(client)
        identity = ConversationKey(0, 0, 0)
        await assistant.ask(identity, "Запомни число 7. Ответь только: 7.")
        answer = await assistant.ask(identity, "Умножь запомненное число на 2. Ответь только результатом.")
        assert "14" in answer, "Provider did not preserve the test conversation"
        await assistant.reset(identity)
        assert assistant.history(identity) == []
