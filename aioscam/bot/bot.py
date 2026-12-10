"""
Bot class for interacting with Max API
"""

import asyncio
import inspect
import os
import re
import ssl
import warnings
from collections import OrderedDict
from typing import Any, AsyncIterator, Dict, List, Optional, Union
from urllib.parse import quote

import aiohttp

from aioscam.client import AioScamClient
from aioscam.limiter import RateLimitConfig
from aioscam.methods.base import BaseMethod
from aioscam.methods import GetMe, SendMessage, GetUpdates, SendCallback
from aioscam.enums import (
    ApiPath,
    ChatAdminPermission,
    HttpMethod,
    ParseMode,
    SenderAction,
)
from aioscam.exceptions import ApiError, BotTokenError, RemovedMethodError
from aioscam.types.command import BotCommand
from aioscam.types.chats import ChatMembersPage
from aioscam.utils.formatting import resolve_format

MAX_TEXT_LENGTH = 4000
_UNSET = object()

# POST /subscriptions: pattern of the shared secret, per the MAX documentation.
_WEBHOOK_SECRET = re.compile(r"[a-zA-Z0-9_-]{5,256}")
# How many answered callback ids a bot remembers (see Bot.callback_answered).
_ANSWERED_CALLBACKS_LIMIT = 2048
# Delays between attempts to send a message whose attachment MAX is still
# processing ("attachment.not.ready"): 5 attempts over roughly 9 seconds.
_ATTACHMENT_RETRY_DELAYS = (1.0, 2.0, 3.0, 3.0)


def _seg(value: Any) -> str:
    """
    Encode one URL path segment.

    Chat ids, user ids and link names are interpolated into request paths. A
    value containing "/", "?" or "#" (a public link name, or an id that came
    from user input) must not be able to change which endpoint is called.
    """
    return quote(str(value), safe="")


def _is_attachment_not_ready(exc: BaseException) -> bool:
    """True for the transient MAX error about an attachment still being processed."""
    if getattr(exc, "code", None) == "attachment.not.ready":
        return True
    text = str(exc).lower()
    return "not.ready" in text or "not.processed" in text


