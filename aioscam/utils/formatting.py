"""
Text formatting utilities
"""

import html
from typing import Any, Optional

# Passing this as ``format=`` sends the text as plain text even when the bot
# has a default parse_mode. Equal to ParseMode.NONE.value.
PLAIN = "none"


def resolve_format(format: Any, default: Any = None) -> Optional[str]:
    """
    Decide the ``format`` field of an outgoing message.

    * ``format`` omitted (``None``/empty) → the bot's default parse mode;
    * ``format="none"`` / ``ParseMode.NONE`` → plain text, overriding the
      default (use it for text you did not write yourself: user names, poll
      options, model output — otherwise their ``*``, ``_`` or ``<a href>``
      would be rendered as markup under the bot's name);
    * anything else → that format ("markdown" / "html").

    Returns the wire value, or ``None`` when the field must be omitted.
    """
    chosen = format if format else default
    value = getattr(chosen, "value", chosen)
    if not value or value == PLAIN:
        return None
    return str(value)


def escape_html(text: Any) -> str:
    """
    Escape text for a ``format="html"`` message (``<``, ``>``, ``&``, quotes).

    Use it for every piece of text you did not write yourself (user names,
    user input) before placing it into an HTML-formatted message. The MAX
    documentation describes no escape syntax for Markdown, so for untrusted
    text in a Markdown bot send that message with ``format="none"`` instead.
    """
    return html.escape(str(text), quote=True)


class TextFormat:
    """
    Markdown helpers for ``format="markdown"`` messages.

    Syntax follows the official table
    (dev.max.ru/docs-api/use-cases/sending-messages/text-formatting).
    The helpers do not escape their argument: pass only text you control.
    """

    @staticmethod
    def bold(text: str) -> str:
        """Make text bold"""
        return f"**{text}**"

    @staticmethod
    def italic(text: str) -> str:
        """Make text italic"""
        return f"_{text}_"

    @staticmethod
    def underline(text: str) -> str:
        """Underline text. MAX uses ``++text++``; ``__text__`` is bold there."""
        return f"++{text}++"

    @staticmethod
    def strikethrough(text: str) -> str:
        """Strikethrough text"""
        return f"~~{text}~~"

    @staticmethod
    def highlight(text: str) -> str:
        """Highlighted (marked) text"""
        return f"^^{text}^^"

    @staticmethod
    def code(text: str) -> str:
        """Inline code"""
        return f"`{text}`"

    @staticmethod
    def pre(text: str, language: Optional[str] = None) -> str:
        """Code block"""
        if language:
            return f"```{language}\n{text}\n```"
        return f"```\n{text}\n```"

    @staticmethod
    def heading(text: str) -> str:
        """Heading line (all levels render the same in MAX)"""
        return f"# {text}"

    @staticmethod
    def quote(text: str) -> str:
        """Block quote; every line of ``text`` is quoted"""
        return "\n".join(f"> {line}" for line in str(text).split("\n"))

    @staticmethod
    def link(text: str, url: str) -> str:
        """Text link"""
        return f"[{text}]({url})"

    @staticmethod
    def mention(text: str, user_id: int) -> str:
        """
        User mention. ``text`` should be the user's full profile name.

        The official scheme is ``max://user/<user_id>``.
        """
        return f"[{text}](max://user/{user_id})"


# Short aliases
Bold = TextFormat.bold
Italic = TextFormat.italic
Underline = TextFormat.underline
Strikethrough = TextFormat.strikethrough
Highlight = TextFormat.highlight
Code = TextFormat.code
Pre = TextFormat.pre
Heading = TextFormat.heading
Quote = TextFormat.quote
Link = TextFormat.link
Mention = TextFormat.mention
