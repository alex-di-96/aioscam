"""SDK/HTTP contract tests. MockTransport makes external requests impossible."""

import asyncio
import json
import subprocess
import sys

import pytest

from aioscam.ai import (
    AIAuthenticationError,
    AIRateLimitError,
    AIRequestError,
    AIResponseError,
    AITimeoutError,
    OpenAIChat,
)

httpx = pytest.importorskip("httpx")
pytest.importorskip("openai")


def completion(content="OK", **kwargs):
    return {
        "id": "chatcmpl-offline",
        "object": "chat.completion",
        "created": 1,
        "model": "offline/model",
        "choices": [
            {"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop", **kwargs}
        ],
    }


def make_client(handler, **kwargs):
    transport = httpx.MockTransport(handler)
    http_client = httpx.AsyncClient(transport=transport)
    return OpenAIChat.timeweb(api_key="offline-key", model="offline/model", http_client=http_client, **kwargs)


async def test_gateway_sdk_request_contract_and_owned_transport_lifecycle():
    requests = []

    async def handler(request):
        requests.append(request)
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"object": "list", "data": [{"id": "offline/model", "object": "model"}]})
        return httpx.Response(200, json=completion("hello"))

    client = make_client(handler, max_output_tokens=64)
    async with client:
        assert await client.list_models() == ["offline/model"]
        original = [{"role": "system", "content": "Be brief"}, {"role": "user", "content": "Hi"}]
        assert await client.complete(original) == "hello"
        assert original[-1] == {"role": "user", "content": "Hi"}
    request = requests[-1]
    assert str(request.url) == "https://api.timeweb.ai/v1/chat/completions"
    assert request.headers["Authorization"] == "Bearer offline-key"
    assert json.loads(request.content) == {"model": "offline/model", "messages": original, "max_tokens": 64}
    assert client._client.is_closed()
    await client.close()
    with pytest.raises(AIRequestError, match="closed"):
        await client.complete(original)


async def test_explicit_modern_token_parameter_is_forwarded_without_fallback():
    calls = []

    def handler(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200, json=completion())

    async with make_client(handler, token_parameter="max_completion_tokens", max_output_tokens=32) as client:
        await client.complete([{"role": "user", "content": "hello"}])
    assert calls[0]["max_completion_tokens"] == 32 and "max_tokens" not in calls[0]


@pytest.mark.parametrize(
    "status,error",
    [
        (400, AIRequestError),
        (401, AIAuthenticationError),
        (403, AIAuthenticationError),
        (429, AIRateLimitError),
        (500, AIRequestError),
        (503, AIRequestError),
    ],
)
async def test_errors_are_typed_redacted_and_not_retried_by_default(status, error):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(status, json={"error": {"message": "provider leaked offline-key PRIVATE PROMPT"}})

    async with make_client(handler) as client:
        with pytest.raises(error) as caught:
            await client.complete([{"role": "user", "content": "PRIVATE PROMPT"}])
    assert caught.value.status_code == status
    assert "offline-key" not in str(caught.value) and "PRIVATE" not in str(caught.value)
    assert len(calls) == 1


async def test_connection_failure_is_redacted():
    def handler(request):
        raise httpx.ConnectError("offline-key PRIVATE", request=request)

    async with make_client(handler) as client:
        with pytest.raises(AIRequestError, match="Cannot connect") as caught:
            await client.list_models()
    assert "PRIVATE" not in str(caught.value)


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"choices": []},
        completion(None),
        completion(""),
        completion("  "),
        completion("tool", finish_reason="tool_calls"),
    ],
)
async def test_missing_or_nontext_response_does_not_look_like_success(body):
    async with make_client(lambda request: httpx.Response(200, json=body)) as client:
        with pytest.raises(AIResponseError):
            await client.complete([{"role": "user", "content": "hello"}])


