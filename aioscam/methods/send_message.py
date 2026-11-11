"""
SendMessage API method
"""

from typing import Any, Dict, Optional

from aioscam.enums import ApiPath, HttpMethod, ParseMode
from aioscam.methods.base import BaseMethod
from aioscam.utils.formatting import resolve_format


class SendMessage(BaseMethod):
    """
    Send message method

    Usage:
        method = SendMessage(chat_id=123, text="Hello!")
        result = await method.execute(bot)
    """

    def __init__(
        self,
        chat_id: Optional[int] = None,
        text: str = "",
        user_id: Optional[int] = None,
        parse_mode: Optional[ParseMode] = None,
        reply_to_mid: Optional[str] = None,
        keyboard: Optional[Dict] = None,
        format: Optional[str] = None,
        attachments: Optional[list] = None,
        disable_link_preview: Optional[bool] = None,
    ):
        super().__init__(ApiPath.SEND_MESSAGE.value, method=HttpMethod.POST)
        self.chat_id = chat_id
        self.text = text
        self.user_id = user_id
        self.parse_mode = parse_mode
        self.reply_to_mid = reply_to_mid
        self.keyboard = keyboard
        self.format = format
        self.attachments = attachments
        self.disable_link_preview = disable_link_preview

    @property
    def params(self) -> Optional[Dict[str, Any]]:
        params: Dict[str, Any] = {}
        if self.chat_id is not None:
            params["chat_id"] = self.chat_id
        if self.user_id is not None:
            params["user_id"] = self.user_id
        if self.disable_link_preview is not None:
            params["disable_link_preview"] = self.disable_link_preview
        return params if params else None

    @property
    def body(self) -> Optional[Dict[str, Any]]:
        body: Dict[str, Any] = {
            "text": self.text,
            "attachments": [],
        }

        # format="none" switches markup off even if the bot has a default mode.
        message_format = resolve_format(self.format, self.parse_mode)
        if message_format:
            body["format"] = message_format

        if self.keyboard:
            if self.keyboard.get("type") == "inline_keyboard":
                body["attachments"].append(self.keyboard)
            else:
                body["attachments"].append({
                    "type": "inline_keyboard",
                    "payload": self.keyboard,
                })

        if self.reply_to_mid:
            body["link"] = {"mid": self.reply_to_mid, "type": "reply"}

        if self.attachments:
            body["attachments"].extend(self.attachments)

        return body