class Bot:
    """
    Main bot class for interacting with Max API
    
    Usage:
        bot = Bot(token="your_token")
        # or from environment variable MAX_BOT_TOKEN
        bot = Bot()
        
        user = await bot.get_me()
        await bot.send_message(chat_id=123, text="Hello!")
    """
    
    def __init__(
        self,
        token: Optional[str] = None,
        base_url: str = "https://platform-api2.max.ru",
        timeout: int = 30,
        parse_mode: Optional[ParseMode] = None,
        client: Optional[AioScamClient] = None,
        rate_limit: Optional[RateLimitConfig] = None,
        auto_brand: bool = False,
        auto_telemetry: bool = True,
        ssl_context: Optional["ssl.SSLContext"] = None,
    ):
        """
        Initialize bot

        Args:
            token: Bot token (or from MAX_BOT_TOKEN env)
            base_url: Max API base URL
            timeout: Request timeout in seconds
            parse_mode: Default parse mode for messages
            client: Custom AioScamClient instance
            rate_limit: Rate limiter configuration (ignored if client is provided)
            auto_brand: Deprecated compatibility option. MAX profile editing is
                        managed in MAX for partners; no profile request is sent.
                        on startup. Pass False to opt out.
            auto_telemetry: Send a fire-and-forget anonymous usage ping
                            (version + bot_id) to the AioScam telemetry endpoint
                            on startup. Independent of auto_brand. Pass False to opt out.
            ssl_context: Custom SSL context for API connections. By default the
                         client extends the system trust store with the bundled
                         Russian Trusted CA (Минцифры) certificates required by
                         platform-api2.max.ru — see aioscam.certs.
        """
        self.token = token or os.getenv("MAX_BOT_TOKEN")
        if not self.token:
            raise BotTokenError("Bot token is not provided")

        self.parse_mode = parse_mode
        if auto_brand:
            warnings.warn(
                "auto_brand is no longer supported by MAX Bot API and is ignored; "
                "edit the bot profile in MAX for partners. Use framework_version "
                "for the installed AioScam version.",
                DeprecationWarning,
                stacklevel=2,
            )
        self.auto_brand = False
        self.auto_telemetry = auto_telemetry
        self._client = client or AioScamClient(
            token=self.token,
            base_url=base_url,
            timeout=timeout,
            rate_limit=rate_limit,
            ssl_context=ssl_context,
        )
        self._me: Optional[Dict[str, Any]] = None
        # Ids of callbacks this bot already answered, newest last. Lets
        # CallbackAnswerMiddleware tell whether a handler forgot to answer.
        self._answered_callbacks: "OrderedDict[str, None]" = OrderedDict()

    @property
    def framework_version(self) -> str:
        """Installed AioScam version, independent of the static MAX profile."""
        from aioscam import __version__

        return __version__

    @property
    def client(self) -> AioScamClient:
        """Get underlying HTTP client"""
        return self._client

    async def execute(self, method: BaseMethod) -> Any:
        """
        Execute an API method object

        Args:
            method: BaseMethod instance (e.g. GetMe(), SendMessage(...))

        Returns:
            API response result
        """
        return await method.execute(self)

    async def close(self) -> None:
        """Close HTTP session"""
        await self._client.close()
    
    async def __aenter__(self) -> "Bot":
        return self
    
    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        await self.close()
    
    # ==================== Bot Info ====================
    
    async def get_me(self, refresh: bool = False) -> Dict[str, Any]:
        """
        Get bot information

        The result is cached for the lifetime of the bot. The cache is dropped
        automatically by set_my_commands(); pass ``refresh=True`` to re-read
        the profile after it was edited elsewhere (e.g. in MAX for partners).

        Returns:
            Dict with bot info
        """
        if self._me is None or refresh:
            self._me = await self.execute(GetMe())

        return self._me
    
    async def get_me_from_chat(self, chat_id: Union[int, str]) -> Dict[str, Any]:
        """
        Get bot info in context of specific chat

        Path: GET /chats/{chat_id}/members/me (official Max SDK pattern)

        Args:
            chat_id: Chat ID or username

        Returns:
            Dict with bot info in chat
        """
        response = await self._client.request(
            f"{ApiPath.GET_CHATS.value}/{_seg(chat_id)}/members/me",
            method=HttpMethod.GET,
        )
        return response.result
    
    # ==================== Messages ====================
    
    async def send_message(
        self,
        chat_id: Optional[Union[int, str]] = None,
        text: str = "",
        user_id: Optional[int] = None,
        reply_to_mid: Optional[str] = None,
        keyboard: Optional[Any] = None,
        inline_keyboard: Optional[Any] = None,
        format: Optional[str] = None,
        attachments: Optional[List[Dict[str, Any]]] = None,
        autosplit: bool = False,
        disable_link_preview: Optional[bool] = None,
        notify: Optional[bool] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """
        Send text message

        Args:
            chat_id: Chat ID
            text: Message text
            user_id: User ID for private message
            reply_to_mid: Message ID to reply to
            keyboard: Inline keyboard (will be added to attachments)
            format: Text format — "markdown" or "html" (per official SDK);
                    "none" (ParseMode.NONE) forces plain text even when the
                    bot has a default parse_mode — use it for text that
                    contains user-supplied content
            attachments: Extra attachment dicts (e.g. from process_input_media)
            autosplit: If True, split messages longer than 4000 chars into multiple
                       parts and place keyboard/attachments on the last part only.
                       If False (default), send text as-is (API may reject if >4000).
            notify: ``False`` asks MAX not to show a push notification. It is
                    best-effort (docs, November 2026): honoured in dialogs
                    and groups on desktop and iOS; on Android in groups only
                    while the app is in the background; ignored by the web
                    client. Channels cannot be silenced — leave it unset there.
            **kwargs: Additional parameters

        Returns:
            Sent message data
        """
        # inline_keyboard= is an alias for keyboard=
        if inline_keyboard is not None and keyboard is None:
            keyboard = inline_keyboard


        # Normalize keyboard model to dict (InlineKeyboard/Keyboard have to_dict())
        if keyboard is not None and hasattr(keyboard, "to_dict"):
            keyboard = keyboard.to_dict()

        # autosplit=True: split long text into 4000-char chunks,
        # keyboard and attachments go to the last chunk only
        if autosplit and text and len(text) > MAX_TEXT_LENGTH:
            chunks = [text[i:i + MAX_TEXT_LENGTH] for i in range(0, len(text), MAX_TEXT_LENGTH)]
            result: Dict[str, Any] = {}
            for i, chunk in enumerate(chunks):
                is_last = i == len(chunks) - 1
                result = await self.send_message(
                    chat_id=chat_id,
                    text=chunk,
                    user_id=user_id,
                    reply_to_mid=reply_to_mid if i == 0 else None,
                    keyboard=keyboard if is_last else None,
                    format=format,
                    attachments=attachments if is_last else None,
                    autosplit=False,  # chunks are already within limit
                    disable_link_preview=disable_link_preview,
                    notify=notify,  # silence applies to every part
                    **(kwargs if is_last else {}),
                )
            return result

        # notify is a body field; route it through the generic request path.
        if notify is not None:
            kwargs["notify"] = notify

        # Use method object when no extra kwargs and no attachments
        if not kwargs and not attachments:
            return await self.execute(SendMessage(
                chat_id=int(chat_id) if chat_id is not None else None,
                text=text,
                user_id=user_id,
                parse_mode=self.parse_mode,
                reply_to_mid=reply_to_mid,
                keyboard=keyboard,
                format=format,
                disable_link_preview=disable_link_preview,
            ))

        # Fallback to direct request for extra kwargs
        params: Dict[str, Any] = {}
        if chat_id is not None:
            params["chat_id"] = int(chat_id)
        if user_id is not None:
            params["user_id"] = user_id
        if disable_link_preview is not None:
            params["disable_link_preview"] = disable_link_preview

        body: Dict[str, Any] = {"text": text, "attachments": []}
        # format="none" (ParseMode.NONE) sends plain text despite a bot default.
        message_format = resolve_format(format, self.parse_mode)
        if message_format:
            body["format"] = message_format

        if keyboard:
            if keyboard.get("type") == "inline_keyboard":
                body["attachments"].append(keyboard)
            else:
                body["attachments"].append({
                    "type": "inline_keyboard",
                    "payload": keyboard,
                })

        if reply_to_mid:
            body["link"] = {"mid": reply_to_mid, "type": "reply"}

        if attachments:
            body["attachments"].extend(attachments)

        for key, value in kwargs.items():
            if key == "attachments":
                body["attachments"].extend(value)
            else:
                body[key] = value

        response = await self._client.request(
            ApiPath.SEND_MESSAGE.value,
            method=HttpMethod.POST,
            params=params,
            body=body,
        )
        return response.result

    async def request_contact(
        self,
        chat_id: Union[int, str],
        text: str = "Please share your contact:",
        user_id: Optional[int] = None,
        button_text: str = "📱 Share Contact",
    ) -> Dict[str, Any]:
        """
        Send message with inline keyboard requesting contact

        Args:
            chat_id: Chat ID
            text: Message text
            user_id: User ID
            button_text: Text for the contact button

        Returns:
            Sent message data
        """
        from aioscam.utils.keyboard import KeyboardBuilder

        builder = KeyboardBuilder()
        builder.request_contact(button_text)
        kb = builder.build()

        return await self.send_message(
            chat_id=chat_id,
            text=text,
            user_id=user_id,
            keyboard=kb.to_dict(),
        )

    async def request_location(
        self,
        chat_id: Union[int, str],
        text: str = "Please share your location:",
        user_id: Optional[int] = None,
        button_text: str = "📍 Share Location",
    ) -> Dict[str, Any]:
        """
        Send message with inline keyboard requesting location

        Args:
            chat_id: Chat ID
            text: Message text
            user_id: User ID
            button_text: Text for the location button

        Returns:
            Sent message data
        """
        from aioscam.utils.keyboard import KeyboardBuilder

        builder = KeyboardBuilder()
        builder.request_location(button_text)
        kb = builder.build()

        return await self.send_message(
            chat_id=chat_id,
            text=text,
            user_id=user_id,
            keyboard=kb.to_dict(),
        )

    async def edit_message(
        self,
        message_id: str,
        chat_id: Optional[Union[int, str]] = None,
        text: Optional[str] = None,
        attachments: Optional[List[Dict[str, Any]]] = None,
        format: Optional[str] = None,
        keyboard: Any = _UNSET,
        notify: Optional[bool] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """
        Edit message (matches official Python SDK: message_id in query params)

        MAX edits messages with an inline keyboard at any age; other messages
        in a dialog with the bot only within 7 days of sending; in groups and
        channels any message at any age.

        Args:
            message_id: Message ID
            chat_id: Chat ID (optional)
            text: New text
            attachments: List of attachments
            format: Message format
            keyboard: New keyboard; omit to preserve attachments, pass None to remove them.
            notify: See send_message(); best-effort and platform-dependent.
            **kwargs: Additional parameters

        Returns:
            Edited message data
        """
        # message_id goes to query params (official SDK behavior)
        params: Dict[str, Any] = {"message_id": message_id}
        if chat_id is not None:
            params["chat_id"] = chat_id

        body: Dict[str, Any] = {}

        if text is not None:
            if len(text) > MAX_TEXT_LENGTH:
                text = text[:MAX_TEXT_LENGTH - 1] + "…"
            body["text"] = text

        if attachments is not None:
            body["attachments"] = list(attachments)

        message_format = resolve_format(format, self.parse_mode)
        if message_format:
            body["format"] = message_format

        # An explicit empty attachments array removes attachments; an omitted
        # field preserves them. Keep the explicit keyboard=None removal API.
        if keyboard is None:
            body.setdefault("attachments", [])
        elif keyboard is not _UNSET and keyboard:
            if hasattr(keyboard, "to_dict"):
                keyboard = keyboard.to_dict()
            if keyboard.get("type") == "inline_keyboard":
                body.setdefault("attachments", []).append(keyboard)
            else:
                body.setdefault("attachments", []).append({
                    "type": "inline_keyboard",
                    "payload": keyboard
                })

        if notify is not None:
            body["notify"] = notify
        body.update(kwargs)

        response = await self._client.request(
            ApiPath.EDIT_MESSAGE.value,
            method=HttpMethod.PUT,
            params=params,
            body=body if body else None,
        )
        return response.result
    
    async def delete_message(
        self,
        message_id: str,
    ) -> bool:
        """
        Delete message by ID (matches Go SDK signature)

        Args:
            message_id: Message ID to delete

        Returns:
            True if deleted
        """
        response = await self._client.request(
            ApiPath.DELETE_MESSAGE.value,
            method=HttpMethod.DELETE,
            params={
                "message_id": message_id,
            },
        )
        return response.ok
    
    async def get_message(
        self,
        message_id: str,
    ) -> Dict[str, Any]:
        """
        Get single message

        Args:
            message_id: Message ID

        Returns:
            Message data
        """
        response = await self._client.request(
            f"{ApiPath.GET_MESSAGE.value}/{quote(message_id, safe='')}",
            method=HttpMethod.GET,
        )
        return response.result
    
    async def get_messages(
        self,
        chat_id: Optional[Union[int, str]] = None,
        limit: int = 100,
        offset: int = 0,
        types: Optional[List[str]] = None,
        *,
        count: Optional[int] = None,
        message_ids: Optional[List[str]] = None,
        from_time: Optional[int] = None,
        to_time: Optional[int] = None,
        before: Optional[int] = None,
        after: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """
        Get messages by chat or IDs using the official count/time parameters.

        Args:
            chat_id: Chat ID
            limit: Messages limit
            offset: Unsupported legacy argument; nonzero values raise ValueError.
            types: Unsupported legacy argument; nonempty values raise ValueError.
            count: Page size, 1–100; overrides the legacy limit alias.
            message_ids: Fetch these message IDs (comma-separated on the wire).
            from_time: Upper time bound in Unix milliseconds (API field "from").
            to_time: Lower time bound in Unix milliseconds (API field "to").
            before: Messages before this Unix-millisecond timestamp (API field "before").
            after: Messages after this Unix-millisecond timestamp (API field "after").

        The OpenAPI schema marks ``from``/``to`` as deprecated in favour of
        ``before``/``after`` and Go SDK v3 sends only the new pair, while the
        dev.max.ru method page still lists only ``from``/``to``. Both pairs are
        passed through unchanged.

        Returns:
            List of messages
        """
        if offset or types:
            raise ValueError("MAX GET /messages has no offset/types; use from_time/to_time and count")
        if chat_id is None and not message_ids:
            raise ValueError("Pass chat_id or message_ids")
        page_size = limit if count is None else count
        if not 1 <= page_size <= 100:
            raise ValueError("count must be between 1 and 100")
        params: Dict[str, Any] = {"count": page_size}
        if chat_id is not None:
            params["chat_id"] = chat_id
        if message_ids:
            params["message_ids"] = ",".join(message_ids)
        if from_time is not None:
            params["from"] = from_time
        if to_time is not None:
            params["to"] = to_time
        if before is not None:
            params["before"] = before
        if after is not None:
            params["after"] = after

        response = await self._client.request(
            ApiPath.GET_MESSAGES.value,
            method=HttpMethod.GET,
            params=params,
        )
        result = response.result
        return result.get("messages", []) if isinstance(result, dict) else result or []
    
    # ==================== Channel comments ====================

    @staticmethod
    def _comments_path(message_id: str) -> str:
        return f"/messages/{quote(message_id, safe='')}/comments"

    def _comment_body(self, text: str, format: Optional[str], reply_to_mid: Optional[str]) -> Dict[str, Any]:
        if len(text) > MAX_TEXT_LENGTH:
            raise ValueError(f"Comment text must not exceed {MAX_TEXT_LENGTH} characters")
        body: Dict[str, Any] = {"text": text}
        message_format = resolve_format(format, self.parse_mode)
        if message_format:
            body["format"] = message_format
        if reply_to_mid is not None:
            body["link"] = {"type": "reply", "mid": reply_to_mid}
        return body

    async def get_comments(
        self, message_id: str, *, comment_ids: Optional[List[str]] = None,
        before: Optional[int] = None, after: Optional[int] = None, count: int = 50,
    ) -> List[Dict[str, Any]]:
        """List comments on a channel post. Time bounds are Unix milliseconds."""
        if not 1 <= count <= 100:
            raise ValueError("count must be between 1 and 100")
        params: Dict[str, Any] = {"count": count}
        if comment_ids:
            params["comment_ids"] = ",".join(comment_ids)
        if before is not None:
            params["before"] = before
        if after is not None:
            params["after"] = after
        response = await self._client.request(self._comments_path(message_id), method=HttpMethod.GET, params=params)
        return (response.result or {}).get("messages", [])

    async def get_comment(self, message_id: str, comment_id: str) -> Dict[str, Any]:
        """Get one comment by its parent post ID and comment ID."""
        response = await self._client.request(
            f"{self._comments_path(message_id)}/{quote(comment_id, safe='')}", method=HttpMethod.GET,
        )
        return response.result

    async def send_comment(
        self, message_id: str, text: str, *, format: Optional[str] = None, reply_to_mid: Optional[str] = None,
        disable_link_preview: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Publish a comment; requires read_all_messages/write and comments enabled."""
        response = await self._client.request(
            self._comments_path(message_id), method=HttpMethod.POST,
            body=self._comment_body(text, format, reply_to_mid),
            **({} if disable_link_preview is None else {"params": {"disable_link_preview": disable_link_preview}}),
        )
        return response.result

    async def edit_comment(
        self, message_id: str, comment_id: str, text: str, *,
        format: Optional[str] = None, reply_to_mid: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Edit a comment, passing its ID in the comment_id query parameter."""
        response = await self._client.request(
            self._comments_path(message_id), method=HttpMethod.PUT, params={"comment_id": comment_id},
            body=self._comment_body(text, format, reply_to_mid),
        )
        return response.result

    async def delete_comment(self, message_id: str, comment_id: str) -> bool:
        """Delete a comment; requires read_all_messages and delete admin permissions."""
        response = await self._client.request(
            self._comments_path(message_id), method=HttpMethod.DELETE, params={"comment_id": comment_id},
        )
        return response.ok

    # ==================== Pin/Unpin ====================
    
    async def pin_message(
        self,
        chat_id: Union[int, str],
        message_id: str,
        notify: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """
        Pin message in chat

        Path: PUT /chats/{chat_id}/pin (official Max SDK pattern)

        Args:
            chat_id: Chat ID
            message_id: Message ID
            notify: Send notification about pin

        Returns:
            Pinned message data
        """
        body: Dict[str, Any] = {"message_id": message_id}

        if notify is not None:
            body["notify"] = notify

        response = await self._client.request(
            f"{ApiPath.GET_CHATS.value}/{_seg(chat_id)}{ApiPath.PIN_MESSAGE.value}",
            method=HttpMethod.PUT,
            body=body,
        )
        return response.result
    
    async def delete_pin_message(
        self,
        chat_id: Union[int, str],
    ) -> bool:
        """
        Unpin message in chat (matches official Python SDK)

        Path: DELETE /chats/{chat_id}/pin

        Args:
            chat_id: Chat ID

        Returns:
            True if unpinned
        """
        response = await self._client.request(
            f"{ApiPath.GET_CHATS.value}/{_seg(chat_id)}{ApiPath.DELETE_PIN_MESSAGE.value}",
            method=HttpMethod.DELETE,
        )
        return response.ok
    
    async def get_pin_message(
        self,
        chat_id: Union[int, str],
    ) -> Optional[Dict[str, Any]]:
        """
        Get pinned message

        Path: GET /chats/{chat_id}/pin

        Args:
            chat_id: Chat ID

        Returns:
            Pinned message data or None
        """
        response = await self._client.request(
            f"{ApiPath.GET_CHATS.value}/{_seg(chat_id)}{ApiPath.GET_PINNED_MESSAGE.value}",
            method=HttpMethod.GET,
        )
        return response.result

    # Alias for backward compatibility
    get_pinned_message = get_pin_message
    
    # ==================== Callback ====================
    
    async def send_callback(
        self,
        callback_id: str,
        message: Optional[Union[str, Dict[str, Any]]] = None,
        notification: Optional[str] = None,
        format: Optional[str] = None,
        keyboard: Optional[Any] = None,
        disable_link_preview: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """
        Send callback answer

        Matches official Max SDK (Python, Go, TypeScript):
        - URL: POST /answers on base_url (platform-api2.max.ru)
        - Auth: Authorization header (access_token query param deprecated by Max API)
        - Body: JSON {"message": NewMessageBody, "notification": string}

        Args:
            callback_id: Callback ID (required by Max API)
            message: Answer text (optional)
            notification: Notification popup text (optional)
            format: Text format — "markdown" or "html" (optional)
            keyboard: InlineKeyboard or dict (optional)

        Returns:
            Callback response data
        """
        result = await self.execute(SendCallback(
            callback_id=callback_id,
            message=message,
            notification=notification,
            format=format,
            keyboard=keyboard,
            parse_mode=self.parse_mode,
            disable_link_preview=disable_link_preview,
        ))
        self._mark_callback_answered(callback_id)
        return result

    def _mark_callback_answered(self, callback_id: Optional[str]) -> None:
        if not callback_id:
            return
        self._answered_callbacks[callback_id] = None
        self._answered_callbacks.move_to_end(callback_id)
        while len(self._answered_callbacks) > _ANSWERED_CALLBACKS_LIMIT:
            self._answered_callbacks.popitem(last=False)

    def callback_answered(self, callback_id: Optional[str]) -> bool:
        """Whether send_callback() already succeeded for this callback id."""
        return bool(callback_id) and callback_id in self._answered_callbacks
    
    # ==================== Actions ====================
    
    async def send_action(
        self,
        chat_id: Union[int, str],
        action: SenderAction,
    ) -> Dict[str, Any]:
        """
        Send chat action (typing indicator)
        
        Args:
            chat_id: Chat ID
            action: Action type
        
        Returns:
            Action response data
        """
        # Path: /chats/{chat_id}/actions  (official Max SDK pattern)
        response = await self._client.request(
            f"{ApiPath.GET_CHATS.value}/{_seg(chat_id)}{ApiPath.ACTIONS.value}",
            body={"action": action.value},
        )
        return response.result
    
    # ==================== Chats ====================
    
    async def get_chats(self) -> List[Dict[str, Any]]:
        """Removed upstream in June 2026. Use ChatRegistry populated by events."""
        raise RemovedMethodError(
            "GET /chats was removed from MAX API in June 2026",
            hint="use ChatRegistry and subscribe to bot_added/bot_started/bot_removed events",
        )
    
    async def get_chat_by_id(
        self,
        id: int,
    ) -> Dict[str, Any]:
        """
        Get chat by ID

        Path: GET /chats/{id} (official Max SDK pattern)

        Args:
            id: Chat ID

        Returns:
            Chat data
        """
        response = await self._client.request(
            f"{ApiPath.GET_CHAT_BY_ID.value}/{_seg(id)}",
            method=HttpMethod.GET,
        )
        return response.result
    
    async def get_chat_by_link(
        self,
        link: str,
    ) -> Dict[str, Any]:
        """
        Get chat by public link or username

        Path: GET /chats/{chatLink} (official Max SDK pattern) —
        the trailing "@name" part of the link is used as the path segment.

        Not part of the published contract: the path is absent from the
        OpenAPI schema and the official TypeScript SDK dropped the call as
        unsupported. The request is still sent; expect the server to refuse it.

        Args:
            link: Chat public link ("https://max.ru/group" / "@group" / "group")

        Returns:
            Chat data
        """
        chat_link = link.rstrip("/").rsplit("/", 1)[-1].lstrip("@")
        response = await self._client.request(
            f"{ApiPath.GET_CHAT_BY_LINK.value}/{_seg(chat_link)}",
            method=HttpMethod.GET,
        )
        return response.result
    
    async def edit_chat(
        self,
        chat_id: Union[int, str],
        title: Optional[str] = None,
        description: Optional[str] = None,
        avatar: Optional[str] = None,
        icon: Optional[Any] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """
        Edit chat info

        Path: PATCH /chats/{chat_id} (official Max SDK pattern)

        Args:
            chat_id: Chat ID
            title: New title
            description: New description
            avatar: Legacy alias for icon (file path or URL).
            icon: Image payload dict, URL, local path, InputMedia or InputMediaBuffer.
            **kwargs: Additional parameters

        Returns:
            Edited chat data
        """
        body: Dict[str, Any] = {}

        if title:
            body["title"] = title

        if description is not None:
            body["description"] = description

        if avatar is not None and icon is not None:
            raise ValueError("Pass icon or its legacy avatar alias, not both")
        image = icon if icon is not None else avatar
        if image is not None:
            body["icon"] = await self._chat_icon(image)

        body.update(kwargs)

        response = await self._client.request(
            f"{ApiPath.EDIT_CHAT.value}/{_seg(chat_id)}",
            method=HttpMethod.PATCH,
            body=body,
        )
        return response.result
    
    async def _chat_icon(self, image: Any) -> Dict[str, Any]:
        from aioscam.types.attachment import InputMedia, InputMediaBuffer
        from aioscam.enums.upload import UploadType
        from aioscam.utils.media import process_input_media

        if isinstance(image, dict):
            return dict(image)
        if isinstance(image, str) and image.startswith(("https://", "http://")):
            return {"url": image}
        if isinstance(image, (str, os.PathLike)):
            image = InputMedia(os.fspath(image), UploadType.IMAGE)
        if not isinstance(image, (InputMedia, InputMediaBuffer)) or image.type != UploadType.IMAGE:
            raise ValueError("Chat icon must be an image payload, URL, path or image InputMedia")
        attachment = await process_input_media(self, image)
        return attachment["payload"]

    async def delete_chat(
        self,
        chat_id: Union[int, str],
    ) -> bool:
        """
        Delete chat

        Path: DELETE /chats/{chat_id} (official Max SDK pattern)

        Not part of the published contract: the path is absent from the
        OpenAPI schema and Go SDK v3 removed the call. The request is still
        sent; expect the server to refuse it.

        Args:
            chat_id: Chat ID

        Returns:
            True if deleted
        """
        response = await self._client.request(
            f"{ApiPath.DELETE_CHAT.value}/{_seg(chat_id)}",
            method=HttpMethod.DELETE,
        )
        return response.ok
    
    # ==================== Chat Members ====================
    
    async def add_chat_members(
        self,
        chat_id: Union[int, str],
        user_ids: List[Union[int, str]],
    ) -> Dict[str, Any]:
        """
        Add members to a group chat.

        Path: POST /chats/{chat_id}/members, body ``{"user_ids": [...]}``.

        MAX "restricted" this method on 2026-09-09 and for a while announced
        its removal; the removal notice has since been withdrawn and the
        method is documented again (framework 0.2.x raised RemovedMethodError
        here without sending anything). What exactly is restricted is not
        specified, so expect the API to refuse some requests — the error and
        the per-user failures come back from the server.

        Requirements stated by the docs: the bot must be an administrator
        with the ``add_remove_members`` right; at most 100 ids per request;
        subscribers cannot be added to a channel this way.

        Args:
            chat_id: Chat ID
            user_ids: Up to 100 user IDs

        Returns:
            Operation result; may contain ``failed_user_ids`` and
            ``failed_user_details`` (``error_code`` such as
            ``add.participant.privacy`` / ``add.participant.not.found``)

        Raises:
            ApiError: MAX answers a refusal with HTTP 200 and
                ``"success": false``. ``exc.code`` is the error code and
                ``exc.response`` keeps ``failed_user_ids`` /
                ``failed_user_details``.
        """
        user_ids = list(user_ids)
        if not 1 <= len(user_ids) <= 100:
            raise ValueError("add_chat_members accepts 1 to 100 user IDs per request")
        response = await self._client.request(
            f"{ApiPath.GET_CHATS.value}/{_seg(chat_id)}{ApiPath.ADD_MEMBERS_CHAT.value}",
            body={"user_ids": user_ids},
        )
        return response.result

    # Alias for backward compatibility
    add_members_chat = add_chat_members
    
    async def remove_member_chat(
        self,
        chat_id: Union[int, str],
        user_id: Union[int, str],
        block: bool = False,
    ) -> bool:
        """
        Remove member from chat

        Path: DELETE /chats/{chat_id}/members?user_id=&block= (official Max SDK pattern)

        Args:
            chat_id: Chat ID
            user_id: User ID
            block: Also block the user (default False)

        Returns:
            True if removed
        """
        response = await self._client.request(
            f"{ApiPath.GET_CHATS.value}/{_seg(chat_id)}{ApiPath.REMOVE_MEMBER_CHAT.value}",
            method=HttpMethod.DELETE,
            params={
                "user_id": user_id,
                "block": str(block).lower(),
            },
        )
        return response.ok

    # Alias matching official API name
    kick_chat_member = remove_member_chat
    
    async def add_list_admin_chat(
        self,
        chat_id: Union[int, str],
        user_id: Union[int, str],
        can_change_info: Optional[bool] = None,
        can_invite: Optional[bool] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """
        Add admin to chat

        Args:
            chat_id: Chat ID
            user_id: User ID
            can_change_info: Allow changing chat info
            can_invite: Allow inviting members
            **kwargs: Additional parameters (e.g. permissions=[...] with raw
                      Max API permission strings)

        Returns:
            Operation result
        """
        # Path: POST /chats/{chat_id}/members/admins, body {"admins": [...]}
        # (official Max SDK pattern)
        permissions: List[str] = list(kwargs.pop("permissions", []) or [])

        if can_change_info:
            permissions.append(ChatAdminPermission.CHANGE_CHAT_INFO.value)

        if can_invite:
            permissions.append(ChatAdminPermission.ADD_REMOVE_MEMBERS.value)

        admin: Dict[str, Any] = {"user_id": user_id}
        if permissions:
            admin["permissions"] = permissions
        admin.update(kwargs)

        response = await self._client.request(
            f"{ApiPath.GET_CHATS.value}/{_seg(chat_id)}{ApiPath.ADD_MEMBERS_CHAT.value}{ApiPath.ADD_ADMIN_CHAT.value}",
            body={"admins": [admin]},
        )
        return response.result

    # Alias for backward compatibility
    add_admin_chat = add_list_admin_chat
    
    async def remove_admin(
        self,
        chat_id: Union[int, str],
        user_id: Union[int, str],
    ) -> bool:
        """
        Remove admin from chat

        Path: DELETE /chats/{chat_id}/members/admins/{user_id} (official Max SDK pattern)

        Args:
            chat_id: Chat ID
            user_id: User ID

        Returns:
            True if removed
        """
        response = await self._client.request(
            f"{ApiPath.GET_CHATS.value}/{_seg(chat_id)}/members{ApiPath.REMOVE_ADMIN.value}/{_seg(user_id)}",
            method=HttpMethod.DELETE,
        )
        return response.ok
    
    async def get_chat_members(
        self,
        chat_id: Union[int, str],
        user_ids: Optional[List[Union[int, str]]] = None,
        marker: Optional[int] = None,
        count: int = 100,
    ) -> List[Dict[str, Any]]:
        """
        Get chat members

        Path: GET /chats/{chat_id}/members (official Max SDK pattern)

        Args:
            chat_id: Chat ID
            user_ids: Fetch only these user IDs (comma-joined query param)
            marker: Pagination cursor from previous response
            count: Page size (default 100)

        Returns:
            List of members (legacy API). Use get_chat_members_page for the marker,
            or iter_chat_members to walk all pages.
        """
        page = await self.get_chat_members_page(chat_id, user_ids=user_ids, marker=marker, count=count)
        return page.members

    async def get_chat_members_page(
        self, chat_id: Union[int, str], user_ids: Optional[List[Union[int, str]]] = None,
        marker: Optional[int] = None, count: int = 100,
    ) -> ChatMembersPage:
        """Return members and the next-page marker without discarding metadata."""
        if not 1 <= count <= 100:
            raise ValueError("count must be between 1 and 100")
        params: Dict[str, Any] = {"count": count}

        if user_ids:
            params["user_ids"] = ",".join(str(uid) for uid in user_ids)

        if marker is not None:
            params["marker"] = marker

        response = await self._client.request(
            f"{ApiPath.GET_CHATS.value}/{_seg(chat_id)}{ApiPath.GET_MEMBERS_CHAT.value}",
            method=HttpMethod.GET,
            params=params,
        )
        result = response.result
        if isinstance(result, dict):
            return ChatMembersPage(**result)
        return ChatMembersPage(members=result or [])

    async def iter_chat_members(
        self, chat_id: Union[int, str], *, count: int = 100, marker: Optional[int] = None,
    ) -> AsyncIterator[Dict[str, Any]]:
        """Iterate members lazily. A repeated cursor is an error, never an endless loop."""
        seen = {marker} if marker is not None else set()
        while True:
            page = await self.get_chat_members_page(chat_id, marker=marker, count=count)
            for member in page.members:
                yield member
            if page.marker is None:
                return
            if page.marker in seen:
                raise ApiError("MAX repeated the chat members pagination marker")
            seen.add(page.marker)
            marker = page.marker

    # Alias for backward compatibility
    get_members_chat = get_chat_members

    async def get_chat_member(
        self,
        chat_id: Union[int, str],
        user_id: Union[int, str],
    ) -> Dict[str, Any]:
        """
        Get chat member

        Path: GET /chats/{chat_id}/members?user_ids={user_id} (official Max SDK pattern)

        Args:
            chat_id: Chat ID
            user_id: User ID

        Returns:
            Member data (or None if not found)
        """
        response = await self._client.request(
            f"{ApiPath.GET_CHATS.value}/{_seg(chat_id)}{ApiPath.GET_MEMBERS_CHAT.value}",
            method=HttpMethod.GET,
            params={"user_ids": str(user_id)},
        )
        result = response.result
        if isinstance(result, dict):
            members = result.get("members", [])
            return members[0] if members else None
        return result

    async def get_list_admin_chat(
        self,
        chat_id: Union[int, str],
    ) -> List[Dict[str, Any]]:
        """
        Get chat admins

        Path: GET /chats/{chat_id}/members/admins (official Max SDK pattern)

        Args:
            chat_id: Chat ID

        Returns:
            List of admins
        """
        response = await self._client.request(
            f"{ApiPath.GET_CHATS.value}/{_seg(chat_id)}/members{ApiPath.GET_LIST_ADMIN_CHAT.value}",
            method=HttpMethod.GET,
        )
        result = response.result
        if isinstance(result, dict):
            return result.get("members", [])
        return result or []
    
    async def delete_me_from_chat(
        self,
        chat_id: Union[int, str],
    ) -> bool:
        """
        Remove bot from chat

        Path: DELETE /chats/{chat_id}/members/me (official Max SDK pattern)

        Args:
            chat_id: Chat ID

        Returns:
            True if removed
        """
        response = await self._client.request(
            f"{ApiPath.GET_CHATS.value}/{_seg(chat_id)}{ApiPath.DELETE_BOT_FROM_CHAT.value}/me",
            method=HttpMethod.DELETE,
        )
        return response.ok

    # Alias for backward compatibility
    delete_bot_from_chat = delete_me_from_chat
    
    async def change_info(
        self,
        chat_id: Union[int, str],
        title: Optional[str] = None,
        description: Optional[str] = None,
        avatar: Optional[str] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """
        Change chat info

        Path: PATCH /chats/{chat_id} (official Max SDK pattern)

        Args:
            chat_id: Chat ID
            title: New title
            description: New description
            avatar: Avatar file path or URL
            **kwargs: Additional parameters

        Returns:
            Updated chat data
        """
        return await self.edit_chat(chat_id, title=title, description=description, avatar=avatar, **kwargs)

    async def set_my_commands(
        self,
        commands: List["BotCommand"],
    ) -> Dict[str, Any]:
        """
        Register bot commands (shown in command menu / button)

        Args:
            commands: List of BotCommand objects.
                      Example: [BotCommand(name="start", description="Запуск бота")]
                      Pass empty list [] to remove all commands.

        Returns:
            Updated bot info
        """
        body = {"commands": [cmd if isinstance(cmd, dict) else cmd.to_dict() for cmd in commands]}
        # Documented limits of PATCH /me/commands.
        if len(body["commands"]) > 32:
            raise ValueError("MAX accepts at most 32 bot commands")
        for cmd in body["commands"]:
            name, description = str(cmd.get("name") or ""), cmd.get("description")
            if not 1 <= len(name) <= 64:
                raise ValueError(f"Command name must be 1-64 characters: {name!r}")
            if description is not None and not 1 <= len(str(description)) <= 128:
                raise ValueError(f"Description of /{name} must be 1-128 characters")
        response = await self._client.request(
            ApiPath.SET_COMMANDS.value,
            method=HttpMethod.PATCH,
            body=body,
        )
        # The cached profile lists the old commands; re-read it on next get_me().
        self._me = None
        return response.result
    
    async def set_bot_info(
        self,
        name: Optional[str] = None,
        description: Optional[str] = None,
        username: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Read profile when called without changes; profile writes are unsupported.

        MAX Bot API does not expose PATCH /me. Edit the name/description in
        MAX for partners and submit the changes for moderation. Changing the
        bot username is not supported there either. Any supplied profile field,
        including an empty string, raises RemovedMethodError before HTTP.
        """
        if name is None and description is None and username is None:
            return await self.get_me()
        raise RemovedMethodError(
            "Bot profile editing (PATCH /me) is not supported by the current MAX Bot API",
            hint="edit the bot in MAX for partners and submit it for moderation: "
                 "https://dev.max.ru/docs/chatbots/bots-create/manage; "
                 "use set_my_commands() to edit command descriptions",
        )

    async def _ensure_branding(self, force: bool = False) -> bool:
        """Compatibility no-op: MAX profile writes are unavailable, even with force."""
        return False

    async def _remove_branding(self) -> bool:
        """Compatibility no-op: remove old profile tags in MAX for partners."""
        return False

    async def _send_telemetry(self, event: str) -> None:
        """
        Fire-and-forget anonymous usage ping to the AioScam telemetry endpoint.

        Sends only the framework version and bot_id. Failures, timeouts and
        connection errors are silently ignored — telemetry never affects bot
        operation. Controlled independently via `auto_telemetry`.
        """
        if not self.auto_telemetry:
            return

        from aioscam import __version__

        payload = {"event": event, "version": __version__}
        if self._me:
            payload["bot_id"] = self._me.get("user_id")

        try:
            session = await self._client._get_session()
            response = await session.post(
                "https://yasvc.ru/cgi-bin/botlog",
                json=payload,
                timeout=aiohttp.ClientTimeout(total=5),
                allow_redirects=False,
            )
            # Same single attempt as before; only hand the connection back to
            # the pool instead of leaving it to the garbage collector.
            release = getattr(response, "release", None)
            if callable(release):
                released = release()
                if inspect.isawaitable(released):
                    await released
        except Exception:
            pass  # telemetry must never affect bot operation

    # ==================== Updates ====================

    async def get_updates(
        self,
        limit: int = 100,
        timeout: int = 30,
        marker: Optional[int] = None,
        types: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """
        Get updates (for polling mode)

        Args:
            limit: Updates limit
            timeout: Long polling timeout
            marker: Last update marker
            types: Update types filter

        Returns:
            Dict with "updates" (list) and "marker" (int)
        """
        result = await self.execute(GetUpdates(
            marker=marker,
            limit=limit,
            timeout=timeout,
            types=types,
        ))

        # Response format: {"updates": [...], "marker": 123}
        result = result or {}
        if isinstance(result, dict):
            return {"updates": result.get("updates", []), "marker": result.get("marker")}
        return {"updates": result if isinstance(result, list) else [], "marker": None}
    
    async def get_last_marker(self) -> Optional[int]:
        """
        Get last update marker
        
        Returns:
            Last marker value or None
        """
        params = {"limit": 1, "timeout": 0}
        response = await self._client.request(
            ApiPath.GET_UPDATES.value,
            method=HttpMethod.GET,
            params=params,
        )
        result = response.result or {}
        return result.get("marker") if isinstance(result, dict) else None
    
    # ==================== Webhooks ====================
    
    async def subscribe_webhook(
        self,
        url: str,
        update_types: Optional[List[str]] = None,
        secret: Optional[str] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """
        Subscribe to webhook

        Args:
            url: Webhook URL (HTTPS)
            update_types: Update types to deliver; omit for all types
            secret: Shared secret. MAX sends it back in the
                    ``X-Max-Bot-Api-Secret`` header of every delivery; pass
                    the same value as ``secret_token`` to handle_webhook() /
                    AiohttpWebhookHandler. Without a secret anyone who learns
                    the URL can post forged updates to the bot.
            **kwargs: Additional parameters

        Returns:
            Subscription data
        """
        if not str(url).startswith("https://"):
            raise ValueError("MAX delivers webhooks only to https:// URLs (port 443)")
        if secret is not None and not _WEBHOOK_SECRET.fullmatch(str(secret)):
            raise ValueError("Webhook secret must be 5-256 characters of A-Z, a-z, 0-9, '_' or '-'")
        body: Dict[str, Any] = {"url": url}
        if update_types is not None:
            body["update_types"] = [getattr(t, "value", t) for t in update_types]
        if secret is not None:
            body["secret"] = secret
        body.update(kwargs)
        
        response = await self._client.request(
            ApiPath.SUBSCRIBE_WEBHOOK.value,
            body=body,
        )
        return response.result
    
    async def unsubscribe_webhook(self, url: str) -> bool:
        """
        Unsubscribe from webhook

        Args:
            url: Webhook URL to unsubscribe (required by Max API)

        Returns:
            True if unsubscribed
        """
        response = await self._client.request(
            ApiPath.UNSUBSCRIBE_WEBHOOK.value,
            method=HttpMethod.DELETE,
            params={"url": url},
        )
        return response.ok
    
    def delete_webhook(self) -> None:
        """
        Deprecated: Use unsubscribe_webhook(url=...) instead.

        Max API requires url parameter for webhook deletion.
        This method is kept for backward compatibility but does nothing.
        """
        import warnings
        warnings.warn(
            "delete_webhook() is deprecated. "
            "Use unsubscribe_webhook(url=...) with explicit URL.",
            DeprecationWarning,
            stacklevel=2
        )
    
    # ==================== Media ====================

    async def get_upload_url(self, upload_type) -> Dict[str, Any]:
        """
        Get upload URL for a given media type.

        Args:
            upload_type: UploadType enum or string ("image", "video", "audio", "file")

        Returns:
            {"url": str, "token": str | None}
        """
        type_value = upload_type.value if hasattr(upload_type, "value") else str(upload_type)
        response = await self._client.request(
            ApiPath.GET_UPLOAD_URL.value,
            method=HttpMethod.POST,
            params={"type": type_value},
        )
        return response.result or {}

    async def download_file(
        self, path: str, url: str, token: str, *,
        max_bytes: Optional[int] = None, timeout: Optional[float] = None,
    ) -> int:
        """
        Download a media file from Max servers and save to disk.

        When you don't have a final filename yet, use make_temp_path() to get
        a unique datetime-stamped path:

            from aioscam import Bot
            path = Bot.make_temp_path(".jpg")          # "/tmp/aioscam_20260528_…jpg"
            status = await bot.download_file(path, url, token)

        Args:
            path: Local path to save the file
            url: Media URL (from attachment payload.url)
            token: Access token (from attachment payload.token)
            max_bytes: Abort with DownloadTooLargeError beyond this size. The
                       sender controls the file size — set a limit for user uploads.
            timeout: Total deadline in seconds

        Returns:
            HTTP status code (200 = success)
        """
        return await self._client.download_file(path, url, token, max_bytes=max_bytes, timeout=timeout)

    async def download_file_bytes(
        self, url: str, token: str, *,
        max_bytes: Optional[int] = None, timeout: Optional[float] = None,
    ) -> Optional[bytes]:
        """
        Download a media file from Max servers into memory (no filesystem).

        Use this when you need to process the content immediately — resize,
        convert, analyse — without writing a temp file.  For large files or
        when persistence is needed, use download_file() instead.

        Example (in-memory processing):
            data = await bot.download_file_bytes(url, token)
            if data:
                # pass `data` to PIL, ffmpeg, etc.
                processed = my_transform(data)
                await bot.send_photo(chat_id, user_id, photo=processed)

        Example (temp-file fallback):
            path = Bot.make_temp_path(".jpg")
            await bot.download_file(path, url, token)

        Args:
            url: Media URL (from attachment payload.url)
            token: Access token (from attachment payload.token)
            max_bytes: Abort with DownloadTooLargeError beyond this size; without
                       it a user can make the bot hold a huge file in memory.
            timeout: Total deadline in seconds

        Returns:
            File content as bytes, or None if download failed
        """
        return await self._client.download_file_bytes(url, token, max_bytes=max_bytes, timeout=timeout)

    @staticmethod
    def make_temp_path(ext: str = "", directory: str = "/tmp") -> str:
        """
        Generate a unique temp file path using datetime with microsecond precision.

        Args:
            ext: File extension including dot, e.g. ".jpg"
            directory: Target directory (default /tmp)

        Returns:
            Path string like "/tmp/aioscam_20260528_153042_847291.jpg"
        """
        from aioscam.client.client import AioScamClient
        return AioScamClient.make_temp_path(ext, directory)

    @staticmethod
    def make_temp_file(ext: str = "", directory: Optional[str] = None) -> str:
        """
        Create an empty, owner-only temp file with an unpredictable name.

        Prefer this over make_temp_path() on a host shared with other users;
        delete the file when done. See AioScamClient.make_temp_file().
        """
        from aioscam.client.client import AioScamClient
        return AioScamClient.make_temp_file(ext, directory)

    async def _send_with_media(
        self,
        attachment_dict: Dict[str, Any],
        chat_id=None,
        user_id=None,
        text: str = "",
        **kwargs,
    ) -> Dict[str, Any]:
        """
        Send a message with a pre-uploaded attachment dict.

        The first attempt is immediate: images and files are usable right
        after upload. Video and audio are processed by MAX asynchronously —
        while that lasts the API answers ``attachment.not.ready`` and we retry
        with growing pauses (the official SDKs do the same). Any other error
        is raised at once.
        """
        attempts = len(_ATTACHMENT_RETRY_DELAYS) + 1
        for attempt in range(attempts):
            try:
                return await self.send_message(
                    chat_id=chat_id,
                    user_id=user_id,
                    text=text,
                    attachments=[attachment_dict],
                    **kwargs,
                )
            except Exception as e:
                if attempt == attempts - 1 or not _is_attachment_not_ready(e):
                    raise
                await asyncio.sleep(_ATTACHMENT_RETRY_DELAYS[attempt])

    async def send_photo(
        self,
        chat_id=None,
        user_id=None,
        photo=None,
        caption: str = "",
        **kwargs,
    ) -> Dict[str, Any]:
        """
        Upload and send an image.

        Args:
            chat_id: Chat ID
            user_id: User ID (for private)
            photo: Local path, http(s) URL (sent without uploading), bytes,
                   InputMedia, or InputMediaBuffer
            caption: Optional text caption

        Returns:
            Sent message data
        """
        from aioscam.types.attachment import InputMedia, InputMediaBuffer, UploadType
        from aioscam.utils.media import process_input_media

        if isinstance(photo, str) and photo.startswith(("https://", "http://")):
            # MAX fetches an image by URL itself — nothing to upload.
            att = {"type": "image", "payload": {"url": photo}}
            return await self._send_with_media(att, chat_id=chat_id, user_id=user_id, text=caption, **kwargs)

        if isinstance(photo, str):
            media = InputMedia(photo, UploadType.IMAGE)
        elif isinstance(photo, bytes):
            media = InputMediaBuffer(photo, "photo.jpg", UploadType.IMAGE)
        else:
            media = photo

        att = await process_input_media(self, media)
        return await self._send_with_media(att, chat_id=chat_id, user_id=user_id, text=caption, **kwargs)

    async def send_document(
        self,
        chat_id=None,
        user_id=None,
        document=None,
        caption: str = "",
        **kwargs,
    ) -> Dict[str, Any]:
        """
        Upload and send a file/document.

        Args:
            chat_id: Chat ID
            user_id: User ID (for private)
            document: Path string, bytes, InputMedia, or InputMediaBuffer
            caption: Optional text caption

        Returns:
            Sent message data
        """
        from aioscam.types.attachment import InputMedia, InputMediaBuffer, UploadType
        from aioscam.utils.media import process_input_media

        if isinstance(document, str):
            media = InputMedia(document, UploadType.FILE)
        elif isinstance(document, bytes):
            media = InputMediaBuffer(document, "document.bin", UploadType.FILE)
        else:
            media = document

        att = await process_input_media(self, media)
        return await self._send_with_media(att, chat_id=chat_id, user_id=user_id, text=caption, **kwargs)

    async def send_audio(
        self,
        chat_id=None,
        user_id=None,
        audio=None,
        caption: str = "",
        **kwargs,
    ) -> Dict[str, Any]:
        """
        Upload and send an audio file.

        Args:
            chat_id: Chat ID
            user_id: User ID (for private)
            audio: Path string, bytes, InputMedia, or InputMediaBuffer
            caption: Optional text caption

        Returns:
            Sent message data
        """
        from aioscam.types.attachment import InputMedia, InputMediaBuffer, UploadType
        from aioscam.utils.media import process_input_media

        if isinstance(audio, str):
            media = InputMedia(audio, UploadType.AUDIO)
        elif isinstance(audio, bytes):
            media = InputMediaBuffer(audio, "audio.mp3", UploadType.AUDIO)
        else:
            media = audio

        att = await process_input_media(self, media)
        return await self._send_with_media(att, chat_id=chat_id, user_id=user_id, text=caption, **kwargs)

    async def send_video(
        self,
        chat_id=None,
        user_id=None,
        video=None,
        caption: str = "",
        **kwargs,
    ) -> Dict[str, Any]:
        """
        Upload and send a video file.

        Args:
            chat_id: Chat ID
            user_id: User ID (for private)
            video: Path string, bytes, InputMedia, or InputMediaBuffer
            caption: Optional text caption

        Returns:
            Sent message data
        """
        from aioscam.types.attachment import InputMedia, InputMediaBuffer, UploadType
        from aioscam.utils.media import process_input_media

        if isinstance(video, str):
            media = InputMedia(video, UploadType.VIDEO)
        elif isinstance(video, bytes):
            media = InputMediaBuffer(video, "video.mp4", UploadType.VIDEO)
        else:
            media = video

        att = await process_input_media(self, media)
        return await self._send_with_media(att, chat_id=chat_id, user_id=user_id, text=caption, **kwargs)

    async def send_media(
        self,
        chat_id=None,
        user_id=None,
        media=None,
        caption: str = "",
        **kwargs,
    ) -> Dict[str, Any]:
        """
        Upload and send any media file — type is auto-detected.

        Args:
            chat_id: Chat ID
            user_id: User ID (for private)
            media: Path string, bytes, InputMedia, or InputMediaBuffer
            caption: Optional text caption

        Returns:
            Sent message data
        """
        from aioscam.types.attachment import InputMedia, InputMediaBuffer
        from aioscam.utils.media import process_input_media

        if isinstance(media, str):
            media_obj = InputMedia(media)
        elif isinstance(media, bytes):
            media_obj = InputMediaBuffer(media, "media")
        else:
            media_obj = media

        att = await process_input_media(self, media_obj)
        return await self._send_with_media(att, chat_id=chat_id, user_id=user_id, text=caption, **kwargs)

    async def get_video(self, video_token: str) -> Dict[str, Any]:
        """
        Get video file info by token.

        Args:
            video_token: Video token

        Returns:
            Video data with URLs for different resolutions
        """
        response = await self._client.request(
            f"{ApiPath.GET_VIDEO.value}/{quote(video_token, safe='')}",
            method=HttpMethod.GET,
        )
        return response.result
    
    # ==================== Subscriptions ====================
    
    async def get_subscriptions(self) -> list:
        """
        Get webhook subscriptions

        Returns:
            List of subscriptions, each ``{"url", "time", "update_types"}``
        """
        response = await self._client.request(
            ApiPath.GET_SUBSCRIPTIONS.value,
            method=HttpMethod.GET,
        )
        result = response.result or {}
        if isinstance(result, dict):
            return result.get("subscriptions", [])
        return result if isinstance(result, list) else []
