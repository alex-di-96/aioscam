"""
Event context wrapper
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any, Dict, List, Optional

from aioscam.bot import Bot
from aioscam.types.attachment import parse_attachment
from aioscam.types.user import User

if TYPE_CHECKING:
    from aioscam.types.chat import Chat
    from aioscam.types.message import Message


class EventContext:
    """
    Context wrapper for events

    Provides convenient access to event data and bot methods
    """

    def __init__(self, event: Any, bot: Bot, data: Optional[Dict[str, Any]] = None):
        self.event = event
        self.bot = bot
        self.data: Dict[str, Any] = data or {}
        self._state_data: Dict[str, Any] = {}

        # Don't modify incoming objects, use delegation instead
        self._message = getattr(event, 'message', None)

    @property
    def message(self) -> Optional[Message]:
        """Get message from event"""
        if hasattr(self.event, 'message'):
            return self.event.message
        return self._message

    @property
    def text(self) -> Optional[str]:
        """Get text from event"""
        if hasattr(self.event, 'text'):
            return self.event.text
        if self.message:
            msg = self.message
            if hasattr(msg, 'body') and msg.body:
                return getattr(msg.body, 'text', None)
            elif isinstance(msg, dict):
                return msg.get('body', {}).get('text')
        return None

    @property
    def chat(self) -> Optional[Chat]:
        """Get chat from event"""
        # Direct recipient attribute
        if hasattr(self.event, 'recipient'):
            return self.event.recipient
        # Via message.recipient
        if hasattr(self.event, 'message') and self.event.message:
            msg = self.event.message
            if hasattr(msg, 'recipient'):
                return msg.recipient
            elif isinstance(msg, dict):
                return msg.get('recipient')
        # For callback: event.message may be a dict with recipient
        if isinstance(self.event, dict):
            msg = self.event.get('message', {})
            if isinstance(msg, dict):
                return msg.get('recipient')
        return None

    @property
    def from_user(self) -> Optional[User]:
        """Get user from event"""
        # For callback events: prefer callback.user over sender
        # (sender is the bot, callback.user is the actual user who clicked)
        if isinstance(self.event, dict):
            cb = self.event.get('callback', {})
            if isinstance(cb, dict) and 'user' in cb:
                return cb['user']
        elif hasattr(self.event, 'callback'):
            cb = self.event.callback
            if isinstance(cb, dict) and 'user' in cb:
                user = cb['user']
                # Update keeps the callback as received; handlers get a User,
                # the same type a message sender has.
                return User.model_validate(user) if isinstance(user, dict) else user
            elif hasattr(cb, 'user'):
                return cb.user
        
        # Direct sender attribute
        if hasattr(self.event, 'sender'):
            return self.event.sender
        # Via message.sender
        if hasattr(self.event, 'message') and self.event.message:
            msg = self.event.message
            if hasattr(msg, 'sender'):
                return msg.sender
            elif isinstance(msg, dict):
                return msg.get('sender')
        # Fallback: check dict event
        if isinstance(self.event, dict):
            if 'sender' in self.event:
                return self.event['sender']
            msg = self.event.get('message', {})
            if isinstance(msg, dict):
                return msg.get('sender')
        return None

    @property
    def payload(self) -> Optional[str]:
        """Get deep link payload (bot_started ?start= parameter)"""
        if hasattr(self.event, 'payload'):
            return self.event.payload
        if isinstance(self.event, dict):
            return self.event.get('payload')
        return None

    @property
    def user_id(self) -> Optional[int]:
        """Get user ID from event (convenience property)"""
        user = self.from_user
        if user is None:
            # Fallback: check event.user_id (for bot_started)
            if hasattr(self.event, 'user_id'):
                return self.event.user_id
            if isinstance(self.event, dict):
                return self.event.get('user_id')
            return None
        if hasattr(user, 'id') and user.id is not None:
            return user.id
        if hasattr(user, 'user_id') and user.user_id is not None:
            return user.user_id
        if isinstance(user, dict):
            return user.get('id') or user.get('user_id')
        return None

    @property
    def chat_id(self) -> Optional[int]:
        """Get chat ID from event (convenience property)"""
        chat = self.chat
        if chat is None:
            # Fallback: check event.chat_id (for bot_started/callback)
            if hasattr(self.event, 'chat_id'):
                return self.event.chat_id
            if isinstance(self.event, dict):
                return self.event.get('chat_id')
            return None
        if hasattr(chat, 'chat_id') and chat.chat_id is not None:
            return chat.chat_id
        if hasattr(chat, 'id') and chat.id is not None:
            return chat.id
        if isinstance(chat, dict):
            return chat.get('chat_id') or chat.get('id')
        return None

    @property
    def locale(self) -> Optional[str]:
        """
        Get user locale from event (IETF BCP 47, e.g. "ru", "en")

        Priority:
        1. data['locale'] (manually set via i18n or FSM)
        2. event.user_locale (from Max API update)
        """
        # Check if locale was manually set (e.g., via language selection)
        if self.data.get('locale'):
            return self.data['locale']
        # Get from Max API update
        if hasattr(self.event, 'user_locale'):
            return self.event.user_locale
        return None

    @property
    def callback(self) -> Optional[Any]:
        """Get callback data from event"""
        if hasattr(self.event, 'callback'):
            return self.event.callback
        return None

    @property
    def callback_id(self) -> Optional[str]:
        """Get callback ID from event (required for send_callback)"""
        cb = self.callback
        if cb is None:
            return None
        if isinstance(cb, dict):
            return cb.get('callback_id')
        if hasattr(cb, 'callback_id'):
            return cb.callback_id
        return None

    @property
    def callback_data(self) -> Optional[str]:
        """
        Get callback data string from button click.

        Handles both typed Callback objects (with .data attribute)
        and raw dict from API (with payload containing buttons).
        """
        cb = self.callback
        if cb is None:
            return None

        # Typed Callback object with .data attribute
        if hasattr(cb, 'data'):
            return cb.data

        # Dict from API
        if isinstance(cb, dict):
            # Could have 'data' key directly
            if 'data' in cb:
                return cb['data']
            # Or 'payload' with the button's callback_data
            if 'payload' in cb:
                payload = cb['payload']
                # If payload is a string, it's the callback data
                if isinstance(payload, str):
                    return payload
                # If payload is a dict with buttons, we need the clicked button's data
                if isinstance(payload, dict):
                    # In real API the clicked button's data is sent separately
                    clicked_payload = payload.get('payload') or payload.get('callback_data')
                    if clicked_payload:
                        return clicked_payload
                # payload could be a list of button rows
                if isinstance(payload, list):
                    for row in payload:
                        if isinstance(row, list):
                            for btn in row:
                                if isinstance(btn, dict) and 'payload' in btn:
                                    return btn['payload']

        # Fallback: try 'payload' attribute on object
        if hasattr(cb, 'payload'):
            return getattr(cb, 'payload', None)

        return None

    @property
    def mid(self) -> Optional[str]:
        """ID (``mid``) of the event's message, when the event carries one."""
        msg = self.message
        if msg is None:
            return None
        if isinstance(msg, dict):
            return (msg.get('body') or {}).get('mid')
        return getattr(getattr(msg, 'body', None), 'mid', None)

    async def answer(self, text: str, autosplit: bool = False, **kwargs: Any) -> Any:
        """
        Answer to event message.

        The message goes to the chat the event came from. Events without an
        author (a channel post has no sender) are answered by chat alone;
        events without a chat (some user-level events) by user alone.

        Args:
            text: Message text
            autosplit: Split text >4000 chars into multiple messages.
                       Keyboard/attachments appear only on the last part.
                       Default False — send as-is (API rejects if >4000 chars).
            **kwargs: Forwarded to bot.send_message() (keyboard, format, etc.)

        Returns:
            Sent message data (last part if autosplit=True)
        """
        # Use properties that already handle all fallback cases (incl. bot_started)
        user_id = self.user_id
        chat_id = self.chat_id

        if user_id is None and chat_id is None:
            raise ValueError("Cannot determine where to answer: the event has neither chat_id nor user_id")

        return await self.bot.send_message(
            chat_id=chat_id,
            user_id=user_id,
            text=text,
            autosplit=autosplit,
            **kwargs
        )

    async def reply(self, text: str, **kwargs: Any) -> Any:
        """Like :meth:`answer`, but as a reply to the event's message."""
        mid = self.mid
        if mid and "reply_to_mid" not in kwargs:
            kwargs["reply_to_mid"] = mid
        return await self.answer(text, **kwargs)

    async def answer_callback(
        self,
        notification: Optional[str] = None,
        message: Optional[Any] = None,
        **kwargs: Any,
    ) -> Any:
        """
        Answer the button press of this callback event.

        Every callback must be answered, otherwise the button keeps showing a
        loading spinner. With no arguments the spinner is simply dismissed.

        Args:
            notification: One-time popup text for the user who pressed
            message: New text (or message body dict) for the message that
                     carries the keyboard
            **kwargs: Forwarded to bot.send_callback() (format, keyboard, ...)

        Returns:
            API response, or None when the event is not a callback
        """
        callback_id = self.callback_id
        if not callback_id:
            return None
        return await self.bot.send_callback(
            callback_id=callback_id,
            notification=notification,
            message=message,
            **kwargs,
        )

    async def answer_and_hide_keyboard(
        self,
        text: Optional[str] = None,
        keyboard: Optional[Any] = None,
        format: Optional[str] = None,
    ) -> Any:
        """
        Answer callback and hide keyboard (one_time_keyboard behavior)

        Edits the message removing the keyboard, similar to Telegram's
        one_time_keyboard=True but for inline keyboards. The other attachments
        of the message (photo, file, ...) are kept: MAX replaces the whole
        attachment list on edit, so they are sent back by their tokens.

        Args:
            text: New text (keeps original if None)
            keyboard: New keyboard (None = remove keyboard)
            format: Format of ``text`` ("markdown" / "html" / "none");
                    defaults to the bot's parse_mode

        Returns:
            Edit result

        Raises:
            ValueError: the event has no message to edit, or the message has an
                attachment that cannot be sent back (it carries no token).
        """
        # Get message_id from event
        message_id = None
        attachments: Any = None
        if self.message:
            msg = self.message
            if hasattr(msg, 'body') and msg.body:
                message_id = getattr(msg.body, 'mid', None)
                attachments = getattr(msg.body, 'attachments', None)
            elif isinstance(msg, dict):
                message_id = msg.get('body', {}).get('mid')
                attachments = msg.get('body', {}).get('attachments')

        if not message_id:
            raise ValueError("Cannot determine message_id to edit")

        kept: List[Dict[str, Any]] = []
        for attachment in attachments if isinstance(attachments, list) else []:
            attachment = parse_attachment(attachment)
            kind = getattr(attachment.type, 'value', attachment.type)
            if kind == "inline_keyboard":
                continue
            request = attachment.to_request()
            if request is None:
                raise ValueError(
                    f"Cannot keep the {kind!r} attachment while changing the keyboard; "
                    "call bot.edit_message() with the attachments the message should have"
                )
            kept.append(request)

        # Get original text if not provided
        if text is None:
            if self.message:
                msg = self.message
                if hasattr(msg, 'body') and msg.body:
                    text = getattr(msg.body, 'text', '')
                elif isinstance(msg, dict):
                    text = msg.get('body', {}).get('text', '')
            if not text:
                # A message must not become empty; one with attachments does not.
                text = None if kept else "✅"

        # Only what is set is passed on, as before: a Bot subclass or a test
        # double with a narrower edit_message() keeps working.
        extra: Dict[str, Any] = {}
        if kept:
            extra["attachments"] = kept
        if format is not None:
            extra["format"] = format
        return await self.bot.edit_message(message_id=message_id, text=text, keyboard=keyboard, **extra)

    async def hide_keyboard(self, text: Optional[str] = None, format: Optional[str] = None) -> Any:
        """
        Hide inline keyboard from message (one_time_keyboard behavior)

        Like Telegram's one_time_keyboard=True — keyboard disappears after click.

        Args:
            text: New text (keeps original if None)
            format: Format of ``text``; defaults to the bot's parse_mode

        Returns:
            Edit result
        """
        return await self.answer_and_hide_keyboard(text=text, keyboard=None, format=format)
