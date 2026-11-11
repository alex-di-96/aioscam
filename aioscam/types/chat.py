"""
Chat type
"""

from typing import Any, Dict, Optional
from pydantic import Field, model_validator
from aioscam.types.base import MaxObject
from aioscam.enums import ChatType, ChatStatus


class Chat(MaxObject):
    """
    Represents a Max chat
    
    Attributes:
        id: Chat ID
        type: Chat type
        title: Chat title
        username: Chat username
        status: Chat status
        description: Chat description
        member_count: Number of members
        is_forum: Whether chat is a forum
    """
    
    id: int = Field(alias="chat_id")
    type: ChatType = ChatType.PRIVATE
    title: Optional[str] = None
    username: Optional[str] = None
    status: ChatStatus = ChatStatus.ACTIVE
    description: Optional[str] = None
    member_count: Optional[int] = Field(default=None, alias="participants_count")
    is_forum: Optional[bool] = None
    link: Optional[str] = None
    icon: Optional[Dict[str, Any]] = None
    owner_id: Optional[int] = None
    is_public: Optional[bool] = None
    last_event_time: Optional[int] = None
    messages_count: Optional[int] = None

    @model_validator(mode="after")
    def _default_link(self):
        if self.link is None and self.username:
            self.link = f"https://max.ru/{self.username}"
        return self

    @property
    def chat_id(self) -> int:
        return self.id

    @property
    def participants_count(self) -> Optional[int]:
        return self.member_count
    
    @property
    def full_title(self) -> str:
        """Get chat title or fallback to ID"""
        return self.title or f"Chat#{self.id}"
