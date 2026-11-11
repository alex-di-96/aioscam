"""
Message types
"""

from typing import List, Optional
from datetime import datetime

from pydantic import Field, SerializeAsAny, field_validator, model_validator

from aioscam.types.base import MaxObject
from aioscam.types.user import User
from aioscam.types.chat import Chat
from aioscam.types.attachment import Attachment, parse_attachment
from aioscam.enums import ParseMode, MessageLinkType


class Recipient(MaxObject):
    """Message recipient — used in raw API updates"""
    chat_id: Optional[int] = None
    chat_type: Optional[str] = None
    user_id: Optional[int] = None
    post_id: Optional[str] = None  # Parent channel post for comment events.


class MessageEntity(MaxObject):
    """
    One element of ``message.body.markup`` — formatting applied to the text.

    Attributes:
        type: Element type — see :class:`aioscam.enums.MarkupType`
              (strong, emphasized, monospaced, link, strikethrough, underline,
              user_mention, heading, highlighted, quote)
        offset: Start of the element (API field ``from``)
        length: Length of the element
        url: Target of a ``link`` element
        user_link: ``@username`` of a mentioned user (``user_mention``)
        user_id: ID of a mentioned user who has no username (``user_mention``)

    ``offset`` and ``length`` are counted in UTF-16 code units, the way MAX's
    own Go framework reads them — not in Python characters. For text with
    emoji (or any character outside the Basic Multilingual Plane) before the
    element, ``text[offset:offset + length]`` cuts the wrong piece; use
    :meth:`extract` instead.
    """

    type: str
    offset: int = Field(alias="from")
    length: int
    url: Optional[str] = None
    user_link: Optional[str] = None
    user_id: Optional[int] = None
    # Not part of the MAX API; kept for code written against older versions.
    user: Optional[User] = None
    language: Optional[str] = None

    def extract(self, text: str) -> str:
        """Return the part of ``text`` this element covers (UTF-16 aware)."""
        encoded = text.encode("utf-16-le")
        start, end = self.offset * 2, (self.offset + self.length) * 2
        return encoded[start:end].decode("utf-16-le", errors="ignore")


class MessageBody(MaxObject):
    """
    Represents message body/content

    Attributes:
        text: Message text
        entities: Message entities (formatting)
        parse_mode: Text parse mode
        mid: Message ID from API (raw field)
        seq: Sequence number from API (raw field)
    """

    text: Optional[str] = None
    entities: Optional[List[MessageEntity]] = Field(default=None, alias="markup")
    attachments: Optional[List[SerializeAsAny[Attachment]]] = None
    parse_mode: Optional[ParseMode] = None
    # Raw API fields (present in polling/webhook updates)
    mid: Optional[str] = None
    seq: Optional[int] = None

    @field_validator("attachments", mode="before")
    @classmethod
    def _attachments(cls, value):
        return [parse_attachment(item) for item in value] if isinstance(value, list) else value

    @property
    def markup(self) -> Optional[List[MessageEntity]]:
        return self.entities
    
    @property
    def has_text(self) -> bool:
        """Check if message has text"""
        return bool(self.text and self.text.strip())


class Message(MaxObject):
    """
    Represents a Max message

    Attributes:
        id: Message ID (optional for raw API parsing)
        chat: Chat where message was sent
        from_user: Message sender (alias: 'sender' for raw API)
        date: Message date
        body: Message body
        reply_to_message: Replied message
        forward_from: Forward source
        link_type: Message link type
        attachments: Message attachments
        keyboard: Message keyboard
        is_pinned: Whether message is pinned
        edit_date: Message edit date
        recipient: Message recipient (raw API field)
        sender: Alias for from_user (raw API compat)
        timestamp: Message timestamp (raw API compat)
    """

    id: Optional[int] = None
    chat: Optional[Chat] = None
    from_user: Optional[User] = Field(default=None, alias="sender")
    date: Optional[datetime] = None
    body: Optional[MessageBody] = None
    reply_to_message: Optional["Message"] = None
    forward_from: Optional["Message"] = None
    link_type: Optional[MessageLinkType] = None
    keyboard: Optional[dict] = None
    is_pinned: bool = False
    edit_date: Optional[datetime] = None
    # Raw API compat fields
    recipient: Optional[Recipient] = None
    timestamp: Optional[int] = None

    @model_validator(mode="before")
    @classmethod
    def _legacy_attachments(cls, value):
        if not isinstance(value, dict) or "attachments" not in value:
            return value
        value = dict(value)
        attachments = value.pop("attachments")
        body = value.get("body")
        if attachments is not None:
            if isinstance(body, MessageBody):
                body = body.model_dump()
            body = dict(body or {})
            if "attachments" not in body or body["attachments"] is None:
                body["attachments"] = attachments
            value["body"] = body
        return value

    @property
    def attachments(self) -> Optional[List[Attachment]]:
        """Compatibility view of the canonical body.attachments field."""
        return self.body.attachments if self.body else None

    @attachments.setter
    def attachments(self, value):
        parsed = MessageBody(attachments=value).attachments
        if self.body is None:
            self.body = MessageBody(attachments=parsed)
        else:
            self.body.attachments = parsed

    @property
    def sender(self) -> Optional[User]:
        """Alias for from_user (raw API compat)"""
        return self.from_user
    
    @property
    def text(self) -> Optional[str]:
        """Get message text"""
        return self.body.text if self.body else None
    
    @property
    def has_text(self) -> bool:
        """Check if message has text"""
        return self.body.has_text if self.body else False
    
    @property
    def has_attachments(self) -> bool:
        """Check if message has attachments"""
        return bool(self.attachments)
    
    async def answer(
        self,
        text: str,
        reply_to_message_id: Optional[int] = None,
        **kwargs,
    ) -> "Message":
        """
        Reply to this message
        
        Args:
            text: Reply text
            reply_to_message_id: Reply to message ID
            **kwargs: Additional send_message parameters
        
        Returns:
            Sent message
        """
        # This method will be injected by Bot class
        raise NotImplementedError(
            "Use Bot.send_message() with reply_to_message_id parameter"
        )
