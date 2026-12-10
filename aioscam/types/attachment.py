"""
Attachment types
"""

import base64
import hashlib
import hmac
import os
import re
from typing import Any, Dict, Optional, Union
from pydantic import field_validator
from aioscam.types.base import MaxObject
from aioscam.enums import AttachmentType
from aioscam.enums.upload import UploadType


# ── Outgoing attachment types (for sending) ──────────────────────────────────

class AttachmentPayload(MaxObject):
    """Upload token wrapper — used in outgoing attachments after file upload"""
    token: str


class AttachmentUpload(MaxObject):
    """
    Outgoing attachment ready for sending via send_message attachments list.

    Usage:
        att = AttachmentUpload(type=UploadType.IMAGE, payload=AttachmentPayload(token="..."))
        await bot.send_message(chat_id=..., text="", attachments=[att.to_dict()])
    """
    type: str
    payload: AttachmentPayload

    def to_dict(self) -> dict:
        return {"type": self.type, "payload": {"token": self.payload.token}}


# ── InputMedia classes (local files / buffers) ────────────────────────────────

_IMAGE_EXTS = {'.jpg', '.jpeg', '.png', '.gif', '.webp', '.bmp', '.tiff', '.heic'}
_VIDEO_EXTS = {'.mp4', '.mov', '.avi', '.mkv', '.webm', '.m4v', '.flv', '.ts'}
_AUDIO_EXTS = {'.mp3', '.ogg', '.wav', '.m4a', '.flac', '.aac', '.opus', '.wma'}


def _detect_type_by_ext(filename: str) -> UploadType:
    ext = os.path.splitext(filename)[1].lower()
    if ext in _IMAGE_EXTS:
        return UploadType.IMAGE
    if ext in _VIDEO_EXTS:
        return UploadType.VIDEO
    if ext in _AUDIO_EXTS:
        return UploadType.AUDIO
    return UploadType.FILE


class InputMedia:
    """
    Local file for sending as attachment.

    Automatically detects upload type by file extension.

    Usage:
        media = InputMedia("photo.jpg")            # IMAGE
        media = InputMedia("video.mp4")            # VIDEO
        media = InputMedia("doc.pdf")              # FILE
        media = InputMedia("photo.jpg", UploadType.IMAGE)  # explicit
    """

    def __init__(self, path: str, upload_type: Optional[UploadType] = None):
        self.path = path
        self.type: UploadType = upload_type or _detect_type_by_ext(path)


class InputMediaBuffer:
    """
    In-memory bytes buffer for sending as attachment.

    Usage:
        data = open("photo.jpg", "rb").read()
        media = InputMediaBuffer(data, "photo.jpg")
        media = InputMediaBuffer(data, "report.pdf", UploadType.FILE)
    """

    def __init__(
        self,
        buffer: bytes,
        filename: str = "file",
        upload_type: Optional[UploadType] = None,
    ):
        self.buffer = buffer
        self.filename = filename
        self.type: UploadType = upload_type or _detect_type_by_ext(filename)


# ── Incoming attachment types (from events) ───────────────────────────────────

class Attachment(MaxObject):
    """
    Base attachment class (incoming from events)
    """

    type: Union[AttachmentType, str]
    payload: Optional[dict] = None

    @field_validator("type", mode="before")
    @classmethod
    def _known_type(cls, value):
        try:
            return AttachmentType(value)
        except ValueError:
            return value  # Preserve future attachment types instead of dropping an update.

    def get_url(self) -> Optional[str]:
        """URL for download (from attachment payload)"""
        if isinstance(self.payload, dict):
            return self.payload.get("url")
        return None

    def get_token(self) -> Optional[str]:
        """Auth token for download"""
        if isinstance(self.payload, dict):
            return self.payload.get("token")
        return None

    def to_request(self) -> Optional[Dict[str, Any]]:
        """
        The form in which this received attachment can be sent again, or None
        when it cannot. MAX lets a message reuse an existing attachment by its
        token (image, video, audio, file).
        """
        token = self.get_token()
        if not token:
            return None
        return {"type": getattr(self.type, "value", self.type), "payload": {"token": token}}


