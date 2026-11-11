"""
Media upload helpers — process InputMedia/InputMediaBuffer into sendable attachment dicts
"""

import json
import logging
import os
from typing import Optional, Union

from aioscam.enums.upload import UploadType
from aioscam.types.attachment import InputMedia, InputMediaBuffer
from aioscam.exceptions import ApiError

logger = logging.getLogger(__name__)

# Limits of the currently documented upload types (bytes).
UPLOAD_SIZE_LIMITS = {
    "image": 50 * 1024 ** 2,
    "video": 250 * 1024 ** 2,
    "audio": 256 * 1024 ** 2,
    "file": 4 * 1024 ** 3,
}


def validate_upload_size(upload_type: str, size: int) -> None:
    limit = UPLOAD_SIZE_LIMITS.get(upload_type)
    if limit is None:
        raise ValueError(f"Unsupported upload type: {upload_type}")
    if size > limit:
        raise ValueError(f"{upload_type} upload is {size} bytes; MAX limit is {limit} bytes")


async def process_input_media(
    bot,
    att: Union[InputMedia, InputMediaBuffer],
) -> dict:
    """
    Upload a local file or buffer to Max servers and return a ready attachment dict.

    Flow (per Max API docs):
        1. POST /uploads?type=... → {url, token?}
        2. POST multipart to url → JSON with token info
        3. Extract token (format depends on type)
        4. Return {"type": "...", "payload": {"token": "..."}}

    Args:
        bot: Bot instance
        att: InputMedia (path) or InputMediaBuffer (bytes)

    Returns:
        Attachment dict ready for send_message attachments list
    """
    size = os.path.getsize(att.path) if isinstance(att, InputMedia) else len(att.buffer)
    validate_upload_size(att.type.value, size)
    upload_info = await bot.get_upload_url(att.type)
    upload_url = upload_info.get("url") or upload_info.get("upload_url", "")
    pre_token = upload_info.get("token")  # only present for video/audio

    if not upload_url:
        raise ValueError(f"get_upload_url returned no url: {upload_info}")

    # Upload the file
    if isinstance(att, InputMedia):
        raw_response = await bot._client.upload_file(upload_url, att.path, att.type.value)
    else:
        raw_response = await bot._client.upload_file_buffer(
            upload_url, att.buffer, att.filename, att.type.value
        )

    logger.debug(f"Upload response for {att.type}: {raw_response[:200]}")

    # Extract token by type
    token = _extract_token(att.type, raw_response, pre_token)
    if not isinstance(token, str) or not token:
        raise ApiError("Upload completed without a usable attachment token")

    return {"type": att.type.value, "payload": {"token": token}}


def _extract_token(upload_type: UploadType, raw_response: str, pre_token: Optional[str]) -> str:
    """
    Extract the attachment token for an upload that the upload host accepted.

    Where the token lives depends on the type (official MAX SDK behaviour):

    * video / audio — POST /uploads issues the token *before* the transfer and
      the upload host answers ``<retval>1</retval>``, which is not JSON. The
      HTTP status was already checked by ``AioScamClient._post_upload``, so
      the pre-issued token is usable as soon as we get here. Only when no
      token was pre-issued do we look for one in the reply.
    * image — ``{"photos": {"<key>": {"token": "..."}}}``
    * file — ``{"token": "...", "file_id": ...}``
    """
    if upload_type in (UploadType.VIDEO, UploadType.AUDIO) and pre_token:
        return pre_token

    try:
        data = json.loads(raw_response)
    except (ValueError, TypeError) as exc:
        raise ApiError("Upload response is not valid JSON") from exc
    if not isinstance(data, dict):
        raise ApiError("Upload response must be an object")

    if upload_type == UploadType.IMAGE:
        photos = data.get("photos", {})
        if photos and isinstance(photos, dict):
            key = next(iter(photos))
            if not isinstance(photos[key], dict):
                raise ApiError("Upload returned malformed image token data")
            token = photos[key].get("token", "")
            if token:
                return token
        # Some image uploads return token directly

    # video/audio without a pre-issued token, file, and the generic fallback
    return data.get("token", "")
