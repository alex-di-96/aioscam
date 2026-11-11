"""
SendCallback API method
"""

from typing import Any, Dict, Optional, Union

from aioscam.enums import ApiPath, HttpMethod
from aioscam.methods.base import BaseMethod
from aioscam.utils.formatting import resolve_format


class SendCallback(BaseMethod):
    """
    Send callback answer method

    POST /answers on the bot's base_url (platform-api2.max.ru).
    Legacy botapi.max.ru is deprecated by Max since the 2026 migration.
    """

    def __init__(
        self,
        callback_id: str,
        message: Optional[Union[str, Dict[str, Any]]] = None,
        notification: Optional[str] = None,
        format: Optional[str] = None,
        keyboard: Optional[Any] = None,
        parse_mode: Optional[Any] = None,
        disable_link_preview: Optional[bool] = None,
    ):
        super().__init__(ApiPath.SEND_CALLBACK.value, method=HttpMethod.POST)
        self.callback_id = callback_id
        self.message = message
        self.notification = notification
        self.format = format
        self.keyboard = keyboard
        self.parse_mode = parse_mode
        self.disable_link_preview = disable_link_preview

    @property
    def params(self) -> Optional[Dict[str, Any]]:
        params: Dict[str, Any] = {"callback_id": self.callback_id}
        if self.disable_link_preview is not None:
            params["disable_link_preview"] = self.disable_link_preview
        return params

    @property
    def body(self) -> Optional[Dict[str, Any]]:
        body: Dict[str, Any] = {}

        if self.message is not None or self.keyboard is not None:
            msg_body: Dict[str, Any] = {}
            if isinstance(self.message, dict):
                msg_body.update(self.message)
            elif self.message is not None:
                msg_body["text"] = self.message
            if self.format:
                # An explicit format wins; "none" removes markup entirely.
                message_format = resolve_format(self.format)
                if message_format:
                    msg_body["format"] = message_format
                else:
                    msg_body.pop("format", None)
            elif "format" not in msg_body:
                message_format = resolve_format(None, self.parse_mode)
                if message_format:
                    msg_body["format"] = message_format
            if self.keyboard is not None:
                keyboard = self.keyboard.to_dict() if hasattr(self.keyboard, "to_dict") else self.keyboard
                if keyboard.get("type") != "inline_keyboard":
                    keyboard = {"type": "inline_keyboard", "payload": keyboard}
                msg_body["attachments"] = list(msg_body.get("attachments") or []) + [keyboard]
            body["message"] = msg_body

        if self.notification is not None:
            body["notification"] = self.notification

        # Max API requires at least message or notification — send empty notification to dismiss
        if not body:
            body["notification"] = ""

        return body