class Image(Attachment):
    """Image attachment (incoming)"""
    type: AttachmentType = AttachmentType.IMAGE

    def get_photo_token(self) -> Optional[str]:
        """For image, token may be nested: payload.photos[key].token"""
        if isinstance(self.payload, dict):
            photos = self.payload.get("photos", {})
            if isinstance(photos, dict) and photos:
                key = next(iter(photos))
                photo = photos[key]
                if isinstance(photo, dict):
                    return photo.get("token")
            return self.payload.get("token")
        return None


class Video(Attachment):
    """Video attachment (incoming)"""
    type: AttachmentType = AttachmentType.VIDEO
    width: Optional[int] = None
    height: Optional[int] = None
    duration: Optional[int] = None
    thumbnail: Optional[Union[str, dict]] = None
    # "video" or "video_message" (a recorded round/video message). Known only
    # from the official Go SDK v2.4.6–v2.5.0; v3 dropped it and the public docs
    # and schema never had it, so treat it as optional and do not send it.
    video_type: Optional[str] = None

    @property
    def is_video_message(self) -> bool:
        return self.video_type == "video_message"

    def get_best_url(self) -> Optional[str]:
        """Return highest resolution URL available"""
        if isinstance(self.payload, dict):
            urls = self.payload.get("urls", {})
            if isinstance(urls, dict):
                for quality in ("mp4_1080", "mp4_720", "mp4_480", "mp4_360", "mp4_240", "mp4_144"):
                    if urls.get(quality):
                        return urls[quality]
        return self.get_url()


class Audio(Attachment):
    """Audio attachment (incoming)"""
    type: AttachmentType = AttachmentType.AUDIO
    duration: Optional[int] = None
    transcription: Optional[str] = None


class File(Attachment):
    """File/document attachment (incoming)"""
    type: AttachmentType = AttachmentType.FILE
    filename: Optional[str] = None
    size: Optional[int] = None


class Sticker(Attachment):
    """
    Sticker attachment. Outgoing stickers use a payload with their code.

    Payload: {url: str, code: str}
    """
    type: AttachmentType = AttachmentType.STICKER
    width: Optional[int] = None
    height: Optional[int] = None

    def get_code(self) -> Optional[str]:
        if isinstance(self.payload, dict):
            return self.payload.get("code")
        return None

    def to_request(self) -> Optional[Dict[str, Any]]:
        code = self.get_code()
        return {"type": "sticker", "payload": {"code": code}} if code else None


