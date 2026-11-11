"""
Parse mode enum
"""

from enum import Enum


class ParseMode(str, Enum):
    """
    Text parsing modes.

    NONE means plain text: as a bot default it sends no ``format`` field, and
    passed as ``format=ParseMode.NONE`` to a send/edit call it switches markup
    off for that one message even when the bot default is MARKDOWN or HTML.
    """

    NONE = "none"
    MARKDOWN = "markdown"
    HTML = "html"
