"""
Text style enum
"""

from enum import Enum


class TextStyle(str, Enum):
    """Text formatting styles"""
    
    NONE = "none"
    BOLD = "bold"
    ITALIC = "italic"
    UNDERLINE = "underline"
    STRIKETHROUGH = "strikethrough"
    CODE = "code"
    PRE = "pre"
    MENTION = "mention"


class MarkupType(str, Enum):
    """
    Types of ``message.body.markup`` elements, as named by the MAX API.

    Incoming elements keep their raw string type; unknown future values are
    not rejected. Compare with these members: ``entity.type == MarkupType.LINK``.
    """

    STRONG = "strong"
    EMPHASIZED = "emphasized"
    MONOSPACED = "monospaced"
    LINK = "link"
    STRIKETHROUGH = "strikethrough"
    UNDERLINE = "underline"
    USER_MENTION = "user_mention"
    HEADING = "heading"
    HIGHLIGHTED = "highlighted"
    QUOTE = "quote"
