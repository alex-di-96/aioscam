"""
Update types - All possible events (based on real Max API format)

Uses rich types from types/user.py, types/message.py for consistency.
Raw API field names (user_id, mid, seq) are supported via aliases.
"""

from typing import Optional, Dict, Any, List, Literal
from pydantic import field_validator
from aioscam.types.base import MaxObject
from aioscam.types.user import User
from aioscam.types.message import Message, Recipient


class MessageCreated(MaxObject):
    """Message created event"""
    message: Optional[Message] = None
    timestamp: Optional[int] = None
    user_locale: Optional[str] = None


class BotStarted(MaxObject):
    """Bot started event"""
    user: Optional[User] = None
    timestamp: Optional[int] = None


class MessageCallback(MaxObject):
    """Callback event"""
    id: Optional[str] = None
    data: Optional[str] = None
    chat_id: Optional[int] = None
    message_id: Optional[int] = None
    user: Optional[User] = None
    timestamp: Optional[int] = None


class Update(MaxObject):
    """
    Update from Max API

    Real format:
    {
        "message": {...},
        "callback": {...},
        "timestamp": 1776344472771,
        "user_locale": "ru",
        "update_type": "message_created"
    }
    """

    # Real fields from API
    message: Optional[Message] = None
    callback: Optional[Dict[str, Any]] = None
    timestamp: Optional[int] = None
    user_locale: Optional[str] = None
    update_type: Optional[str] = None

    # bot_started fields
    payload: Optional[str] = None
    user_id: Optional[int] = None
    chat_id: Optional[int] = None
    user: Optional[User] = None

    # Removal events have IDs rather than a full message object.
    message_id: Optional[str] = None
    post_id: Optional[str] = None
    is_channel: Optional[bool] = None

    # bot_admin_permissions_changed (webhook only).
    bot_id: Optional[int] = None
    is_admin: Optional[bool] = None
    permissions: Optional[List[str]] = None

    # Compatibility field
    update_id: Optional[int] = None

    @field_validator("callback")
    @classmethod
    def _callback_user_is_a_user(cls, value):
        # EventContext.from_user builds a User from callback["user"]; a malformed
        # one must be rejected here, like a malformed message sender, so that
        # the update is skipped instead of failing later inside dispatching.
        if isinstance(value, dict) and value.get("user") is not None:
            User.model_validate(value["user"])
        return value

    def __init__(self, **data):
        # Generate update_id from timestamp if not present
        if 'update_id' not in data:
            data['update_id'] = data.get('timestamp')
        super().__init__(**data)

    @property
    def event_type(self) -> Optional[str]:
        """Get update type"""
        return self.update_type

    @property
    def event(self) -> Optional["Update"]:
        """Get event object (returns self for direct access)"""
        if self.update_type:
            return self
        return None

    @property
    def text(self) -> Optional[str]:
        """Get message text if present"""
        if self.message and self.message.body:
            return self.message.body.text
        return None

    @property
    def sender(self) -> Optional[User]:
        """Get message sender or bot_started user"""
        if self.message:
            return self.message.sender
        # bot_started: user is the one who started the bot
        return self.user

    @property
    def recipient(self) -> Optional[Recipient]:
        """Get message recipient or bot_started chat"""
        if self.message:
            return self.message.recipient
        if self.chat_id is not None:
            kind = self.update_type or ""
            if kind.startswith("comment_") or self.is_channel is True:
                chat_type = "channel"
            elif kind in ("bot_added", "bot_removed", "bot_admin_permissions_changed") and self.is_channel is False:
                chat_type = "chat"
            elif kind.startswith("dialog_") or kind in ("bot_started", "bot_stopped"):
                chat_type = "dialog"
            else:
                chat_type = None  # A bare chat_id alone does not reveal its type.
            return Recipient(chat_id=self.chat_id, chat_type=chat_type, user_id=self.user_id, post_id=self.post_id)
        return None


class BotAdminPermissionsChanged(Update):
    """Webhook-only event; unknown permission names remain forward-compatible."""

    update_type: Literal["bot_admin_permissions_changed"] = "bot_admin_permissions_changed"
    timestamp: int
    chat_id: int
    user_id: int
    bot_id: int
    is_channel: bool
    is_admin: bool
