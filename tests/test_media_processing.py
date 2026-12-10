"""process_input_media: size checks, upload descriptor, token extraction, file names.

Requests are mocked, except one scenario served by a loopback HTTP server.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from aioscam import Bot
from aioscam.client.client import _fit_upload_name
from aioscam.client.response import Response
from aioscam.enums.upload import UploadType
from aioscam.exceptions import ApiError
from aioscam.limiter import RateLimitConfig
from aioscam.types.attachment import InputMedia, InputMediaBuffer
from aioscam.utils.media import UPLOAD_SIZE_LIMITS, process_input_media, validate_upload_size

UPLOAD_URL = "https://upload.example.com/slot"


@pytest.fixture
def bot():
    client = MagicMock()
    client.request = AsyncMock(return_value=Response(ok=True, result={"url": UPLOAD_URL}))
    client.upload_file = AsyncMock(return_value='{"token": "file-token"}')
    client.upload_file_buffer = AsyncMock(return_value='{"token": "file-token"}')
    return Bot(token="dummy", client=client, auto_brand=False, auto_telemetry=False)


class TestSizeValidation:
    @pytest.mark.parametrize("kind", ["sticker", "", "IMAGE"])
    def test_unknown_upload_type_is_rejected(self, kind):
        with pytest.raises(ValueError, match="Unsupported upload type"):
            validate_upload_size(kind, 1)

    def test_error_names_the_type_the_size_and_the_limit(self, monkeypatch):
        monkeypatch.setitem(UPLOAD_SIZE_LIMITS, "image", 10)
        with pytest.raises(ValueError, match=r"image upload is 11 bytes; MAX limit is 10 bytes"):
            validate_upload_size("image", 11)

    def test_documented_limits(self):
        mb = 1024 ** 2
        assert UPLOAD_SIZE_LIMITS == {"image": 50 * mb, "video": 250 * mb, "audio": 256 * mb, "file": 4096 * mb}

    async def test_oversized_local_file_is_refused_before_any_request(self, bot, monkeypatch, tmp_path):
        monkeypatch.setitem(UPLOAD_SIZE_LIMITS, "file", 3)
        path = tmp_path / "report.pdf"
        path.write_bytes(b"1234")
        with pytest.raises(ValueError, match="limit"):
            await process_input_media(bot, InputMedia(str(path)))
        bot.client.request.assert_not_awaited()
        bot.client.upload_file.assert_not_awaited()

    async def test_missing_local_file_fails_before_any_request(self, bot, tmp_path):
        with pytest.raises(FileNotFoundError):
            await process_input_media(bot, InputMedia(str(tmp_path / "absent.pdf")))
        bot.client.request.assert_not_awaited()

    async def test_limit_depends_on_the_upload_type_not_on_the_file_name(self, bot, monkeypatch):
        monkeypatch.setitem(UPLOAD_SIZE_LIMITS, "image", 3)
        # An image sent as a document obeys the (larger) file limit.
        attachment = await process_input_media(bot, InputMediaBuffer(b"12345", "scan.png", UploadType.FILE))
        assert attachment["type"] == "file"
        with pytest.raises(ValueError, match="image upload is 5 bytes"):
            await process_input_media(bot, InputMediaBuffer(b"12345", "scan.png"))


class TestUploadDescriptor:
    async def test_upload_type_is_requested_from_post_uploads(self, bot):
        await process_input_media(bot, InputMediaBuffer(b"data", "photo.jpg"))
        call = bot.client.request.call_args
        assert call.args[0] == "/uploads" and call.kwargs["params"] == {"type": "image"}

    async def test_local_file_goes_to_the_issued_url(self, bot, tmp_path):
        path = tmp_path / "report.pdf"
        path.write_bytes(b"%PDF")
        attachment = await process_input_media(bot, InputMedia(str(path)))
        bot.client.upload_file.assert_awaited_once_with(UPLOAD_URL, str(path), "file")
        bot.client.upload_file_buffer.assert_not_awaited()
        assert attachment == {"type": "file", "payload": {"token": "file-token"}}

    async def test_buffer_goes_to_the_issued_url_with_its_name(self, bot):
        await process_input_media(bot, InputMediaBuffer(b"data", "notes.txt"))
        bot.client.upload_file_buffer.assert_awaited_once_with(UPLOAD_URL, b"data", "notes.txt", "file")
        bot.client.upload_file.assert_not_awaited()

    async def test_legacy_upload_url_key_is_accepted(self, bot):
        bot.client.request.return_value = Response(ok=True, result={"upload_url": UPLOAD_URL})
        await process_input_media(bot, InputMediaBuffer(b"data", "notes.txt"))
        assert bot.client.upload_file_buffer.call_args.args[0] == UPLOAD_URL

    @pytest.mark.parametrize("descriptor", [{}, {"url": ""}, {"token": "pre-token"}, None])
    async def test_descriptor_without_a_url_stops_the_upload(self, bot, descriptor):
        bot.client.request.return_value = Response(ok=True, result=descriptor)
        with pytest.raises(ValueError, match="no url"):
            await process_input_media(bot, InputMediaBuffer(b"data", "clip.mp4"))
        bot.client.upload_file_buffer.assert_not_awaited()


class TestTokenExtraction:
    async def test_image_token_comes_from_the_photos_map(self, bot):
        bot.client.upload_file_buffer.return_value = '{"photos": {"AbC123": {"token": "photo-token"}}}'
        attachment = await process_input_media(bot, InputMediaBuffer(b"data", "photo.jpg"))
        assert attachment == {"type": "image", "payload": {"token": "photo-token"}}

    async def test_image_reply_with_a_direct_token(self, bot):
        bot.client.upload_file_buffer.return_value = '{"token": "direct-token"}'
        attachment = await process_input_media(bot, InputMediaBuffer(b"data", "photo.jpg"))
        assert attachment["payload"] == {"token": "direct-token"}

    async def test_direct_token_is_used_when_the_photo_entry_has_none(self, bot):
        bot.client.upload_file_buffer.return_value = '{"photos": {"k": {}}, "token": "direct-token"}'
        attachment = await process_input_media(bot, InputMediaBuffer(b"data", "photo.jpg"))
        assert attachment["payload"] == {"token": "direct-token"}

    async def test_malformed_photo_entry_is_an_api_error(self, bot):
        bot.client.upload_file_buffer.return_value = '{"photos": {"k": "not-an-object"}}'
        with pytest.raises(ApiError, match="malformed image token"):
            await process_input_media(bot, InputMediaBuffer(b"data", "photo.jpg"))

    @pytest.mark.parametrize("raw", ['{"photos": {}}', '{"photos": {"k": {}}}', '{"photos": []}', "{}"])
    async def test_image_reply_without_any_token_is_an_api_error(self, bot, raw):
        bot.client.upload_file_buffer.return_value = raw
        with pytest.raises(ApiError, match="usable attachment token"):
            await process_input_media(bot, InputMediaBuffer(b"data", "photo.jpg"))

    @pytest.mark.parametrize("raw", ['{"token": 12345}', '{"token": null}', '{"token": {"v": 1}}', '{"token": ""}'])
    async def test_token_must_be_a_non_empty_string(self, bot, raw):
        bot.client.upload_file_buffer.return_value = raw
        with pytest.raises(ApiError, match="usable attachment token"):
            await process_input_media(bot, InputMediaBuffer(b"data", "notes.txt"))

    @pytest.mark.parametrize("raw,message", [
        ("<html>502</html>", "not valid JSON"), ('["token"]', "must be an object"), ('"token"', "must be an object"),
    ])
    async def test_unusable_file_reply_is_an_api_error(self, bot, raw, message):
        bot.client.upload_file_buffer.return_value = raw
        with pytest.raises(ApiError, match=message):
            await process_input_media(bot, InputMediaBuffer(b"data", "notes.txt"))

    async def test_preissued_token_is_not_used_for_images_and_files(self, bot):
        # Only video and audio get their token from POST /uploads.
        bot.client.request.return_value = Response(ok=True, result={"url": UPLOAD_URL, "token": "pre-token"})
        bot.client.upload_file_buffer.return_value = '{"token": "from-upload-host"}'
        attachment = await process_input_media(bot, InputMediaBuffer(b"data", "notes.txt"))
        assert attachment["payload"] == {"token": "from-upload-host"}

    async def test_video_token_from_the_reply_when_none_was_preissued(self, bot):
        bot.client.upload_file_buffer.return_value = '{"token": "late-token"}'
        attachment = await process_input_media(bot, InputMediaBuffer(b"data", "clip.mp4"))
        assert attachment == {"type": "video", "payload": {"token": "late-token"}}


class TestUploadFileName:
    """POST /uploads accepts a file name of at most 200 characters (MAX, November 2026)."""

    @pytest.mark.parametrize("name", ["a" * 200, "я" * 196 + ".pdf", "report.pdf", ""])
    def test_name_within_the_limit_is_untouched(self, name):
        assert _fit_upload_name(name) == name

    @pytest.mark.parametrize("name,suffix", [
        ("a" * 197 + ".pdf", ".pdf"),          # one character over
        ("я" * 300 + ".tar.gz", ".gz"),        # only the last suffix is the extension
        ("n" * 300, "n"),                      # no extension at all
        ("clip." + "x" * 300, "x"),            # an "extension" longer than the limit
        (".hidden" + "h" * 300, "h"),
    ])
    def test_long_name_is_cut_to_exactly_200(self, name, suffix):
        fitted = _fit_upload_name(name)
        assert len(fitted) == 200 and fitted.endswith(suffix)

    def test_the_stem_keeps_its_beginning(self):
        fitted = _fit_upload_name("Отчёт за ноябрь " + "x" * 300 + ".xlsx")
        assert fitted.startswith("Отчёт за ноябрь ") and fitted.endswith(".xlsx")

    async def test_long_local_file_name_end_to_end(self, tmp_path):
        """Real transport: POST /uploads, then the multipart upload of a file from disk."""
        seen = {}

        async def issue_slot(request):
            seen["slot_auth"] = request.headers.get("Authorization")
            seen["slot_type"] = request.query.get("type")
            return web.json_response({"url": str(request.url.with_path("/upload-host").with_query({}))})

        async def accept(request):
            seen["upload_auth"] = request.headers.get("Authorization")
            part = await (await request.multipart()).next()
            seen["field"], seen["filename"] = part.name, part.filename
            seen["content"] = bytes(await part.read())
            return web.json_response({"token": "tok", "file_id": 1})

        path = tmp_path / ("n" * 246 + ".bin")  # 250 characters; file systems allow 255 bytes
        path.write_bytes(b"payload")

        app = web.Application()
        app.router.add_post("/uploads", issue_slot)
        app.router.add_post("/upload-host", accept)
        async with TestServer(app) as server:
            bot = Bot(
                token="media-secret-token",
                base_url=str(server.make_url("/")).rstrip("/"),
                auto_brand=False,
                auto_telemetry=False,
                rate_limit=RateLimitConfig(rate=1000, burst=1000, max_retries=0),
            )
            try:
                attachment = await process_input_media(bot, InputMedia(str(path)))
            finally:
                await bot.close()

        assert attachment == {"type": "file", "payload": {"token": "tok"}}
        assert (seen["slot_auth"], seen["slot_type"]) == ("media-secret-token", "file")
        assert len(seen["filename"]) == 200 and seen["filename"].endswith(".bin")
        assert (seen["field"], seen["content"]) == ("data", b"payload")
        # The upload URL is pre-signed and may be another host: it never gets the bot token.
        assert seen["upload_auth"] is None
