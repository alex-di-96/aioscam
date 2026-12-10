"""
HTTP Client for Max API
"""

import asyncio
import json
import logging
import math
import mimetypes
import os
import ssl
from datetime import datetime
from typing import Any, Dict, Optional
from urllib.parse import urlsplit

import aiohttp
import aiofiles

from aioscam.certs import create_ssl_context
from aioscam.client.request import RequestBuilder
from aioscam.client.response import Response
from aioscam.enums import HttpMethod
from aioscam.exceptions import (
    ApiError,
    DownloadTooLargeError,
    ForbiddenError,
    NetworkError,
    NotFoundError,
    RetryAfter,
    TimeoutError,
    UnauthorizedError,
)
from aioscam.limiter import RateLimiter, RateLimitConfig

logger = logging.getLogger(__name__)

# Bodies are logged at DEBUG only and cut to this many characters: request and
# response payloads carry message texts, names and phone numbers (personal data).
_LOG_BODY_LIMIT = 500
# Slowest upload speed we still wait for; the upload deadline scales with size.
_MIN_UPLOAD_RATE = 256 * 1024  # bytes per second
_MIN_UPLOAD_TIMEOUT = 300.0    # seconds


def _clip(value: Any, limit: int = _LOG_BODY_LIMIT) -> str:
    """Shorten a payload for DEBUG logging."""
    text = value if isinstance(value, str) else repr(value)
    return text if len(text) <= limit else f"{text[:limit]}… (+{len(text) - limit} chars)"


def _fit_upload_name(filename: str, limit: int = 200) -> str:
    """
    Shorten an upload file name to MAX's limit, keeping its extension.

    Since November 2026 POST /uploads requires the name of any uploaded file
    to be at most 200 characters. The name is only a label, so an over-long
    one is trimmed rather than failing the whole send.
    """
    if len(filename) <= limit:
        return filename
    stem, ext = os.path.splitext(filename)
    ext = ext[:limit - 1]
    return stem[:limit - len(ext)] + ext


# Error codes named on dev.max.ru ("Результат выполнения запроса") for the
# methods that answer HTTP 200 with "success": false.
_STATUS_BY_ERROR_CODE = {"not.found": 404, "chat.denied": 403}


def _parse_json(text: str) -> Any:
    """Decode a response body regardless of its Content-Type header."""
    try:
        return json.loads(text)
    except ValueError:
        return {"raw": text}


