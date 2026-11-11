"""
Chats type
"""

from typing import Any, Dict, List, Optional
from pydantic import Field
from aioscam.types.base import MaxObject
from aioscam.types.chat import Chat


class Chats(MaxObject):
    """
    List of chats
    
    Attributes:
        chats: List of chat objects
        total_count: Total number of chats
    """
    
    chats: List[Chat] = []
    total_count: Optional[int] = None


class ChatMembersPage(MaxObject):
    """A complete GET /chats/{chatId}/members response, including its cursor."""

    members: List[Dict[str, Any]] = Field(default_factory=list)
    marker: Optional[int] = None