async def test_deadline_cancels_inflight_request_and_releases_the_slot():
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def handler(request):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    async with make_client(handler, timeout=0.05, max_concurrency=1) as client:
        first = asyncio.create_task(client.complete([{"role": "user", "content": "one"}]))
        await started.wait()
        with pytest.raises(AITimeoutError):
            await first
        assert cancelled.is_set()
        assert client._semaphore._value == 1


async def test_queued_request_times_out_without_reaching_http():
    def handler(request):
        return pytest.fail("Queued request must not reach HTTP")

    async with make_client(handler, timeout=0.02, max_concurrency=1) as client:
        await client._semaphore.acquire()
        try:
            with pytest.raises(AITimeoutError):
                await client.complete([{"role": "user", "content": "queued"}])
            assert client._semaphore._value == 0
        finally:
            client._semaphore.release()


async def test_sdk_retry_is_only_enabled_explicitly():
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(429, headers={"retry-after": "0"}, json={"error": {"message": "slow down"}})
        return httpx.Response(200, json=completion())

    async with make_client(handler, max_retries=1) as client:
        assert await client.complete([{"role": "user", "content": "hello"}]) == "OK"
    assert len(calls) == 2


async def test_cancellation_is_propagated_and_releases_capacity():
    started = asyncio.Event()

    async def handler(request):
        started.set()
        await asyncio.Event().wait()

    async with make_client(handler) as client:
        task = asyncio.create_task(client.complete([{"role": "user", "content": "one"}]))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert client._semaphore._value == 4


async def test_global_concurrency_limit_is_enforced():
    active = 0
    peak = 0
    both_started = asyncio.Event()

    async def handler(request):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        if active == 2:
            both_started.set()
        await both_started.wait()
        active -= 1
        return httpx.Response(200, json=completion())

    async with make_client(handler, max_concurrency=2) as client:
        await asyncio.wait_for(
            asyncio.gather(*(client.complete([{"role": "user", "content": str(i)}]) for i in range(12))), timeout=3
        )
    assert peak == 2


@pytest.mark.parametrize(
    "kwargs",
    [
        {"timeout": 0},
        {"timeout": float("inf")},
        {"timeout": float("nan")},
        {"max_concurrency": 0},
        {"max_output_tokens": 0},
        {"max_retries": -1},
        {"token_parameter": "unsupported"},
    ],
)
def test_invalid_limits_are_rejected_before_constructing_sdk(kwargs):
    with pytest.raises(ValueError):
        OpenAIChat(api_key="offline", model="model", **kwargs)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"api_key": ""},
        {"api_key": " offline"},
        {"model": ""},
        {"base_url": "relative"},
        {"base_url": "https://user:password@example.com/v1"},
        {"base_url": "https://example.com/v1?key=private"},
    ],
)
def test_configuration_is_explicit_and_does_not_fall_back_to_environment(kwargs, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "ambient")
    values = {"api_key": "offline", "model": "model", **kwargs}
    with pytest.raises(ValueError):
        OpenAIChat(**values)


async def test_invalid_messages_are_rejected_before_http():
    def handler(request):
        return pytest.fail("Invalid inputs must never reach HTTP")

    async with make_client(handler) as client:
        for messages in [[], [{"role": "tool", "content": "hello"}], [{"role": "user", "content": None}]]:
            with pytest.raises(ValueError):
                await client.complete(messages)
        assert "offline-key" not in repr(client)


def test_core_and_ai_modules_import_without_optional_sdk():
    code = """
import importlib.abc,sys
class Block(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, *args):
        if fullname.split('.')[0] in ('openai','httpx'):
            raise ModuleNotFoundError(fullname)
sys.meta_path.insert(0,Block())
import aioscam
from aioscam.ai import OpenAIChat
try:
    OpenAIChat(api_key='offline',model='offline')
except ImportError as exc:
    assert 'aioscam[ai]' in str(exc)
else:
    raise AssertionError('optional dependency was not checked')
"""
    subprocess.run([sys.executable, "-c", code], check=True, capture_output=True, text=True)