class AioScamClient:
    """
    Async HTTP client for Max API

    Usage:
        async with AioScamClient(token="...") as client:
            response = await client.request("/getMe", HttpMethod.GET)
    """

    def __init__(
        self,
        token: Optional[str] = None,
        base_url: str = "https://platform-api2.max.ru",
        timeout: int = 30,
        session: Optional[aiohttp.ClientSession] = None,
        rate_limit: Optional[RateLimitConfig] = None,
        rate_limiter: Optional[RateLimiter] = None,
        ssl_context: Optional[ssl.SSLContext] = None,
    ):
        self.token = token
        self.base_url = base_url
        self.default_timeout = timeout
        self._session = session
        self._close_session = False
        # platform-api2.max.ru is signed by the Минцифры CA, which most
        # non-Russian systems don't trust — the bundled certs (aioscam.certs)
        # extend the default store without touching system-wide trust.
        self._ssl_context = ssl_context or create_ssl_context()

        # Rate limiter: use provided instance or create from config
        if rate_limiter is not None:
            self.rate_limiter = rate_limiter
        else:
            self.rate_limiter = RateLimiter(rate_limit or RateLimitConfig())

    async def _get_session(self) -> aiohttp.ClientSession:
        """Get or create aiohttp session"""
        if self._session is None or self._session.closed:
            connector = aiohttp.TCPConnector(ssl=self._ssl_context)
            self._session = aiohttp.ClientSession(connector=connector)
            self._close_session = True
        return self._session

    def _resolve_url(self, path: str) -> str:
        """Turn an API path (or an absolute URL) into the request URL."""
        if path.startswith("http://") or path.startswith("https://"):
            return path
        return f"{self.base_url}{path}"

    def _auth_token_for(self, url: str, token: Optional[str]) -> str:
        """
        Return the bot token only for requests that go to the API host.

        ``request()`` accepts absolute URLs. The bot token is a bearer secret,
        so it must never travel to a host other than ``base_url`` — a URL that
        arrived from an update, an upload descriptor or user input would
        otherwise receive the token in the ``Authorization`` header.
        """
        token = token or self.token or ""
        target, base = urlsplit(url), urlsplit(self.base_url)
        same_origin = (target.scheme, target.hostname, target.port) == (base.scheme, base.hostname, base.port)
        if not same_origin:
            if token:
                logger.warning(
                    "Bot token withheld from a request to a foreign host %r (API host is %r)",
                    target.hostname, base.hostname,
                )
            return ""
        return token

    @staticmethod
    def _is_success(status: int, payload: Any) -> bool:
        """Any 2xx is a success unless the body says ``{"success": false}``."""
        return 200 <= status < 300 and not (isinstance(payload, dict) and payload.get("success") is False)

    async def request(
        self,
        path: str,
        method: HttpMethod = HttpMethod.POST,
        body: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
        timeout: Optional[int] = None,
        token: Optional[str] = None,
    ) -> Response:
        """
        Make HTTP request to Max API (through rate limiter)

        Args:
            path: API endpoint path
            method: HTTP method
            body: Request body (for POST)
            params: Query parameters (for GET)
            timeout: Request timeout in seconds
            token: Bot token (overrides instance token)

        Returns:
            Response object
        """
        return await self.rate_limiter.execute(
            self._do_request, path, method, body, params, timeout, token
        )

    async def _do_request(
        self,
        path: str,
        method: HttpMethod = HttpMethod.POST,
        body: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
        timeout: Optional[int] = None,
        token: Optional[str] = None,
    ) -> Response:
        """Internal request implementation (called through rate limiter)"""
        session = await self._get_session()
        # Support both relative paths and absolute URLs
        url = self._resolve_url(path)

        request_builder = RequestBuilder(path, method)
        request_builder.set_token(self._auth_token_for(url, token))

        if body:
            # DEBUG only, clipped: bodies contain message texts and personal data.
            logger.debug("Request body: %s", _clip(body))
            request_builder.set_body(body)

        if params:
            request_builder.set_params(params)

        if timeout:
            request_builder.set_timeout(timeout)
        else:
            request_builder.set_timeout(self.default_timeout)

        request_data = request_builder.build()

        try:
            logger.debug("Request: %s %s", method.value, url)

            async with session.request(
                method=method.value,
                url=url,
                params=request_data.get("params"),
                headers=request_data.get("headers"),
                **({"json": request_data["json"]} if "json" in request_data else {}),
                timeout=aiohttp.ClientTimeout(total=request_data["timeout"]),
            ) as resp:
                response_text = await resp.text()
                logger.debug("Response %s: %s", resp.status, _clip(response_text))

                # Parse the text ourselves: resp.json() refuses a JSON body
                # whose Content-Type header is not application/json.
                response_data = _parse_json(response_text)

                ok = self._is_success(resp.status, response_data)
                response = Response(
                    ok=ok,
                    result=response_data,
                    status_code=resp.status,
                    headers=dict(resp.headers),
                    error=None if ok else f"HTTP {resp.status}",
                )

                if not response.ok:
                    # WARNING, not ERROR: the typed exception raised below is
                    # the error signal; callers decide whether it is fatal.
                    # Only the status and the API error code are logged here;
                    # the body (already logged at DEBUG above) may echo input.
                    logger.warning(
                        "API error %s on %s %s (code=%s)", resp.status, method.value, path, response.code,
                    )
                    self._handle_error(response)

                return response

        except aiohttp.ClientConnectorError as e:
            raise NetworkError(f"Connection error: {e}") from e
        except asyncio.TimeoutError as e:
            raise TimeoutError(
                f"Request timeout ({request_data.get('timeout', '?')}s): {type(e).__name__}"
            ) from e
        except (ApiError, NetworkError):
            raise
        except Exception as e:
            raise NetworkError(f"Request failed: {type(e).__name__}: {e}") from e

    async def request_form(
        self,
        path: str,
        data: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
        timeout: Optional[int] = None,
        token: Optional[str] = None,
    ) -> Response:
        """
        Make form-encoded POST request to Max API (through rate limiter)

        Args:
            path: API endpoint path
            data: Form data
            params: Query parameters
            timeout: Request timeout in seconds
            token: Bot token

        Returns:
            Response object
        """
        return await self.rate_limiter.execute(
            self._do_request_form, path, data, params, timeout, token
        )

    async def _do_request_form(
        self,
        path: str,
        data: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
        timeout: Optional[int] = None,
        token: Optional[str] = None,
    ) -> Response:
        """Internal form request implementation (called through rate limiter)"""
        session = await self._get_session()
        # Support both relative paths and absolute URLs (for callback endpoints)
        url = self._resolve_url(path)

        headers = {"Authorization": self._auth_token_for(url, token)}

        logger.debug("Form request to %s: %s", url, _clip(data))

        try:
            async with session.post(
                url=url,
                data=data,
                params=params,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=timeout or self.default_timeout),
            ) as resp:
                response_text = await resp.text()
                logger.debug("Response %s: %s", resp.status, _clip(response_text))

                response_data = _parse_json(response_text)

                ok = self._is_success(resp.status, response_data)
                response = Response(
                    ok=ok,
                    result=response_data,
                    status_code=resp.status,
                    headers=dict(resp.headers),
                    error=None if ok else f"HTTP {resp.status}",
                )

                if not response.ok:
                    logger.warning("API error %s on POST %s (code=%s)", resp.status, path, response.code)
                    self._handle_error(response)

                return response

        except aiohttp.ClientConnectorError as e:
            raise NetworkError(f"Connection error: {e}") from e
        except asyncio.TimeoutError as e:
            raise TimeoutError("Request timeout: form upload") from e
        except (ApiError, NetworkError):
            raise
        except Exception as e:
            raise NetworkError(f"Request failed: {type(e).__name__}: {e}") from e

    def _handle_error(self, response: Response) -> None:
        """Handle error response"""
        error_msg = response.error or "Unknown error"
        payload = response.result if isinstance(response.result, dict) else {}
        error_msg = payload.get("message") or payload.get("description") or error_msg

        status = response.status_code
        code = response.code
        if status is not None and 200 <= status < 300 and isinstance(code, str):
            # Some methods report a refusal as HTTP 200 with "success": false;
            # there the error code is the only thing that tells what happened.
            status = _STATUS_BY_ERROR_CODE.get(code, status)

        if status == 401:
            raise UnauthorizedError(error_msg, code=response.code, response=response.result)
        elif status == 403:
            raise ForbiddenError(error_msg, code=response.code, response=response.result)
        elif status == 404:
            raise NotFoundError(error_msg, code=response.code, response=response.result)
        elif status == 429:
            retry_after = payload.get("retry_after")
            if retry_after is None:
                headers = {k.lower(): v for k, v in (response.headers or {}).items()}
                retry_after = headers.get("retry-after", 1)
            try:
                retry_after = float(retry_after)
                retry_after = max(0.0, retry_after) if math.isfinite(retry_after) else 1.0
            except (TypeError, ValueError):
                retry_after = 1.0
            raise RetryAfter(error_msg, retry_after=retry_after, code=response.code, response=response.result)
        else:
            raise ApiError(error_msg, code=response.code, response=response.result)

    # ── File upload / download ──────────────────────────────────────────────

    async def upload_file(self, url: str, path: str, upload_type: str) -> str:
        """
        Upload a local file via multipart POST to the URL from /uploads.

        Args:
            url: Upload endpoint URL (from get_upload_url)
            path: Local file path
            upload_type: UploadType value string ("image", "video", etc.)

        Returns:
            Raw response text (JSON for images/files; ``<retval>1</retval>``
            for video/audio, whose token comes from POST /uploads instead)
        """
        from aioscam.utils.media import validate_upload_size

        size = os.path.getsize(path)
        validate_upload_size(upload_type, size)
        basename = _fit_upload_name(os.path.basename(path))
        _, ext = os.path.splitext(basename)
        # Build a reasonable content-type
        mime, _ = mimetypes.guess_type(basename)
        if not mime:
            mime = f"{upload_type}/{ext.lstrip('.') or 'octet-stream'}"

        async def attempt():
            # Each retry needs a newly opened stream and a fresh multipart body.
            with open(path, "rb") as stream:
                form = aiohttp.FormData()
                form.add_field("data", stream, filename=basename, content_type=mime)
                return await self._post_upload(url, form, size)

        return await self.rate_limiter.execute(attempt)

    async def upload_file_buffer(
        self, url: str, buffer: bytes, filename: str, upload_type: str
    ) -> str:
        """
        Upload an in-memory bytes buffer via multipart POST.

        Args:
            url: Upload endpoint URL (from get_upload_url)
            buffer: File content as bytes
            filename: Filename to send (used for content-type detection)
            upload_type: UploadType value string

        Returns:
            Raw response text (see :meth:`upload_file`)
        """
        from aioscam.utils.media import validate_upload_size

        validate_upload_size(upload_type, len(buffer))
        filename = _fit_upload_name(filename)
        mime, _ = mimetypes.guess_type(filename)
        if not mime:
            _, ext = os.path.splitext(filename)
            mime = f"{upload_type}/{ext.lstrip('.') or 'octet-stream'}"

        async def attempt():
            form = aiohttp.FormData()
            form.add_field("data", buffer, filename=filename, content_type=mime)
            return await self._post_upload(url, form, len(buffer))

        return await self.rate_limiter.execute(attempt)

    @staticmethod
    def _upload_timeout(size: int) -> aiohttp.ClientTimeout:
        """
        Deadline for one upload attempt, scaled by payload size.

        aiohttp's default total timeout (300 s) aborts large video/file
        uploads on an ordinary link. We allow at least _MIN_UPLOAD_TIMEOUT and
        otherwise as long as the transfer needs at _MIN_UPLOAD_RATE.
        """
        return aiohttp.ClientTimeout(total=max(_MIN_UPLOAD_TIMEOUT, size / _MIN_UPLOAD_RATE))

    async def _post_upload(self, url: str, form: aiohttp.FormData, size: int = 0) -> str:
        """Check upload-host HTTP errors before exposing a pre-issued media token."""
        session = await self._get_session()
        try:
            # No Authorization header: the upload URL is pre-signed by MAX and
            # may live on another host, which must not see the bot token.
            async with session.post(url, data=form, timeout=self._upload_timeout(size)) as resp:
                raw = await resp.text()
                payload = _parse_json(raw)
                if not self._is_success(resp.status, payload):
                    self._handle_error(Response(
                        ok=False, result=payload, status_code=resp.status,
                        headers=dict(resp.headers), error=f"Upload HTTP {resp.status}",
                    ))
                return raw
        except aiohttp.ClientError as exc:
            raise NetworkError(f"Upload failed: {type(exc).__name__}") from exc
        except asyncio.TimeoutError as exc:
            raise TimeoutError("Media upload timed out") from exc

    async def download_file(
        self,
        path: str,
        url: str,
        token: str,
        *,
        max_bytes: Optional[int] = None,
        timeout: Optional[float] = None,
    ) -> int:
        """
        Download a media file to disk using Bearer token auth.

        The file is streamed in 64 KiB chunks. The destination is opened
        without following a symbolic link in its last path component, so a
        pre-planted link in a shared directory such as /tmp cannot redirect
        the write to another file.

        When the caller doesn't know the final filename yet, prefer
        :meth:`make_temp_file` (an unpredictable name, created atomically).

        Args:
            path: Local path to save file (caller's responsibility to name it)
            url: Media URL (from attachment payload)
            token: Access token (from attachment payload)
            max_bytes: Abort with DownloadTooLargeError once more than this many
                       bytes were received. The file size is controlled by the
                       sender, so set a limit when handling user uploads.
            timeout: Total deadline in seconds (default: aiohttp's 300 s)

        Returns:
            HTTP status code (200 = success)
        """
        headers = {"Authorization": f"Bearer {token}"}
        session = await self._get_session()
        kwargs: Dict[str, Any] = {"timeout": aiohttp.ClientTimeout(total=timeout)} if timeout else {}
        async with session.get(url, headers=headers, **kwargs) as resp:
            if resp.status == 200:
                self._check_declared_size(resp, max_bytes)
                flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
                fd = os.open(path, flags, 0o666)  # final mode still honours the umask
                received = 0
                try:
                    async with aiofiles.open(fd, "wb") as f:
                        async for chunk in resp.content.iter_chunked(64 * 1024):
                            received += len(chunk)
                            if max_bytes is not None and received > max_bytes:
                                raise DownloadTooLargeError(
                                    f"Download exceeded max_bytes={max_bytes}",
                                    hint="raise max_bytes or reject this attachment",
                                )
                            await f.write(chunk)
                except BaseException:
                    # Never leave a truncated file behind.
                    try:
                        os.unlink(path)
                    except OSError:
                        pass
                    raise
            return resp.status

    async def download_file_bytes(
        self,
        url: str,
        token: str,
        *,
        max_bytes: Optional[int] = None,
        timeout: Optional[float] = None,
    ) -> Optional[bytes]:
        """
        Download a media file fully into memory and return raw bytes.

        Use this when you need to process the file immediately (resize, convert,
        read metadata) without touching the filesystem.  For large files or when
        you need to persist the result, prefer download_file() instead.

        Example — process in memory then send back:
            data = await client.download_file_bytes(url, token, max_bytes=20 * 1024 ** 2)
            if data:
                # manipulate `data` (PIL, etc.) …
                result_bytes = process(data)

        Args:
            url: Media URL (from attachment payload)
            token: Access token (from attachment payload)
            max_bytes: Abort with DownloadTooLargeError once more than this many
                       bytes were received. Without a limit a user can make the
                       bot hold a multi-gigabyte attachment in memory.
            timeout: Total deadline in seconds (default: aiohttp's 300 s)

        Returns:
            File content as bytes, or None if download failed
        """
        headers = {"Authorization": f"Bearer {token}"}
        session = await self._get_session()
        kwargs: Dict[str, Any] = {"timeout": aiohttp.ClientTimeout(total=timeout)} if timeout else {}
        async with session.get(url, headers=headers, **kwargs) as resp:
            if resp.status != 200:
                return None
            if max_bytes is None:
                return await resp.read()
            self._check_declared_size(resp, max_bytes)
            chunks, received = [], 0
            async for chunk in resp.content.iter_chunked(64 * 1024):
                received += len(chunk)
                if received > max_bytes:
                    raise DownloadTooLargeError(
                        f"Download exceeded max_bytes={max_bytes}",
                        hint="raise max_bytes or reject this attachment",
                    )
                chunks.append(chunk)
            return b"".join(chunks)

    @staticmethod
    def _check_declared_size(resp: aiohttp.ClientResponse, max_bytes: Optional[int]) -> None:
        """Reject an oversized download up front when Content-Length says so."""
        declared = resp.content_length
        if max_bytes is not None and declared is not None and declared > max_bytes:
            raise DownloadTooLargeError(
                f"Download is {declared} bytes; max_bytes={max_bytes}",
                hint="raise max_bytes or reject this attachment",
            )

    @staticmethod
    def make_temp_file(ext: str = "", directory: Optional[str] = None) -> str:
        """
        Create an empty temp file with an unpredictable name and return its path.

        Unlike :meth:`make_temp_path`, the file is created atomically with
        owner-only permissions (``tempfile.mkstemp``), so another local user
        cannot guess or pre-create it. The caller deletes it when done.

        Example:
            path = AioScamClient.make_temp_file(".jpg")
            try:
                await client.download_file(path, url, token, max_bytes=20 * 1024 ** 2)
                ...
            finally:
                os.unlink(path)
        """
        import tempfile

        fd, path = tempfile.mkstemp(prefix="aioscam_", suffix=ext, dir=directory)
        os.close(fd)
        return path

    @staticmethod
    def make_temp_path(ext: str = "", directory: str = "/tmp") -> str:
        """
        Generate a unique temp file path using datetime with microsecond precision.

        The global rate limiter makes two simultaneous downloads practically
        impossible, and microsecond timestamps make collisions effectively zero.

        The name is predictable and nothing is created on disk. On a host
        shared with other local users prefer :meth:`make_temp_file`.

        Args:
            ext: File extension including dot, e.g. ".jpg" (optional)
            directory: Directory to place the temp file (default /tmp)

        Returns:
            Full path string, e.g. "/tmp/aioscam_20260528_153042_847291.jpg"

        Example:
            path = AioScamClient.make_temp_path(".jpg")
            await client.download_file(path, url, token)
        """
        ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        return os.path.join(directory, f"aioscam_{ts}{ext}")

    # ── End file upload / download ──────────────────────────────────────────

    async def close(self) -> None:
        """Close HTTP session and rate limiter"""
        await self.rate_limiter.stop()
        if self._session and not self._session.closed and self._close_session:
            await self._session.close()

    async def start(self) -> None:
        """Start rate limiter background tasks"""
        await self.rate_limiter.start()

    async def __aenter__(self) -> "AioScamClient":
        await self.start()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        await self.close()
