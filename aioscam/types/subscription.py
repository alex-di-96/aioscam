"""
Subscription type
"""

from typing import List, Optional
from datetime import datetime
from aioscam.types.base import MaxObject


class Subscription(MaxObject):
    """
    Webhook subscription
    
    Attributes:
        url: Webhook URL
        time: Unix timestamp in milliseconds when the subscription was created
        update_types: Update types the bot is subscribed to
        created_at, last_delivery, status: legacy fields; MAX does not return them
    """
    
    url: str
    time: Optional[int] = None
    update_types: Optional[List[str]] = None
    created_at: Optional[datetime] = None
    last_delivery: Optional[datetime] = None
    status: Optional[str] = None
