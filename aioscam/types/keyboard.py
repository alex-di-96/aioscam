"""
Keyboard and button types
"""

from typing import List, Optional
from pydantic import Field, model_serializer
from aioscam.types.base import MaxObject
from aioscam.enums import ButtonType


class Button(MaxObject):
    """
    Base button class
    
    Attributes:
        text: Button text
        type: Button type
    """
    
    text: str = Field(min_length=1, max_length=128)
    type: ButtonType
    
    def to_dict(self) -> dict:
        """One wire representation for direct, builder and nested serialization."""
        result = {
            "text": self.text,
            "type": self.type.value if hasattr(self.type, 'value') else str(self.type),
        }
        
        if not 1 <= len(self.text) <= 128:
            raise ValueError("Button text must contain 1–128 characters")
        if self.type == ButtonType.CALLBACK:
            result["payload"] = getattr(self, "callback_data", getattr(self, "payload", None))
        elif self.type == ButtonType.CLIPBOARD:
            result["payload"] = getattr(self, "payload", None)
        elif self.type == ButtonType.LINK:
            result["url"] = getattr(self, "url", None)
            if not isinstance(result["url"], str) or not 1 <= len(result["url"]) <= 2048:
                raise ValueError("Link button URL must contain 1–2048 characters")
        elif self.type == ButtonType.OPEN_APP:
            for key in ("web_app", "contact_id", "payload"):
                value = getattr(self, key, None)
                if value is not None:
                    result[key] = value
        elif self.type == ButtonType.MESSAGE:
            query = getattr(self, "query", None)
            if query and query != self.text:
                raise ValueError("MAX message buttons send their text, not query; use message(text) or a callback")
        elif self.type == ButtonType.CHAT:
            # Legacy-only button, not part of the current documented API.
            for key in ("chat_id", "chat_title", "chat_description"):
                value = getattr(self, key, None)
                if value is not None:
                    result[key] = value
        if self.type in (ButtonType.CALLBACK, ButtonType.CLIPBOARD):
            if not isinstance(result["payload"], str) or len(result["payload"]) > 1024:
                raise ValueError("Button payload must be a string of at most 1024 characters")
        return result

    @model_serializer
    def _serialize(self):
        return self.to_dict()


class CallbackButton(Button):
    """
    Callback button (triggers callback)
    
    Attributes:
        callback_data: Callback data
    """
    
    type: ButtonType = ButtonType.CALLBACK
    callback_data: str = Field(alias="payload", max_length=1024)


class LinkButton(Button):
    """
    Link button (opens URL)
    
    Attributes:
        url: URL to open
    """
    
    type: ButtonType = ButtonType.LINK
    url: str


class ChatButton(Button):
    """
    Chat button (opens chat)
    
    Attributes:
        chat_id: Chat ID or username
    """
    
    type: ButtonType = ButtonType.CHAT
    chat_id: str


class MessageButton(Button):
    """
    Message button: sends its displayed text on behalf of the user.
    
    Attributes:
        query: Legacy argument; a separate hidden query is not supported by MAX.
    """
    
    type: ButtonType = ButtonType.MESSAGE
    query: Optional[str] = None


class ClipboardButton(Button):
    """
    Clipboard button (copies text)

    Attributes:
        text: Button text
        payload: Text to copy to clipboard
    """

    type: ButtonType = ButtonType.CLIPBOARD
    payload: str = Field(default="", max_length=1024)


class OpenAppButton(Button):
    """
    Open app button — opens the bot's mini-app in Max WebView.

    Attributes:
        web_app: Bot username whose mini-app to open
        contact_id: Bot user_id whose mini-app to open
        payload: Optional data passed to the mini-app as start_param (max 512 chars)
    """

    type: ButtonType = ButtonType.OPEN_APP
    web_app: Optional[str] = None
    contact_id: Optional[int] = None
    payload: Optional[str] = None


class RequestContactButton(Button):
    """
    Request contact button
    """
    
    type: ButtonType = ButtonType.REQUEST_CONTACT


class RequestGeoLocationButton(Button):
    """
    Request geo location button
    """
    
    type: ButtonType = ButtonType.REQUEST_GEO_LOCATION


def _serialize_rows(rows: List[List[Button]]) -> list:
    if len(rows) > 30:
        raise ValueError("MAX keyboards support at most 30 rows")
    serialized = []
    wide_types = {ButtonType.LINK, ButtonType.OPEN_APP, ButtonType.REQUEST_CONTACT, ButtonType.REQUEST_GEO_LOCATION}
    for row in rows:
        limit = 3 if any(button.type in wide_types for button in row) else 7
        if not 1 <= len(row) <= limit:
            raise ValueError(f"This keyboard row must contain 1–{limit} buttons")
        serialized.append([button.to_dict() for button in row])
    return serialized


class Keyboard(MaxObject):
    """
    Base keyboard class
    
    Attributes:
        buttons: List of button rows
        one_time: Close keyboard after click
        resize: Resize keyboard
    """
    
    buttons: List[List[Button]] = Field(default_factory=list)
    one_time: Optional[bool] = None
    resize: Optional[bool] = None
    
    def add_button(self, button: Button, row: int = 0) -> "Keyboard":
        """
        Add button to keyboard
        
        Args:
            button: Button to add
            row: Row index
        
        Returns:
            Self for chaining
        """
        while len(self.buttons) <= row:
            self.buttons.append([])
        self.buttons[row].append(button)
        return self
    
    def add_row(self, buttons: List[Button]) -> "Keyboard":
        """
        Add button row
        
        Args:
            buttons: List of buttons
        
        Returns:
            Self for chaining
        """
        self.buttons.append(buttons)
        return self
    
    def to_dict(self) -> dict:
        """Convert to API dictionary"""
        # one_time/resize remain local compatibility attributes, not API fields.
        return {"buttons": _serialize_rows(self.buttons)}

    @model_serializer
    def _serialize(self):
        return self.to_dict()


class InlineKeyboard(MaxObject):
    """
    Inline keyboard (buttons in message)

    Uses 'attachments' format for Max API
    """

    buttons: List[List[Button]] = Field(default_factory=list)

    def to_dict(self) -> dict:
        """Convert to API attachment format"""
        return {
            "type": "inline_keyboard",
            "payload": {"buttons": _serialize_rows(self.buttons)},
        }

    @model_serializer
    def _serialize(self):
        return self.to_dict()
