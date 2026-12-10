"""
A loopback MAX Bot API for running the examples offline.

The server checks every request against the contract described in
docs/MAX_API_REFERENCE.md (path, method, query, body) and keeps the state a
real chat would have: sent messages, their keyboards, answered presses.
A request that breaks the contract is recorded in ``FakeMaxApi.violations``
and answered with HTTP 400 — the examples swallow some API errors, so the
tests assert on the list instead of relying on an exception.
"""

import asyncio
import contextlib
import importlib.util
import logging
import re
import socket
import sys
from pathlib import Path
from types import SimpleNamespace

from aiohttp import web
from aiohttp.test_utils import TestServer

from aioscam import Bot, Dispatcher
from aioscam.filters.base import AndFilter, NotFilter, OrFilter
from aioscam.filters.builtin import Command
from aioscam.limiter import RateLimitConfig

TOKEN = "offline-examples-token"
EXAMPLES_DIR = Path(__file__).resolve().parents[1] / "examples"

BOT_ID = 9000
BOT_USERNAME = "offline_examples_bot"
USER_ID = 7001
DIALOG_ID = 55001      # chat_id of the dialog between USER_ID and the bot
GROUP_ID = -77001

BUTTON_TYPES = {"callback", "link", "request_geo_location", "request_contact", "open_app", "message", "clipboard"}
WIDE_BUTTONS = {"link", "open_app", "request_geo_location", "request_contact"}
MEDIA_TYPES = {"image", "video", "audio", "file"}
ATTACHMENT_TYPES = MEDIA_TYPES | {"sticker", "contact", "inline_keyboard", "share", "location"}
ACTIONS = {"typing_on", "sending_photo", "sending_video", "sending_audio", "sending_file", "mark_seen"}
UPDATE_TYPES = {
    "message_created", "message_callback", "message_edited", "message_removed", "bot_added", "bot_removed",
    "dialog_muted", "dialog_unmuted", "dialog_cleared", "dialog_removed", "user_added", "user_removed",
    "bot_started", "bot_stopped", "chat_title_changed", "message_chat_created",
}
WEBHOOK_SECRET = re.compile(r"[a-zA-Z0-9_-]{5,256}")


class ContractViolation(Exception):
    """The request does not match the documented MAX contract."""


def _require(condition, problem):
    if not condition:
        raise ContractViolation(problem)


def _check_keyboard(payload):
    _require(isinstance(payload, dict) and set(payload) == {"buttons"}, f"keyboard payload must be {{buttons}}: {payload!r}")
    rows = payload["buttons"]
    _require(isinstance(rows, list) and 1 <= len(rows) <= 30, "a keyboard has 1-30 rows")
    _require(sum(len(row) for row in rows) <= 210, "a keyboard has at most 210 buttons")
    for row in rows:
        _require(isinstance(row, list) and row, "a keyboard row is a non-empty list")
        kinds = set()
        for button in row:
            _require(isinstance(button, dict), "a button is an object")
            kind = button.get("type")
            _require(kind in BUTTON_TYPES, f"unknown button type {kind!r}")
            kinds.add(kind)
            text = button.get("text")
            _require(isinstance(text, str) and 1 <= len(text) <= 128, f"button text must be 1-128 characters: {text!r}")
            allowed = {"type", "text"}
            if kind in ("callback", "clipboard"):
                allowed |= {"payload", "intent"}
                _require(isinstance(button.get("payload"), str) and len(button["payload"]) <= 1024,
                         f"{kind} button needs a payload of at most 1024 characters")
            elif kind == "link":
                allowed |= {"url"}
                _require(isinstance(button.get("url"), str) and 1 <= len(button["url"]) <= 2048,
                         "link button needs a url of at most 2048 characters")
            elif kind == "open_app":
                allowed |= {"web_app", "contact_id", "payload"}
                _require("web_app" in button or "contact_id" in button, "open_app button needs web_app or contact_id")
            elif kind == "request_geo_location":
                allowed |= {"quick"}
            _require(set(button) <= allowed, f"unexpected fields in a {kind} button: {sorted(set(button) - allowed)}")
        limit = 3 if kinds & WIDE_BUTTONS else 7
        _require(len(row) <= limit, f"a row with {sorted(kinds)} holds at most {limit} buttons")