class Contact(Attachment):
    """
    Contact attachment (incoming).

    Payload: ``{"vcf_info": "<vCard>", "max_info": {<user>}, "hash": "<hex>"}``.

    A contact proves a phone number only when it was sent with a
    ``request_contact`` button: only then MAX adds ``hash``, which equals
    ``HMAC-SHA256(bot_token, vcf_info)``. A contact attached through 📎 or
    forwarded from the phone book has no hash and may contain anyone's number.
    Always call :meth:`verify` before binding a phone number to an account::

        contact = next(a for a in event.message.attachments if isinstance(a, Contact))
        if not contact.verify(bot.token, sender_id=event.user_id):
            await event.answer("Поделитесь своим номером кнопкой ниже")
            return
        phone = contact.phone
    """
    type: AttachmentType = AttachmentType.CONTACT

    def _payload_value(self, key: str) -> Any:
        return self.payload.get(key) if isinstance(self.payload, dict) else None

    @property
    def vcf_info(self) -> Optional[str]:
        """The raw vCard text."""
        value = self._payload_value("vcf_info")
        return value if isinstance(value, str) else None

    @property
    def max_info(self) -> Optional[Dict[str, Any]]:
        """The MAX user the contact refers to (legacy field name: tam_info)."""
        value = self._payload_value("max_info") or self._payload_value("tam_info")
        return value if isinstance(value, dict) else None

    @property
    def contact_hash(self) -> Optional[str]:
        """Signature added by MAX to contacts shared with ``request_contact``."""
        value = self._payload_value("hash")
        return value if isinstance(value, str) and value else None

    @property
    def user_id(self) -> Optional[int]:
        """ID of the MAX user the contact refers to, when present."""
        info = self.max_info or {}
        value = info.get("user_id", info.get("id"))
        return value if isinstance(value, int) else None

    @property
    def phone(self) -> Optional[str]:
        """Digits of the first ``TEL`` line of the vCard (no ``+``)."""
        match = re.search(r"^TEL[^:\r\n]*:(.+)$", self.vcf_info or "", re.MULTILINE | re.IGNORECASE)
        if not match:
            return None
        digits = re.sub(r"\D", "", match.group(1))
        return digits or None

    @property
    def full_name(self) -> Optional[str]:
        """The ``FN`` (formatted name) line of the vCard."""
        match = re.search(r"^FN[^:\r\n]*:(.+)$", self.vcf_info or "", re.MULTILINE | re.IGNORECASE)
        return match.group(1).strip() or None if match else None

    def is_signed_by(self, bot_token: str) -> bool:
        """
        Check ``hash == HMAC-SHA256(bot_token, vcf_info)`` in constant time.

        False when there is no hash (the contact was not shared with the
        ``request_contact`` button) or the signature does not match.
        """
        received, vcf = self.contact_hash, self.vcf_info
        if not received or vcf is None or not bot_token:
            return False
        # The documentation asks to hash vcf_info with real line breaks. A JSON
        # parser already produced them; a double-escaped value is handled too.
        candidates = [vcf]
        if "\\r\\n" in vcf:
            candidates.append(vcf.replace("\\r\\n", "\r\n"))
        received = received.strip()
        for text in candidates:
            digest = hmac.new(bot_token.encode(), text.encode(), hashlib.sha256).digest()
            # Hex is the documented encoding for MAX signatures; base64 is
            # accepted as well — either way it is a full HMAC comparison.
            if hmac.compare_digest(digest.hex().encode(), received.lower().encode()):
                return True
            if hmac.compare_digest(base64.b64encode(digest), received.encode()):
                return True
        return False

    def verify(self, bot_token: str, sender_id: Optional[int] = None) -> bool:
        """
        True only for a contact that is signed by MAX for this bot and — when
        ``sender_id`` is given — refers to the very user who sent the message.

        The second condition stops a user from passing off somebody else's
        signed contact as their own.
        """
        if not self.is_signed_by(bot_token):
            return False
        if sender_id is not None and self.user_id is not None and self.user_id != sender_id:
            return False
        return True

    def to_request(self) -> Optional[Dict[str, Any]]:
        payload = {"vcf_info": self.vcf_info, "contact_id": self.user_id}
        payload = {key: value for key, value in payload.items() if value is not None}
        return {"type": "contact", "payload": payload} if payload else None


class Location(Attachment):
    """Location attachment (incoming)"""
    type: AttachmentType = AttachmentType.LOCATION
    latitude: Optional[float] = None
    longitude: Optional[float] = None

    def to_request(self) -> Optional[Dict[str, Any]]:
        if self.latitude is None or self.longitude is None:
            return None
        return {"type": "location", "latitude": self.latitude, "longitude": self.longitude}


class Share(Attachment):
    """Share attachment — forwarded message link (incoming)"""
    type: AttachmentType = AttachmentType.SHARE

    def to_request(self) -> Optional[Dict[str, Any]]:
        token, url = self.get_token(), self.get_url()
        if token:
            return {"type": "share", "payload": {"token": token}}
        return {"type": "share", "payload": {"url": url}} if url else None


# ── Upload result (legacy / low-level) ───────────────────────────────────────

class Upload(MaxObject):
    """Raw upload URL result from /uploads endpoint"""
    url: Optional[str] = None
    token: Optional[str] = None


def parse_attachment(value):
    """Parse known attachments into useful types, preserving unknown payloads."""
    if isinstance(value, Attachment):
        return value
    if not isinstance(value, dict):
        return value  # Let Pydantic report malformed input.
    attachment_class = {
        "image": Image, "video": Video, "audio": Audio, "file": File,
        "sticker": Sticker, "contact": Contact, "location": Location, "share": Share,
    }.get(value.get("type"), Attachment)
    return attachment_class(**value)
