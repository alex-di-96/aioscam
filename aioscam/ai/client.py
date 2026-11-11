"""An explicitly configured asynchronous OpenAI-compatible text client."""

import asyncio
import logging
import math
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Optional
from urllib.parse import urlsplit

from aioscam.ai.exceptions import (
    AIAuthenticationError,
    AIRateLimitError,
    AIRequestError,
    AIResponseError,
    AITimeoutError,
)


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AICompletion:
    """
    One generated answer with the metadata needed for cost and quality control.

    Attributes:
        text: The answer.
        finish_reason: Why generation stopped; ``"length"`` means the answer
            was cut off by ``max_output_tokens``.
        prompt_tokens / completion_tokens: Usage reported by the provider
            (``None`` when it reports none).
        model: Model that actually answered, as reported by the provider.
        request_id: Provider request id for support tickets, when available.
    """

    text: str
    finish_reason: Optional[str] = None
    prompt_tokens: Optional[int] = None
    completion_tokens: Optional[int] = None
    model: Optional[str] = None
    request_id: Optional[str] = None

    @property
    def truncated(self) -> bool:
        """True when the answer hit the output token limit."""
        return self.finish_reason == "length"


class OpenAIChat:
    """Owns its SDK client/transport; close it or use ``async with``.

    ``complete`` and ``list_models`` share a concurrency limit and an overall
    deadline, including queue time and SDK retries. SDK retries default to zero
    so a timeout cannot silently start another potentially billable generation.
    """

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        base_url: str = "https://api.openai.com/v1",
        timeout: float = 30.0,
        max_concurrency: int = 4,
        max_output_tokens: int = 512,
        max_retries: int = 0,
        token_parameter: str = "max_completion_tokens",
        http_client: Optional[Any] = None,
        temperature: Optional[float] = None,
    ):
        if not isinstance(api_key, str) or not api_key.strip() or api_key != api_key.strip():
            raise ValueError("api_key must be nonempty and have no surrounding whitespace")
        if not isinstance(model, str) or not model.strip() or model != model.strip():
            raise ValueError("model must be an explicit nonempty model ID")
        url = urlsplit(base_url)
        if (
            url.scheme not in ("http", "https")
            or not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
        ):
            raise ValueError("base_url must be an absolute HTTP(S) URL without credentials or query")
        if isinstance(timeout, bool) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be finite and positive")
        for name, value, minimum in [
            ("max_concurrency", max_concurrency, 1),
            ("max_output_tokens", max_output_tokens, 1),
            ("max_retries", max_retries, 0),
        ]:
            if type(value) is not int or value < minimum:
                raise ValueError(f"{name} must be an integer >= {minimum}")
        if token_parameter not in ("max_tokens", "max_completion_tokens"):
            raise ValueError("token_parameter must be max_tokens or max_completion_tokens")
        if temperature is not None and (
            isinstance(temperature, bool) or not isinstance(temperature, (int, float)) or not 0 <= temperature <= 2
        ):
            raise ValueError("temperature must be a number between 0 and 2")
        try:
            import openai
        except ImportError:
            raise ImportError("AI support requires pip install 'aioscam[ai]'") from None
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.max_output_tokens = max_output_tokens
        self.token_parameter = token_parameter
        # None: do not send the field (some models reject any temperature).
        self.temperature = temperature
        self._sdk = openai
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._closed = False
        self._client = openai.AsyncOpenAI(
            api_key=api_key,
            base_url=self.base_url,
            timeout=timeout,
            max_retries=max_retries,
            http_client=http_client,
            # Ambient OpenAI account settings do not belong to another gateway.
            organization="",
            project="",
        )

    @classmethod
    def timeweb(cls, *, api_key: str, model: str, **kwargs: Any) -> "OpenAIChat":
        """Use a separate Timeweb AI Gateway key and a model from models.list()."""
        kwargs.setdefault("token_parameter", "max_tokens")
        return cls(api_key=api_key, model=model, base_url="https://api.timeweb.ai/v1", **kwargs)

    def __repr__(self) -> str:
        return f"OpenAIChat(model={self.model!r}, base_url={self.base_url!r})"

    async def _request(self, operation):
        if self._closed:
            raise AIRequestError("AI client is closed")

        async def run():
            async with self._semaphore:
                if self._closed:
                    raise AIRequestError("AI client is closed")
                return await operation()

        started = time.monotonic()
        try:
            return await asyncio.wait_for(run(), timeout=self.timeout)
        except (asyncio.TimeoutError, self._sdk.APITimeoutError):
            logger.warning("AI request timed out after %.1fs (model=%s)", time.monotonic() - started, self.model)
            raise AITimeoutError("AI request timed out") from None
        except self._sdk.APIStatusError as exc:
            status = exc.status_code
            error_type = (
                AIAuthenticationError if status in (401, 403) else AIRateLimitError if status == 429 else AIRequestError
            )
            # Diagnostics without the provider body: it may quote the prompt.
            # The error code/type and the request id are enough to open a
            # support ticket or tell "bad parameter" from "quota".
            code = getattr(exc, "code", None) or getattr(exc, "type", None)
            request_id = getattr(exc, "request_id", None)
            logger.warning(
                "AI provider returned HTTP %s (code=%s, request_id=%s, model=%s, %.1fs)",
                status, code, request_id, self.model, time.monotonic() - started,
            )
            error = error_type(f"AI provider returned HTTP {status}", status_code=status)
            error.code = code if isinstance(code, str) else None
            error.request_id = request_id if isinstance(request_id, str) else None
            raise error from None
        except self._sdk.APIConnectionError:
            logger.warning("Cannot connect to AI provider (model=%s)", self.model)
            raise AIRequestError("Cannot connect to AI provider") from None
        except self._sdk.APIResponseValidationError:
            raise AIResponseError("Invalid AI provider response") from None

    async def complete(self, messages: Sequence[dict[str, str]]) -> str:
        """Generate plain text; unsupported tools/multimodal inputs are rejected."""
        return (await self.complete_detailed(messages)).text

    async def complete_detailed(self, messages: Sequence[dict[str, str]]) -> AICompletion:
        """
        Like :meth:`complete`, but returns token usage, the finish reason and
        the provider request id alongside the text.
        """
        if not messages:
            raise ValueError("messages must not be empty")
        copied: list[dict[str, str]] = []
        for message in messages:
            if (
                not isinstance(message, dict)
                or message.get("role") not in ("system", "user", "assistant")
                or not isinstance(message.get("content"), str)
            ):
                raise ValueError("messages must contain text and system/user/assistant roles")
            copied.append({"role": message["role"], "content": message["content"]})
        options: dict[str, Any] = {self.token_parameter: self.max_output_tokens}
        if self.temperature is not None:
            options["temperature"] = self.temperature
        started = time.monotonic()
        result = await self._request(
            lambda: self._client.chat.completions.create(
                model=self.model,
                messages=copied,
                **options,
            )
        )
        try:
            choice = result.choices[0]
            text = choice.message.content
            if choice.finish_reason == "tool_calls" or not isinstance(text, str) or not text.strip():
                raise AIResponseError("AI provider returned no text answer")
        except (AttributeError, IndexError, TypeError):
            raise AIResponseError("AI provider returned no text answer") from None

        usage = getattr(result, "usage", None)
        completion = AICompletion(
            text=text,
            finish_reason=_as_str(getattr(choice, "finish_reason", None)),
            prompt_tokens=_as_int(getattr(usage, "prompt_tokens", None)),
            completion_tokens=_as_int(getattr(usage, "completion_tokens", None)),
            model=_as_str(getattr(result, "model", None)),
            request_id=_as_str(getattr(result, "_request_id", None)),
        )
        # Numbers only — never the prompt or the answer.
        logger.info(
            "AI completion: model=%s finish=%s prompt_tokens=%s completion_tokens=%s %.1fs request_id=%s",
            completion.model or self.model, completion.finish_reason, completion.prompt_tokens,
            completion.completion_tokens, time.monotonic() - started, completion.request_id,
        )
        return completion

    async def list_models(self) -> list[str]:
        """Return the first provider model page; Gateway currently documents one list."""
        result = await self._request(lambda: self._client.models.list())
        try:
            models = [entry.id for entry in result.data]
            if any(not isinstance(model, str) or not model for model in models):
                raise AIResponseError("Invalid AI model list")
            return models
        except (AttributeError, TypeError):
            raise AIResponseError("Invalid AI model list") from None

    async def close(self) -> None:
        if not self._closed:
            self._closed = True
            await self._client.close()

    async def __aenter__(self) -> "OpenAIChat":
        if self._closed:
            raise AIRequestError("AI client is closed")
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.close()


def _as_int(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _as_str(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and value else None