class FakeMaxApi:
    """State and request checks of the loopback MAX API."""

    def __init__(self):
        self.calls = []          # (method, path, query, body) of every API request, in order
        self.violations = []     # "METHOD /path: problem" for every request that breaks the contract
        self.messages = {}       # mid -> {"chat_id", "user_id", "from_bot", "text", "attachments", ...}
        self.deleted = []        # mids removed by the bot
        self.callbacks = {}      # callback_id -> mid of the message with the pressed button
        self.answers = []        # (callback_id, body) of every POST /answers
        self.commands = None
        self.subscriptions = []
        self.chats = {}          # chat_id -> GET /chats/{chatId} result
        self.dialogs = {}        # chat_id of a dialog -> user_id of the person in it
        self.marker = 0
        self.last_update = None  # what GET /updates without a marker returns
        self._pending = []       # (update, future resolved once the bot has processed it)
        self._in_flight = []     # futures of the batch the bot is processing now
        self._wake = asyncio.Event()
        self.polling = asyncio.Event()   # set by the first long poll of the dispatcher
        self.upload_tokens = {}  # token -> {"type", "filename", "size", "uploaded"}
        self.files = {}          # name -> bytes served by GET /_files/{name}
        self.fail_next = {}      # (method, path) -> (status, payload): one prepared refusal
        self._seq = 0
        self.server = None

    # ── helpers for tests ────────────────────────────────────────────────────

    @property
    def url(self):
        return str(self.server.make_url("")).rstrip("/")

    def file_url(self, name):
        return f"{self.url}/_files/{name}"

    def bot(self, **kwargs):
        """
        A real Bot whose HTTP client talks to this server.

        Keyword arguments of the example (parse_mode, ...) are kept; only the
        address, the token and the pace of the rate limiter are replaced.
        """
        kwargs["rate_limit"] = RateLimitConfig(rate=1000, burst=1000, max_retries=0)
        kwargs["auto_telemetry"] = False  # the telemetry host is not loopback
        kwargs.pop("token", None)
        return Bot(token=TOKEN, base_url=self.url, **kwargs)

    async def deliver(self, update, timeout=10.0):
        """Hand an update to the polling bot and wait until it has been processed."""
        processed = asyncio.get_running_loop().create_future()
        self._pending.append((update, processed))
        self._wake.set()
        await asyncio.wait_for(processed, timeout)

    def requests(self, method=None, path=None):
        return [c for c in self.calls if (method is None or c[0] == method) and (path is None or c[1] == path)]

    def sent(self, since=0):
        """Bodies of POST /messages (with the query merged in as ``_query``)."""
        return [dict(body, _query=query) for method, path, query, body in self.calls[since:]
                if (method, path) == ("POST", "/messages")]

    def bot_messages(self, chat_id=None):
        return [m for m in self.messages.values()
                if m["from_bot"] and not m["deleted"] and (chat_id is None or m["chat_id"] == chat_id)]

    def _next(self, prefix):
        self._seq += 1
        return f"{prefix}.{self._seq}"

    # ── incoming updates ─────────────────────────────────────────────────────

    def user_message(self, text="", *, attachments=None, user_id=USER_ID, chat_id=DIALOG_ID,
                     chat_type="dialog", first_name="Иван", last_name="Петров", locale="ru"):
        mid = self._next("mid.user")
        if chat_type == "dialog":
            self.dialogs[chat_id] = user_id
        self.messages[mid] = {"mid": mid, "chat_id": chat_id, "user_id": user_id, "from_bot": False, "text": text,
                              "attachments": attachments or [], "chat_type": chat_type, "deleted": False}
        body = {"mid": mid, "seq": self._seq, "text": text}
        if attachments:
            body["attachments"] = attachments
        return {
            "update_type": "message_created", "timestamp": 1765000000000 + self._seq, "user_locale": locale,
            "message": {
                "sender": {"user_id": user_id, "first_name": first_name, "last_name": last_name, "is_bot": False,
                           "last_activity_time": 1765000000000},
                "recipient": {"chat_id": chat_id, "chat_type": chat_type},
                "timestamp": 1765000000000 + self._seq,
                "body": body,
            },
        }

    def button_press(self, payload, *, mid=None, user_id=USER_ID, first_name="Иван", last_name="Петров",
                     locale="ru"):
        """A message_callback for a button that is really shown in a bot message."""
        if mid is None:
            candidates = [m for m in self.messages.values() if m["from_bot"] and not m["deleted"]
                          and payload in self.button_payloads(m["mid"])]
            _require(candidates, f"no visible message has a button with payload {payload!r}")
            mid = candidates[-1]["mid"]
        message = self.messages[mid]
        callback_id = self._next("cb")
        self.callbacks[callback_id] = mid
        return {
            "update_type": "message_callback", "timestamp": 1765000000000 + self._seq, "user_locale": locale,
            "callback": {
                "timestamp": 1765000000000 + self._seq, "callback_id": callback_id, "payload": payload,
                "user": {"user_id": user_id, "first_name": first_name, "last_name": last_name, "is_bot": False,
                         "last_activity_time": 1765000000000},
            },
            # The message with the keyboard was written by the bot, not by the user who pressed.
            "message": {
                "sender": {"user_id": BOT_ID, "first_name": "Offline", "username": BOT_USERNAME, "is_bot": True},
                "recipient": {"chat_id": message["chat_id"], "chat_type": message["chat_type"]},
                "body": {"mid": mid, "seq": 1, "text": message["text"], "attachments": message["attachments"]},
            },
        }

    def bot_started(self, payload=None, *, user_id=USER_ID, chat_id=DIALOG_ID, first_name="Иван",
                    last_name="Петров", locale="ru"):
        self.dialogs[chat_id] = user_id
        update = {
            "update_type": "bot_started", "timestamp": 1765000000000, "chat_id": chat_id, "user_locale": locale,
            "user": {"user_id": user_id, "first_name": first_name, "last_name": last_name, "is_bot": False,
                     "last_activity_time": 1765000000000},
        }
        if payload is not None:
            update["payload"] = payload
        return update

    @staticmethod
    def bot_added(chat_id=GROUP_ID, is_channel=False):
        """Since November 2026 this update has no ``user``."""
        return {"update_type": "bot_added", "timestamp": 1765000000000, "chat_id": chat_id, "is_channel": is_channel}

    def button_payloads(self, mid):
        return [button.get("payload") for row in self.keyboard(mid) for button in row]

    def keyboard(self, mid):
        """Button rows of a message, [] when it has no keyboard."""
        for attachment in self.messages[mid]["attachments"]:
            if attachment.get("type") == "inline_keyboard":
                return attachment["payload"]["buttons"]
        return []

    # ── request checks ───────────────────────────────────────────────────────

    def _check_attachments(self, attachments):
        _require(isinstance(attachments, list), "attachments must be a list")
        _require(len(attachments) <= 12, "a message carries at most 12 attachments")
        kinds = [a.get("type") if isinstance(a, dict) else None for a in attachments]
        _require(kinds.count("inline_keyboard") <= 1, "a message carries at most one keyboard")
        if "file" in kinds:
            _require(set(kinds) <= {"file", "inline_keyboard"} and kinds.count("file") == 1,
                     "a file goes alone or with one keyboard")
        for attachment in attachments:
            _require(isinstance(attachment, dict) and set(attachment) == {"type", "payload"},
                     f"an attachment is {{type, payload}}: {attachment!r}")
            kind, payload = attachment["type"], attachment["payload"]
            _require(kind in ATTACHMENT_TYPES, f"unknown attachment type {kind!r}")
            if kind == "inline_keyboard":
                _check_keyboard(payload)
            elif kind in MEDIA_TYPES and not (kind == "image" and isinstance(payload, dict) and "url" in payload):
                token = payload.get("token") if isinstance(payload, dict) else None
                issued = self.upload_tokens.get(token)
                _require(issued is not None, f"{kind} token was not issued by POST /uploads: {token!r}")
                _require(issued["type"] == kind, f"token of a {issued['type']} upload sent as {kind}")
                _require(issued["uploaded"], f"{kind} token used before the file was uploaded")

    def _check_message_body(self, body, *, new_message):
        _require(isinstance(body, dict), "the message body must be a JSON object")
        unknown = set(body) - {"text", "attachments", "link", "notify", "format"}
        _require(not unknown, f"unknown message fields: {sorted(unknown)}")
        text = body.get("text")
        _require(text is None or (isinstance(text, str) and len(text) <= 4000), "text is a string of at most 4000 characters")
        if "format" in body:
            _require(body["format"] in ("markdown", "html"), f"format must be markdown or html: {body['format']!r}")
        if "notify" in body:
            _require(isinstance(body["notify"], bool), "notify is a boolean")
        if "link" in body:
            link = body["link"]
            _require(isinstance(link, dict) and link.get("type") in ("reply", "forward") and isinstance(link.get("mid"), str),
                     f"link is {{type: reply|forward, mid}}: {link!r}")
        if body.get("attachments") is not None:
            self._check_attachments(body["attachments"])
        if new_message:
            _require(bool(text) or bool(body.get("attachments")), "a new message needs text or attachments")

    @staticmethod
    def _query(request, allowed, required=()):
        query = dict(request.query)
        _require("access_token" not in query, "the token goes in the Authorization header, not in the query")
        unknown = set(query) - set(allowed)
        _require(not unknown, f"unknown query parameters: {sorted(unknown)}")
        for name in required:
            _require(query.get(name), f"query parameter {name} is required")
        if "disable_link_preview" in query:
            _require(query["disable_link_preview"] in ("true", "false"), "disable_link_preview is true or false")
        return query

    # ── routes ───────────────────────────────────────────────────────────────

    async def handle(self, request):
        if request.path.startswith("/_"):
            return await self._handle_storage(request)
        if (request.method, request.path) == ("GET", "/updates"):
            return await self._long_poll(request)
        try:
            body = await request.json() if request.can_read_body else None
        except ValueError:
            body = "<not JSON>"
        self.calls.append((request.method, request.path, dict(request.query), body))
        prepared = self.fail_next.pop((request.method, request.path), None)
        if prepared is not None:
            return web.json_response(prepared[1], status=prepared[0])
        try:
            _require(request.headers.get("Authorization") == TOKEN, "Authorization must carry the bare bot token")
            _require(body != "<not JSON>", "the body must be JSON")
            return web.json_response(self._dispatch(request, body))
        except ContractViolation as problem:
            self.violations.append(f"{request.method} {request.path}: {problem}")
            return web.json_response({"code": "proto.payload", "message": str(problem)}, status=400)
        except LookupError as missing:
            return web.json_response({"code": "not.found", "message": str(missing)}, status=404)

    def _dispatch(self, request, body):
        method, path = request.method, request.path
        route = (method, path)
        if route == ("GET", "/me"):
            self._query(request, ())
            return {"user_id": BOT_ID, "first_name": "Offline", "username": BOT_USERNAME, "is_bot": True,
                    "last_activity_time": 1765000000000, "commands": self.commands or []}
        if route == ("PATCH", "/me/commands"):
            return self._set_commands(request, body)
        if route == ("POST", "/messages"):
            return self._send_message(request, body)
        if route == ("PUT", "/messages"):
            return self._edit_message(request, body)
        if route == ("DELETE", "/messages"):
            return self._delete_message(request, body)
        if route == ("POST", "/answers"):
            return self._answer(request, body)
        if route == ("GET", "/subscriptions"):
            self._query(request, ())
            return {"subscriptions": list(self.subscriptions)}
        if route == ("POST", "/subscriptions"):
            return self._subscribe(request, body)
        if route == ("DELETE", "/subscriptions"):
            query = self._query(request, {"url"}, required={"url"})
            _require(body is None, "DELETE /subscriptions has no body")
            known = [s for s in self.subscriptions if s["url"] == query["url"]]
            if not known:
                return {"success": False, "code": "not.found", "message": "No such subscription"}
            self.subscriptions = [s for s in self.subscriptions if s["url"] != query["url"]]
            return {"success": True}
        if route == ("POST", "/uploads"):
            return self._issue_upload(request, body)
        chat = re.fullmatch(r"/chats/(-?\d+)(/actions|/members/me|/members)?", path)
        if chat:
            return self._chat(request, body, int(chat.group(1)), chat.group(2) or "")
        raise ContractViolation("no such method in the documented MAX Bot API")

    def _set_commands(self, request, body):
        self._query(request, ())
        _require(isinstance(body, dict) and set(body) == {"commands"}, "body is {commands: [...]}")
        commands = body["commands"]
        _require(isinstance(commands, list) and len(commands) <= 32, "at most 32 commands")
        names = []
        for command in commands:
            _require(isinstance(command, dict) and set(command) <= {"name", "description"}, f"command is {{name, description}}: {command!r}")
            name, description = command.get("name"), command.get("description")
            _require(isinstance(name, str) and 1 <= len(name) <= 64, f"command name must be 1-64 characters: {name!r}")
            _require(description is None or (isinstance(description, str) and 1 <= len(description) <= 128),
                     f"description of /{name} must be 1-128 characters")
            names.append(name)
        _require(len(names) == len(set(names)), "command names repeat")
        self.commands = commands
        return {"success": True}

    def _send_message(self, request, body):
        query = self._query(request, {"chat_id", "user_id", "disable_link_preview"})
        _require("chat_id" in query or "user_id" in query, "POST /messages needs chat_id or user_id")
        for name in ("chat_id", "user_id"):
            _require(name not in query or re.fullmatch(r"-?\d+", query[name]), f"{name} must be an integer")
        self._check_message_body(body, new_message=True)
        user_id = int(query["user_id"]) if "user_id" in query else None
        if "chat_id" in query:
            chat_id = int(query["chat_id"])
            # The reference says "chat_id or user_id". Both together are accepted only
            # when they name the same recipient: the user's own dialog with the bot.
            if user_id is not None and chat_id in self.dialogs:
                _require(self.dialogs[chat_id] == user_id,
                         f"chat_id={chat_id} and user_id={user_id} name different recipients")
        else:
            known = [chat for chat, member in self.dialogs.items() if member == user_id]
            chat_id = known[0] if known else 10_000_000 + user_id
            self.dialogs[chat_id] = user_id
        mid = self._next("mid.bot")
        self.messages[mid] = {
            "mid": mid, "chat_id": chat_id, "user_id": user_id,
            "from_bot": True, "text": body.get("text") or "", "attachments": body.get("attachments") or [],
            "format": body.get("format"), "notify": body.get("notify"),
            "chat_type": "dialog" if chat_id > 0 else "chat", "deleted": False,
        }
        return {"message": {
            "sender": {"user_id": BOT_ID, "first_name": "Offline", "is_bot": True},
            "recipient": {"chat_id": chat_id, "chat_type": self.messages[mid]["chat_type"]},
            "timestamp": 1765000000000 + self._seq,
            "body": {"mid": mid, "seq": self._seq, "text": self.messages[mid]["text"],
                     "attachments": self.messages[mid]["attachments"]},
        }}

    def _apply_edit(self, mid, body):
        message = self.messages[mid]
        if body.get("text") is not None:
            message["text"] = body["text"]
        # An omitted (or null) attachments field keeps the attachments; [] removes them.
        if body.get("attachments") is not None:
            message["attachments"] = body["attachments"]
        if "format" in body:
            message["format"] = body["format"]

    def _edit_message(self, request, body):
        query = self._query(request, {"message_id"}, required={"message_id"})
        self._check_message_body(body, new_message=False)
        message = self.messages.get(query["message_id"])
        if message is None or message["deleted"] or not message["from_bot"]:
            return {"success": False, "code": "not.found", "message": "Message not found"}
        self._apply_edit(query["message_id"], body)
        return {"success": True}

    def _delete_message(self, request, body):
        query = self._query(request, {"message_id"}, required={"message_id"})
        _require(body is None, "DELETE /messages has no body")
        message = self.messages.get(query["message_id"])
        if message is None or message["deleted"]:
            return {"success": False, "code": "not.found", "message": "Message not found"}
        if not message["from_bot"] and message["chat_type"] == "dialog":
            # In a dialog the bot removes only its own messages.
            return {"success": False, "code": "chat.denied", "message": "Not the author"}
        message["deleted"] = True
        self.deleted.append(message["mid"])
        return {"success": True}

    def _answer(self, request, body):
        query = self._query(request, {"callback_id", "disable_link_preview"}, required={"callback_id"})
        mid = self.callbacks.get(query["callback_id"])
        if mid is None:
            raise LookupError("unknown callback_id")
        _require(isinstance(body, dict) and body and set(body) <= {"message", "notification"},
                 f"body is {{message?, notification?}} with at least one of them: {body!r}")
        if "notification" in body:
            _require(isinstance(body["notification"], str), "notification is a string")
        if body.get("message") is not None:
            self._check_message_body(body["message"], new_message=False)
            # "message" replaces the message that carries the pressed button.
            self._apply_edit(mid, body["message"])
        self.answers.append((query["callback_id"], body))
        return {"success": True}

    def _get_updates(self, request):
        query = self._query(request, {"limit", "timeout", "marker", "types"})
        if "limit" in query:
            _require(1 <= int(query["limit"]) <= 1000, "limit is 1-1000")
        if "timeout" in query:
            _require(0 <= int(query["timeout"]) <= 90, "timeout is 0-90 seconds")
        if "marker" in query:
            _require(re.fullmatch(r"-?\d+", query["marker"]), "marker must be an integer")
        if "types" in query:
            unknown = set(query["types"].split(",")) - UPDATE_TYPES
            _require(not unknown, f"unknown update types: {sorted(unknown)}")
        return query

    async def _long_poll(self, request):
        """GET /updates: the dispatcher's long poll, or a one-off request of a handler."""
        if "marker" not in request.query:
            # The dispatcher's own polls (they carry the marker) would only flood the log.
            self.calls.append((request.method, request.path, dict(request.query), None))
        try:
            _require(request.headers.get("Authorization") == TOKEN, "Authorization must carry the bare bot token")
            query = self._get_updates(request)
        except ContractViolation as problem:
            self.violations.append(f"GET /updates: {problem}")
            return web.json_response({"code": "proto.payload", "message": str(problem)}, status=400)
        if "marker" not in query:
            # Without a marker MAX returns only the last update and confirms nothing.
            last = [self.last_update] if self.last_update and query.get("timeout") != "0" else []
            return web.json_response({"updates": last, "marker": self.marker})
        # A poll with the current marker confirms the previous batch: the bot has processed it.
        for processed in self._in_flight:
            if not processed.done():
                processed.set_result(None)
        self._in_flight = []
        if query.get("timeout") != "0":
            self.polling.set()
            if not self._pending:
                self._wake.clear()
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), timeout=0.05)
        batch, self._pending = self._pending, []
        self._in_flight = [processed for _, processed in batch]
        if batch:
            self.last_update = batch[-1][0]
        self.marker += len(batch)
        return web.json_response({"updates": [update for update, _ in batch], "marker": self.marker})

    def _subscribe(self, request, body):
        self._query(request, ())
        _require(isinstance(body, dict) and set(body) <= {"url", "update_types", "secret"},
                 f"body is {{url, update_types?, secret?}}: {body!r}")
        _require(isinstance(body.get("url"), str) and body["url"].startswith("https://"), "url must be https://")
        if "secret" in body:
            _require(isinstance(body["secret"], str) and WEBHOOK_SECRET.fullmatch(body["secret"]),
                     "secret must match ^[a-zA-Z0-9_-]{5,256}$")
        if "update_types" in body:
            unknown = set(body["update_types"]) - UPDATE_TYPES - {"bot_admin_permissions_changed"}
            _require(not unknown, f"unknown update types: {sorted(unknown)}")
        self.subscriptions.append({"url": body["url"], "time": 1765000000000,
                                   "update_types": body.get("update_types") or []})
        return {"success": True}

    def _issue_upload(self, request, body):
        query = self._query(request, {"type"}, required={"type"})
        _require(query["type"] in MEDIA_TYPES, f"upload type must be one of {sorted(MEDIA_TYPES)}")
        _require(body is None, "POST /uploads has no body")
        token = self._next(f"token.{query['type']}")
        self.upload_tokens[token] = {"type": query["type"], "filename": None, "size": 0, "uploaded": False}
        result = {"url": f"{self.url}/_upload/{token}"}
        if query["type"] in ("video", "audio"):
            result["token"] = token  # issued before the transfer; the upload host answers <retval>
        return result

    def _chat(self, request, body, chat_id, tail):
        if tail == "/actions":
            _require(request.method == "POST", "chat actions are sent with POST")
            self._query(request, ())
            _require(isinstance(body, dict) and set(body) == {"action"} and body["action"] in ACTIONS,
                     f"body is {{action}} with a documented action: {body!r}")
            return {"success": True}
        if tail == "" and request.method == "GET":
            self._query(request, ())
            if chat_id not in self.chats:
                raise LookupError(f"chat {chat_id} not found")
            return self.chats[chat_id]
        if tail == "/members/me" and request.method == "GET":
            self._query(request, ())
            if chat_id not in self.chats:
                raise LookupError(f"chat {chat_id} not found")
            return {"user_id": BOT_ID, "first_name": "Offline", "is_bot": True, "is_admin": True,
                    "is_owner": False, "permissions": ["write", "read_all_messages"]}
        if tail == "/members" and request.method == "POST":
            self._query(request, ())
            ids = body.get("user_ids") if isinstance(body, dict) else None
            _require(isinstance(body, dict) and set(body) == {"user_ids"} and isinstance(ids, list)
                     and 1 <= len(ids) <= 100 and all(isinstance(i, int) for i in ids),
                     f"body is {{user_ids: [1-100 integers]}}: {body!r}")
            return {"success": True}
        raise ContractViolation("no such chat method in the documented MAX Bot API")

    # ── upload and download hosts ────────────────────────────────────────────

    async def _handle_storage(self, request):
        try:
            if request.path.startswith("/_upload/"):
                return await self._receive_upload(request)
            if request.path.startswith("/_files/"):
                return self._serve_file(request)
            raise ContractViolation("unknown storage path")
        except ContractViolation as problem:
            self.violations.append(f"{request.method} {request.path}: {problem}")
            return web.json_response({"code": "proto.payload", "message": str(problem)}, status=400)

    async def _receive_upload(self, request):
        token = request.path.rsplit("/", 1)[-1]
        issued = self.upload_tokens.get(token)
        _require(request.method == "POST" and issued is not None, "upload goes with POST to the issued URL")
        _require(not issued["uploaded"], "one upload URL accepts one file")
        # The upload URL is pre-signed; the bot token must not travel to the upload host.
        _require("Authorization" not in request.headers, "the bot token must not be sent to the upload host")
        form = await request.post()
        _require(set(form) == {"data"}, f"the file goes in the multipart field 'data': {sorted(form)}")
        field = form["data"]
        _require(isinstance(field, web.FileField), "the 'data' field must be a file")
        _require(len(field.filename) <= 200, "a file name is at most 200 characters")
        content = field.file.read()
        issued.update(uploaded=True, filename=field.filename, size=len(content), content=content)
        if issued["type"] in ("video", "audio"):
            return web.Response(text="<retval>1</retval>", content_type="text/xml")
        if issued["type"] == "image":
            return web.json_response({"photos": {"offline-photo": {"token": token}}})
        return web.json_response({"fileId": self._seq, "token": token})

    def _serve_file(self, request):
        name = request.path.rsplit("/", 1)[-1]
        # Attachment tokens are sent as "Bearer <token>" to the file host.
        _require(request.headers.get("Authorization", "").startswith("Bearer "), "a download needs the attachment token")
        _require(TOKEN not in request.headers["Authorization"], "the bot token must not be sent to the file host")
        if name not in self.files:
            return web.Response(status=404)
        return web.Response(body=self.files[name], content_type="application/octet-stream")


