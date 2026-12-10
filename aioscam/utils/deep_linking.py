"""
Deep linking utilities
"""

import re
from urllib.parse import parse_qs, urlparse, quote, unquote

# Documented limits (dev.max.ru): a ?start= payload longer than 128 characters
# is not passed to the bot at all; a ?startapp= payload may hold up to 512
# characters of Latin letters, digits, "_" and "-", otherwise it is removed.
START_PAYLOAD_MAX = 128
STARTAPP_PAYLOAD_MAX = 512
_STARTAPP_PAYLOAD = re.compile(r"[A-Za-z0-9_-]*")


def create_deep_link(bot_username: str, payload: str) -> str:
    """
    Create deep link for bot

    Usage:
        link = create_deep_link("my_bot", "ref_12345")
        # Returns: https://max.ru/my_bot?start=ref_12345

    The bot receives ``bot_started`` with this payload; a user who already
    has a running dialog with the bot gets another ``bot_started`` on every
    further visit through the link.

    Args:
        bot_username: Bot username (without @)
        payload: Deep link payload (will be URL-encoded if needed), at most
                 128 characters — MAX silently drops a longer one

    Returns:
        Deep link URL

    Raises:
        ValueError: payload longer than 128 characters
    """
    if len(payload) > START_PAYLOAD_MAX:
        raise ValueError(
            f"Deep link payload is {len(payload)} characters; MAX passes at most "
            f"{START_PAYLOAD_MAX} and drops a longer payload entirely"
        )
    return f"https://max.ru/{bot_username}?start={quote(payload, safe='')}"


def create_webapp_deep_link(bot_username: str, payload: str = "") -> str:
    """
    Create a deep link that opens the bot's mini-app.

    Usage:
        link = create_webapp_deep_link("my_bot", "order_42")
        # Returns: https://max.ru/my_bot?startapp=order_42

    The payload arrives in the mini-app as ``initData.start_param``.

    Args:
        bot_username: Bot username (without @)
        payload: Up to 512 characters of Latin letters, digits, "_" and "-"

    Raises:
        ValueError: payload too long or with characters MAX would strip
    """
    if len(payload) > STARTAPP_PAYLOAD_MAX or not _STARTAPP_PAYLOAD.fullmatch(payload):
        raise ValueError(
            "Mini-app payload must be at most 512 characters of A-Z, a-z, 0-9, '_' or '-'"
        )
    if not payload:
        return f"https://max.ru/{bot_username}?startapp"
    return f"https://max.ru/{bot_username}?startapp={payload}"


def create_group_deep_link(bot_username: str, group_id: int, payload: str = "") -> str:
    """
    Create deep link for adding bot to group

    The ``add_to_group`` format is not described on dev.max.ru (MAX documents
    ``?start=`` and ``?startapp=`` for bots), so its behaviour is unconfirmed.
    The payload is not delivered with ``bot_added``: that update carries only
    ``chat_id`` and ``is_channel``.

    Args:
        bot_username: Bot username
        group_id: Group ID
        payload: Optional payload
    
    Returns:
        Deep link URL
    """
    if payload:
        return f"https://max.ru/{bot_username}?add_to_group={group_id}&start={quote(payload, safe='')}"
    return f"https://max.ru/{bot_username}?add_to_group={group_id}"


def parse_deep_link(url: str) -> dict:
    """
    Parse deep link and extract payload
    
    Args:
        url: Deep link URL
    
    Returns:
        Dict with bot_username, payload, group_id (if present)
    """
    result = {
        "bot_username": None,
        "payload": None,
        "group_id": None,
    }
    
    if not url.startswith("https://max.ru/"):
        return result

    parsed = urlparse(url)
    result["bot_username"] = parsed.path.lstrip("/")

    params = {k: v[0] for k, v in parse_qs(parsed.query).items()}

    if "start" in params:
        result["payload"] = unquote(params["start"])
    if "add_to_group" in params:
        result["group_id"] = int(params["add_to_group"])

    return result