def forbid_external_network(monkeypatch):
    """Any connection that is not loopback fails the test."""
    original_connect = socket.socket.connect
    original_resolve = socket.getaddrinfo

    def allow_host(host):
        if isinstance(host, bytes):
            host = host.decode("ascii")
        assert host in ("127.0.0.1", "::1", "localhost"), f"External network is forbidden in offline tests: {host}"

    def connect(sock, address):
        if isinstance(address, tuple):
            allow_host(address[0])
        return original_connect(sock, address)

    def resolve(host, *args, **kwargs):
        allow_host(host)
        return original_resolve(host, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket, "getaddrinfo", resolve)


async def start_fake_max_api():
    """Start the server; the caller closes ``api.server``."""
    api = FakeMaxApi()
    app = web.Application(client_max_size=64 * 1024 * 1024)
    app.router.add_route("*", "/{path:.*}", api.handle)
    api.server = TestServer(app)
    await api.server.start_server()
    return api


def load_example(name, monkeypatch, env=None):
    """
    Import examples/<name>.py as a fresh module with a dummy token and no .env.

    The examples keep their dispatcher, routers and FSM storage at module
    level, so every test gets its own copy.
    """
    monkeypatch.setenv("MAX_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("AIOSCAM_NO_DOTENV", "1")
    for key, value in (env or {}).items():
        monkeypatch.setenv(key, value)
    # run_bot.py and webapp_bot.py import their neighbours as top-level modules.
    monkeypatch.syspath_prepend(str(EXAMPLES_DIR))
    module_name = f"examples_under_test_{name}"
    spec = importlib.util.spec_from_file_location(module_name, EXAMPLES_DIR / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, module_name, module)
    spec.loader.exec_module(module)
    return module


def record_handler_errors(monkeypatch):
    """
    Polling logs a handler exception and goes on; collect them instead.

    Returns the list that receives every exception a handler (or its
    middleware) let out while an update was being processed.
    """
    errors = []
    original = Dispatcher._process_update

    async def _process_update(self, bot, update, *, raise_errors=False):
        try:
            await original(self, bot, update, raise_errors=True)
        except Exception as exc:
            errors.append(exc)
            if raise_errors:
                raise

    monkeypatch.setattr(Dispatcher, "_process_update", _process_update)
    return errors


def registered_commands(router):
    """Names of every Command(...) a router tree handles, in registration order."""
    def walk(candidate):
        yield candidate
        if isinstance(candidate, (AndFilter, OrFilter)):
            for inner in candidate.filters:
                yield from walk(inner)
        elif isinstance(candidate, NotFilter):
            yield from walk(candidate.filter)

    names = []
    for handler in router._message_handlers:
        for candidate in handler.filters:
            for found in walk(candidate):
                if isinstance(found, Command):
                    names += [name for name in found.commands if name not in names]
    for child in router._children:
        names += [name for name in registered_commands(child) if name not in names]
    return names


class FastSleep:
    """Stands in for the ``asyncio`` name of an example: its demo pauses do not slow the tests."""

    def __getattr__(self, name):
        return getattr(asyncio, name)

    @staticmethod
    async def sleep(delay, result=None):
        await asyncio.sleep(0)
        return result


class Chat:
    """A person talking to a running example; every step waits until the bot has processed it."""

    def __init__(self, api, errors, **who):
        self.api, self.errors, self.who = api, errors, who

    async def _deliver(self, update):
        mark = len(self.api.calls)
        await self.api.deliver(update)
        if self.errors:
            raise AssertionError(f"the handler raised: {self.errors[0]!r}") from self.errors[0]
        return self.api.sent(mark)

    async def say(self, text="", **kwargs):
        """Send a message; returns the messages the bot sent while handling it."""
        return await self._deliver(self.api.user_message(text, **{**self.who, **kwargs}))

    async def press(self, payload, **kwargs):
        """Press a button that is shown now; returns the messages the bot sent while handling it."""
        person = {key: value for key, value in self.who.items()
                  if key in ("user_id", "first_name", "last_name", "locale")}
        return await self._deliver(self.api.button_press(payload, **{**person, **kwargs}))

    async def event(self, update):
        return await self._deliver(update)


@contextlib.asynccontextmanager
async def running(api, module, monkeypatch, errors, *, entry="main", startup_timeout=10.0):
    """
    Run the example's own entry point against the loopback API.

    The example creates its Bot and starts long polling exactly as it does in
    production; only the API address is replaced. Yields ``bots`` and
    ``dispatchers`` the example created. On exit polling is stopped and the entry point must return cleanly.
    """
    bots, dispatchers = [], []

    def make_bot(*args, **kwargs):
        assert not args, "the examples pass Bot() arguments by keyword"
        bots.append(api.bot(**kwargs))
        return bots[-1]

    def make_dispatcher(*args, **kwargs):
        dispatchers.append(Dispatcher(*args, **kwargs))
        return dispatchers[-1]

    if hasattr(module, "Bot"):
        monkeypatch.setattr(module, "Bot", make_bot)
    if hasattr(module, "dp"):
        dispatchers.append(module.dp)
    else:
        monkeypatch.setattr(module, "Dispatcher", make_dispatcher)

    task = asyncio.ensure_future(getattr(module, entry)())
    started = asyncio.ensure_future(api.polling.wait())
    try:
        await asyncio.wait({task, started}, timeout=startup_timeout, return_when=asyncio.FIRST_COMPLETED)
        if task.done():
            task.result()  # re-raises what stopped the example before it began polling
            raise AssertionError(f"{module.__name__}.{entry}() returned without polling")
        assert started.done(), f"{module.__name__}.{entry}() did not start polling in {startup_timeout} s"
        yield SimpleNamespace(bots=bots, dispatchers=dispatchers)
    finally:
        started.cancel()
        for dispatcher in dispatchers:
            await dispatcher.stop_polling()
        if not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=10)
            except asyncio.TimeoutError:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                raise AssertionError(f"{module.__name__}.{entry}() did not stop") from None
        elif not task.cancelled() and task.exception() is not None and started.done():
            raise task.exception()


@contextlib.contextmanager
def logging_untouched():
    """The examples configure logging for a standalone process; undo it after a test."""
    root, framework = logging.getLogger(), logging.getLogger("aioscam")
    saved = (root.level, list(root.handlers), framework.level, list(framework.handlers))
    try:
        yield
    finally:
        root.setLevel(saved[0])
        root.handlers[:] = saved[1]
        framework.setLevel(saved[2])
        framework.handlers[:] = saved[3]
