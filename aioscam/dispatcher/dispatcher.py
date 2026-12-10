"""
Main Dispatcher
"""

import asyncio
import json
import logging
from typing import Any, Dict, Iterable, List, Optional

from magic_filter import MagicFilter

from aioscam.bot import Bot
from aioscam.dispatcher.router import Router
from aioscam.dispatcher.event import EventContext
from aioscam.dispatcher.state import StateContext
from aioscam.types.update import Update
from aioscam.fsm.memory import MemoryStorage
from aioscam.fsm.storage import BaseStorage
from aioscam.exceptions import DispatcherError
from aioscam.registry import ChatRegistry

logger = logging.getLogger(__name__)


def _clip(value: Any, limit: int = 500) -> str:
    """Shorten a payload for DEBUG logging."""
    text = value if isinstance(value, str) else repr(value)
    return text if len(text) <= limit else f"{text[:limit]}… (+{len(text) - limit} chars)"


def describe_parse_error(exc: BaseException) -> str:
    """
    Describe why an update could not be parsed without quoting the update.

    ``str()`` of a pydantic ValidationError embeds the offending input
    values — message text, names, phone numbers. Only the error kind and the
    field paths are safe to put into a production log.
    """
    errors = getattr(exc, "errors", None)
    if callable(errors):
        try:
            problems = [
                f"{'.'.join(str(part) for part in item.get('loc', ()))}: {item.get('type')}"
                for item in errors(include_url=False, include_input=False, include_context=False)
            ]
            return f"{type(exc).__name__} ({'; '.join(problems[:5])})"
        except Exception:
            pass
    return type(exc).__name__


class Dispatcher(Router):
    """
    Main dispatcher for bot
    
    Dispatcher is the root router that manages event processing
    
    Usage:
        dp = Dispatcher()
        
        @dp.message_created(Command("start"))
        async def cmd_start(event):
            await event.message.answer("Hello!")
        
        await dp.start_polling(bot)
    """
    
    def __init__(
        self,
        storage: Optional[BaseStorage] = None,
        state_guard_commands: Optional[Iterable] = None,
        state_guard_callbacks: Optional[Iterable] = None,
        state_guard_hint_func: Optional[Any] = None,
        registry: Optional["ChatRegistry"] = None,
    ):
        from aioscam.config import setup_framework_logging

        super().__init__("Dispatcher")
        self.storage = storage or MemoryStorage()
        self.registry = registry
        self._running = False
        self._polling_offset: Optional[int] = None
        self._lock = asyncio.Lock()
        self._webhook_secret: Optional[str] = None
        self._webhook_stop_event: Optional[asyncio.Event] = None
        # Set by stop_polling(); created inside the running loop by _run_polling.
        self._polling_stop_event: Optional[asyncio.Event] = None
        # Strong references to fire-and-forget tasks: the event loop keeps only
        # weak ones, so an unreferenced task may be garbage-collected mid-flight.
        self._background_tasks: set = set()
        # concurrent_updates mode: the last running task per (chat_id, user_id)
        # and the semaphore bounding how many of them exist at once.
        self._lanes: Dict[Any, asyncio.Task] = {}
        self._lane_slots: Optional[asyncio.Semaphore] = None

        # StateGuard configuration (customizable)
        # Items: str (exact match) or magic_filter.F expression (startswith/contains/regexp, & | ~)
        # Use list, not set — MagicFilter is unhashable
        self._guard_allowed_commands = state_guard_commands or ['/cancel', '/start']
        self._guard_allowed_callbacks = state_guard_callbacks or ['action:cancel']
        self._guard_hint_func = state_guard_hint_func  # callable: state_name -> hint text

        # Logging follows AIOSCAM_ENV. This deliberately does not go through
        # Config(): that class requires MAX_BOT_TOKEN in the environment, while
        # the token may have been passed directly to Bot(token=...).
        setup_framework_logging("aioscam")

    @staticmethod
    def _command_guard_allowed(command: str, allowed: Iterable) -> bool:
        """
        Check whether a command is allowed during active FSM state.

        Each item in `allowed` can be:
          - str: exact match against the command (e.g. '/cancel')
          - MagicFilter (from magic_filter, e.g. F.startswith/.contains/.regexp,
            combinable via & | ~): resolved against the command string
        """
        for item in allowed:
            if isinstance(item, MagicFilter):
                try:
                    if item.resolve(command):
                        return True
                except Exception:
                    continue
            elif command == item:
                return True
        return False

    @staticmethod
    def _callback_guard_allowed(payload: str, allowed: Iterable) -> bool:
        """
        Check whether callback payload is allowed during active FSM state.

        Each item in `allowed` can be:
          - str: exact match against the full payload (backward compatible)
          - MagicFilter (from magic_filter, e.g. F.startswith/.contains/.regexp,
            combinable via & | ~): resolved against the full payload
        """
        for item in allowed:
            if isinstance(item, MagicFilter):
                try:
                    if item.resolve(payload):
                        return True
                except Exception:
                    continue
            elif payload == item:
                return True
        return False

    def _get_state_hint(self, state_name: str) -> str:
        """Get hint text for current FSM state."""
        if self._guard_hint_func:
            hint = self._guard_hint_func(state_name)
            if hint:
                return hint
        return "ожидаемые данные"

    def _extract_chat_and_user_ids(self, context):
        """
        Extract chat_id and user_id from EventContext.

        Works for both message and callback events.
        For callbacks, user_id comes from callback.user, not message.sender.
        """
        if isinstance(context, EventContext):
            return context.chat_id, context.user_id
        chat_id = None
        user_id = None

        # Try via chat property
        if hasattr(context, 'chat') and context.chat:
            chat = context.chat
            if hasattr(chat, 'chat_id'):
                chat_id = chat.chat_id
            elif isinstance(chat, dict):
                chat_id = chat.get('chat_id')

        # For callback: extract user_id from callback.user FIRST (priority)
        event = getattr(context, 'event', None)
        if event and hasattr(event, 'callback') and event.callback:
            cb = event.callback
            if isinstance(cb, dict) and 'user' in cb:
                user = cb['user']
                if isinstance(user, dict):
                    user_id = user.get('id') or user.get('user_id')
                elif hasattr(user, 'id') and user.id is not None:
                    user_id = user.id
                elif hasattr(user, 'user_id') and user.user_id is not None:
                    user_id = user.user_id

        # For messages: extract from sender
        if user_id is None and hasattr(context, 'from_user') and context.from_user:
            user = context.from_user
            if hasattr(user, 'id') and user.id is not None:
                user_id = user.id
            elif hasattr(user, 'user_id') and user.user_id is not None:
                user_id = user.user_id
            elif isinstance(user, dict):
                user_id = user.get('id') or user.get('user_id')

        return chat_id, user_id

    async def process_message(self, event, data=None) -> Any:
        """Process message event with state injection"""
        if data is None:
            data = {}

        # Extract chat_id and user_id from event
        chat_id, user_id = self._extract_chat_and_user_ids(event)

        # Create state context and inject into both data dict and event.data
        state_ctx = StateContext(self.storage, chat_id, user_id)
        data['state'] = state_ctx

        # Also inject into event.data if event is EventContext
        if hasattr(event, 'data'):
            event.data['state'] = state_ctx

        # STATE GUARD: block unauthorized commands during active FSM
        text = getattr(event, 'text', '') or ''
        if isinstance(text, str) and text.startswith('/'):
            command = text.split()[0].lower()
            if not self._command_guard_allowed(command, self._guard_allowed_commands):
                current = await state_ctx.get_state()
                if current:
                    hint = self._get_state_hint(current)
                    bot = getattr(event, 'bot', None)
                    if bot and chat_id:
                        await bot.send_message(chat_id, f"⏳ Сейчас бот ждёт: {hint}\n\nДля отмены: /cancel\nДля перезапуска: /start")
                    return None  # Block handler

        return await super().process_message(event, data)

    async def process_callback(self, event, data=None) -> Any:
        """Process callback event with state injection"""
        if data is None:
            data = {}

        # Extract chat_id and user_id from event
        chat_id, user_id = self._extract_chat_and_user_ids(event)

        # Create state context and inject into both data dict and event.data
        state_ctx = StateContext(self.storage, chat_id, user_id)
        data['state'] = state_ctx

        # Also inject into event.data if event is EventContext
        if hasattr(event, 'data'):
            event.data['state'] = state_ctx

        # STATE GUARD: block callback actions during active FSM
        payload = ''
        if hasattr(event, 'callback_data'):
            payload = event.callback_data or ''
        elif hasattr(event, 'payload'):
            payload = event.payload or ''
        if not isinstance(payload, str):
            payload = str(payload) if payload else ''

        if payload:
            if not self._callback_guard_allowed(payload, self._guard_allowed_callbacks):
                current = await state_ctx.get_state()
                if current:
                    hint = self._get_state_hint(current)
                    bot = getattr(event, 'bot', None)
                    if bot and chat_id:
                        await bot.send_message(chat_id, f"⏳ Сначала завершите текущий процесс!\n\nБот ждёт: {hint}\n\nИли нажмите /cancel для отмены")
                    return None  # Block handler

        return await super().process_callback(event, data)

    async def process_event(self, event_type: str, event, data=None) -> Any:
        """Process generic event with state injection"""
        if data is None:
            data = {}

        # Extract chat_id and user_id from event
        chat_id, user_id = self._extract_chat_and_user_ids(event)

        # Create state context and inject into both data dict and event.data
        state_ctx = StateContext(self.storage, chat_id, user_id)
        data['state'] = state_ctx

        # Also inject into event.data if event is EventContext
        if hasattr(event, 'data'):
            event.data['state'] = state_ctx

        return await super().process_event(event_type, event, data)
    
    @staticmethod
    def _collapse_backlog(updates: List[Update]) -> List[Update]:
        """
        Deduplicate a startup backlog: for each (chat_id, user_id, update_type)
        only the LAST event survives (50 stale /start presses become one).
        Original relative order of the survivors is preserved.
        """
        last_index: Dict[Any, int] = {}
        for i, update in enumerate(updates):
            context = EventContext(update, None)
            # Callback messages are authored by the bot; the actor is callback.user.
            key = (context.chat_id, context.user_id, update.update_type)
            if context.chat_id is None or context.user_id is None:
                key = (i,)  # Unknown actors must not collapse into one global bucket.
            last_index[key] = i
        keep = set(last_index.values())
        return [u for i, u in enumerate(updates) if i in keep]

    async def _drain_backlog(
        self,
        bot: Bot,
        limit: int,
        max_batches: int = 200,
    ) -> List[Update]:
        """
        Fetch available pages from the current marker with timeout=0.

        Without a saved marker MAX returns only the last update, not all history.
        Stop at an empty page or max_batches; preserve pages already fetched
        if a subsequent request fails.
        """
        backlog: List[Update] = []
        for _ in range(max_batches):
            try:
                data = await bot.get_updates(
                    marker=self._polling_offset, limit=limit, timeout=0,
                )
            except Exception:
                if not backlog:
                    raise
                logger.warning("Backlog fetch interrupted; processing %s updates already received", len(backlog))
                break
            batch = data.get("updates", [])
            marker = data.get("marker")
            if marker is not None:
                self._polling_offset = marker
            if not batch:
                break
            for raw in batch:
                try:
                    if isinstance(raw, str):
                        raw = json.loads(raw)
                    backlog.append(Update(**raw))
                except Exception as e:
                    logger.error(f"Error parsing backlog update: {describe_parse_error(e)}")
        return backlog

    async def start_polling(
        self,
        bot: Bot,
        skip_updates: bool = True,
        timeout: int = 30,
        limit: int = 100,
        backlog: Optional[str] = None,
        *,
        handle_signals: bool = False,
        concurrent_updates: bool = False,
        max_concurrent_updates: int = 64,
        shutdown_timeout: float = 10.0,
    ) -> None:
        """
        Start polling for updates

        Args:
            bot: Bot instance
            skip_updates: Legacy switch — True maps to backlog="skip",
                          False to backlog="process". Ignored when
                          ``backlog`` is passed explicitly.
            timeout: Long polling timeout
            limit: Updates limit per request
            backlog: What to do with updates accumulated while the bot was
                     down: "skip" — drop them; "process" — dispatch all;
                     "collapse" — dispatch only the last event per
                     (chat, user, type). With a registry attached,
                     registry-relevant events are applied to the database
                     in ALL modes before the policy drops anything.
            handle_signals: Install SIGINT/SIGTERM handlers that stop polling
                     gracefully (storage and registry are closed). Off by
                     default so an application that manages its own signal
                     handling is not overridden. Without it a plain
                     ``systemctl stop`` kills the process with no cleanup.
            concurrent_updates: False (default) — a batch is fully processed
                     before the next long poll; nothing is acknowledged ahead
                     of processing, but one slow handler (an AI generation, a
                     big upload) delays every other user. True — updates are
                     handed to background tasks and polling continues at once;
                     updates of the same (chat, user) still run strictly in
                     order. The price: updates that were in flight during a
                     crash are not re-delivered.
            max_concurrent_updates: Upper bound on (chat, user) lanes running
                     at once in concurrent mode; polling waits when it is hit.
            shutdown_timeout: Seconds to let in-flight concurrent handlers
                     finish on stop before they are cancelled.
        """
        if max_concurrent_updates < 1:
            raise DispatcherError("max_concurrent_updates must be at least 1")
        policy = backlog if backlog is not None else ("skip" if skip_updates else "process")
        if policy not in ("skip", "process", "collapse"):
            raise DispatcherError(
                f"Unknown backlog policy: {policy!r}",
                hint='use "skip", "process" or "collapse"',
            )
        async with self._lock:
            if self._running:
                raise DispatcherError(
                    "Polling is already running",
                    hint="call stop_polling() first, or check for a duplicate start_polling() call",
                )
            self._running = True

        # Created here, inside the running loop (Python 3.9 binds an Event to
        # the loop that is current at construction time).
        self._polling_stop_event = asyncio.Event()
        self._lane_slots = asyncio.Semaphore(max_concurrent_updates) if concurrent_updates else None
        remove_signal_handlers = self._install_signal_handlers() if handle_signals else None

        try:
            await self._run_polling(bot, timeout, limit, policy)
        finally:
            if remove_signal_handlers is not None:
                remove_signal_handlers()
            async with self._lock:
                self._running = False
            # Handlers still running in concurrent mode use the storage and
            # the registry: let them finish (or cancel them) before closing.
            await self._drain_lanes(shutdown_timeout)
            self._lane_slots = None
            await self.storage.close()
            if self.registry is not None:
                await self.registry.close()

    def _install_signal_handlers(self):
        """Stop polling on SIGINT/SIGTERM; returns a callable that uninstalls."""
        import signal

        loop = asyncio.get_running_loop()
        installed = []

        def _on_signal():
            logger.info("Shutdown signal received, stopping polling...")
            self._request_stop()

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, _on_signal)
                installed.append(sig)
            except (NotImplementedError, RuntimeError, ValueError):
                # Windows event loops, or not the main thread.
                pass

        def _remove():
            for sig in installed:
                try:
                    loop.remove_signal_handler(sig)
                except (NotImplementedError, RuntimeError, ValueError):
                    pass

        return _remove

    def _request_stop(self) -> None:
        """Ask the polling loop to exit now, interrupting a pending long poll."""
        self._running = False
        if self._polling_stop_event is not None:
            self._polling_stop_event.set()

    def _spawn_background(self, coro) -> None:
        """Start a fire-and-forget task and keep it referenced until it ends."""
        task = asyncio.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def _drain_lanes(self, timeout: float) -> None:
        """Wait for concurrent handlers; cancel whatever outlives the timeout."""
        pending = [task for task in self._lanes.values() if not task.done()]
        if not pending:
            return
        logger.info(f"Waiting for {len(pending)} in-flight update handlers...")
        _, not_done = await asyncio.wait(pending, timeout=timeout)
        for task in not_done:
            task.cancel()
        if not_done:
            logger.warning(f"Cancelled {len(not_done)} update handlers after {timeout}s shutdown timeout")
            await asyncio.gather(*not_done, return_exceptions=True)
        self._lanes.clear()

    async def _run_polling(self, bot: Bot, timeout: int, limit: int, policy: str) -> None:
        logger.info("Starting polling...")

        # Telemetry: fire-and-forget anonymous usage ping (independent of auto_brand)
        if getattr(bot, 'auto_telemetry', True):
            try:
                self._spawn_background(bot._send_telemetry("polling_start"))
            except TypeError:
                pass

        # Delete webhook if active
        try:
            subscriptions = await bot.get_subscriptions()
            if subscriptions:
                # subscriptions can be list of URLs (strings) or list of dicts
                logger.info(f"Found {len(subscriptions)} webhook subscriptions, deleting...")
                for sub in subscriptions:
                    if isinstance(sub, dict):
                        url = sub.get("url")
                    else:
                        url = str(sub)
                    if url:
                        await bot.unsubscribe_webhook(url=url)
                        logger.info(f"Deleted webhook: {url}")
            else:
                logger.info("No active webhook subscriptions found")
        except Exception as e:
            logger.warning(f"Failed to check/delete webhook: {e}")
        
        # ── Backlog phase ────────────────────────────────────────────────
        if self.registry is not None:
            await self.registry.start()
            # Resume from the persisted marker so downtime events are
            # still in the drained backlog (within Max queue retention)
            try:
                saved = await self.registry.get_marker()
                if saved is not None:
                    self._polling_offset = saved
                    logger.info(f"Resuming polling from persisted marker: {saved}")
            except Exception as e:
                logger.warning(f"Failed to load persisted marker: {e}")

        try:
            pending = await self._drain_backlog(bot, limit=limit)
        except Exception as e:
            logger.warning(f"Backlog drain failed, continuing live: {e}")
            pending = []

        if pending:
            # Registry state is updated from the FULL ordered backlog in every
            # mode — bot_added/bot_removed sequences must never be collapsed
            if self.registry is not None:
                for update in pending:
                    await self.registry.apply_update(update)

            if policy == "skip":
                logger.info(f"Backlog: {len(pending)} pending updates dropped (skip)")
                pending = []
            elif policy == "collapse":
                collapsed = self._collapse_backlog(pending)
                logger.info(
                    f"Backlog: {len(pending)} pending updates collapsed to {len(collapsed)}"
                )
                pending = collapsed
            else:
                logger.info(f"Backlog: processing all {len(pending)} pending updates")

            await self._process_batch(bot, pending, apply_registry=False)

        if self.registry is not None and self._polling_offset is not None:
            try:
                await self.registry.set_marker(self._polling_offset)
            except Exception as e:
                logger.warning(f"Failed to persist marker: {e}")


        retry_count = 0
        max_retry_delay = 30
        stop_event = self._polling_stop_event or asyncio.Event()
        # One waiter for the whole loop: it completes when stop is requested.
        stop_waiter = asyncio.ensure_future(stop_event.wait())

        try:
            while self._running:
                try:
                    # Race the long poll against the stop request, so that
                    # stop_polling() returns promptly instead of after up to
                    # `timeout` seconds of an idle long poll.
                    request = asyncio.ensure_future(bot.get_updates(
                        marker=self._polling_offset,
                        limit=limit,
                        timeout=timeout,
                    ))
                    try:
                        await asyncio.wait({request, stop_waiter}, return_when=asyncio.FIRST_COMPLETED)
                    finally:
                        if not request.done():
                            request.cancel()
                            await asyncio.gather(request, return_exceptions=True)
                    if request.cancelled():
                        break  # stop was requested while the long poll was idle
                    updates_data = request.result()

                    # Extract updates and marker from response
                    updates_response = updates_data.get("updates", [])
                    api_marker = updates_data.get("marker")

                    # Reset retry count on success
                    retry_count = 0

                    if updates_response:
                        logger.info(f"Received {len(updates_response)} updates")

                        batch = []
                        for update_data in updates_response:
                            try:
                                # Handle string updates
                                if isinstance(update_data, str):
                                    update_data = json.loads(update_data)

                                # DEBUG only and clipped: an update carries message
                                # texts, names and contacts (personal data).
                                if logger.isEnabledFor(logging.DEBUG):
                                    logger.debug("Raw update data: %s", _clip(update_data))

                                update = Update(**update_data)
                                batch.append(update)
                            except Exception as e:
                                update_type = update_data.get("update_type") if isinstance(update_data, dict) else None
                                logger.error(
                                    f"Skipping an update that could not be parsed "
                                    f"(type={update_type!r}): {describe_parse_error(e)}"
                                )
                                # Full detail, including the payload, only at DEBUG.
                                logger.debug("Problematic update data: %s", _clip(update_data), exc_info=True)
                                # Continue processing other updates
                                continue
                        if self._lane_slots is not None:
                            # Concurrent mode: hand over and keep polling.
                            await self._spawn_batch(bot, batch)
                        else:
                            # Complete this batch before acknowledging its marker or
                            # closing storage. Independent users still run concurrently.
                            await self._process_batch(bot, batch)

                    # Update marker from API response (not from update body!)
                    if api_marker is not None:
                        self._polling_offset = api_marker
                        if self.registry is not None and updates_response:
                            try:
                                await self.registry.set_marker(api_marker)
                            except Exception as e:
                                logger.warning(f"Failed to persist marker: {e}")

                except Exception as e:
                    retry_count += 1
                    logger.error(f"Error in polling loop (retry {retry_count}): {e}")

                    # Exponential backoff, interruptible by stop_polling()
                    delay = min(2 ** retry_count, max_retry_delay)
                    logger.info(f"Retrying in {delay} seconds...")
                    try:
                        await asyncio.wait_for(asyncio.shield(stop_waiter), timeout=delay)
                    except asyncio.TimeoutError:
                        pass

        except KeyboardInterrupt:
            logger.info("Polling stopped by user")
        finally:
            stop_waiter.cancel()

    async def _process_batch(self, bot: Bot, updates: List[Update], apply_registry: bool = True) -> None:
        groups: Dict[Any, List[Update]] = {}
        for update in updates:
            if apply_registry and self.registry is not None:
                await self.registry.apply_update(update)
            context = EventContext(update, bot)
            groups.setdefault((context.chat_id, context.user_id), []).append(update)

        async def process_group(group):
            for update in group:
                await self._process_update(bot, update)

        await asyncio.gather(*(process_group(group) for group in groups.values()))

    async def _spawn_batch(self, bot: Bot, updates: List[Update]) -> None:
        """
        Concurrent mode: start (or extend) one lane per (chat_id, user_id).

        A lane runs its updates one after another and starts only after the
        previous lane of the same key has finished, so a user's messages are
        never processed out of order even across batches. Different users run
        in parallel, bounded by the lane semaphore.
        """
        groups: Dict[Any, List[Update]] = {}
        for update in updates:
            if self.registry is not None:
                await self.registry.apply_update(update)
            context = EventContext(update, bot)
            groups.setdefault((context.chat_id, context.user_id), []).append(update)

        for key, group in groups.items():
            await self._lane_slots.acquire()  # backpressure on the polling loop
            self._lanes[key] = asyncio.create_task(
                self._run_lane(bot, key, group, self._lanes.get(key), self._lane_slots)
            )

    async def _run_lane(self, bot: Bot, key: Any, group: List[Update], previous, slots) -> None:
        try:
            if previous is not None:
                await asyncio.wait({previous})  # never raises; just orders the lanes
            for update in group:
                await self._process_update(bot, update)
        finally:
            slots.release()
            if self._lanes.get(key) is asyncio.current_task():
                del self._lanes[key]

    async def feed_update(self, bot: Bot, update: Update) -> None:
        """Ingest a webhook update; propagate handler errors so delivery can retry."""
        if self.registry is not None:
            await self.registry.apply_update(update)
        await self._process_update(bot, update, raise_errors=True)
    
    async def stop_polling(self) -> None:
        """
        Stop polling.

        A long poll that is waiting for updates is interrupted, so
        ``start_polling()`` returns promptly; a batch that is already being
        processed is allowed to finish first.
        """
        self._request_stop()

    def stop_webhook(self) -> None:
        """
        Programmatically stop the webhook server started by handle_webhook().

        Example:
            asyncio.get_event_loop().call_later(60, dp.stop_webhook)
        """
        if hasattr(self, "_webhook_stop_event") and self._webhook_stop_event:
            self._webhook_stop_event.set()

    async def _process_update(self, bot: Bot, update: Update, *, raise_errors: bool = False) -> None:
        """
        Process single update

        Args:
            bot: Bot instance
            update: Update object
        """
        try:
            event_type = update.event_type
            event = update.event

            if not event_type or not event:
                # Field names only: the repr of an update contains its content.
                logger.warning(
                    "Update without update_type ignored (fields: %s)",
                    sorted(getattr(update, "model_fields_set", ())),
                )
                return

            # Create event context with shared data dict
            # The parsed update as plain JSON values under the model field names
            # (message.from_user, body.entities). A field whose value is None is
            # absent, so raw.get("message", {}).get("body", {}) works, and an
            # attachment type is the string "image", not an enum member.
            context = EventContext(event, bot, data={
                'raw_update': (update.model_dump(mode="json", exclude_none=True)
                               if hasattr(update, 'model_dump') else {})
            })

            # Process based on type
            if event_type == "message_created":
                await self.process_message(context)
            elif event_type == "message_edited":
                await self.process_event('message_edited', context)
            elif event_type == "message_callback":
                # process_callback() handles state injection via _extract_chat_and_user_ids
                await self.process_callback(context)
            elif event_type == "message_removed":
                await self.process_event('message_removed', context)
            else:
                await self.process_event(event_type, context)
        
        except Exception as e:
            logger.error(f"Error processing update: {e}", exc_info=True)
            if raise_errors:
                raise
    
    async def handle_webhook(
        self,
        bot: Bot,
        host: str = "0.0.0.0",
        port: int = 8080,
        path: str = "/webhook",
        secret_token: Optional[str] = None,
    ) -> None:
        """
        Start webhook server (aiohttp).

        Runs until SIGINT (Ctrl+C) or SIGTERM (systemd stop).
        Can also be stopped programmatically via stop_webhook().

        Args:
            bot: Bot instance
            host: Server host
            port: Server port
            path: Webhook path
            secret_token: Secret token — validated via X-Max-Bot-Api-Secret header
        """
        import signal
        from aiohttp import web
        from aioscam.webhook.aiohttp import AiohttpWebhookHandler

        # Telemetry: fire-and-forget anonymous usage ping (independent of auto_brand)
        if getattr(bot, 'auto_telemetry', True):
            try:
                self._spawn_background(bot._send_telemetry("webhook_start"))
            except TypeError:
                pass

        if self.registry is not None:
            await self.registry.start()

        self._webhook_secret = secret_token
        self._webhook_stop_event = asyncio.Event()
        app = web.Application()

        webhook_handler = AiohttpWebhookHandler(bot, self, path=path, secret_token=secret_token)
        app.router.add_post(path, webhook_handler.handle)

        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, host, port)

        loop = asyncio.get_running_loop()

        def _signal_handler():
            logger.info("Shutdown signal received, stopping webhook...")
            self._webhook_stop_event.set()

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, _signal_handler)
            except (NotImplementedError, RuntimeError):
                # Windows doesn't support add_signal_handler
                pass

        try:
            await site.start()
            logger.info(f"Webhook running on http://{host}:{port}{path}")
            await self._webhook_stop_event.wait()
        finally:
            for sig in (signal.SIGINT, signal.SIGTERM):
                try:
                    loop.remove_signal_handler(sig)
                except (NotImplementedError, RuntimeError):
                    pass
            await runner.cleanup()
            await self.storage.close()
            if self.registry is not None:
                await self.registry.close()
            logger.info("Webhook server stopped")
    
    async def shutdown(self) -> None:
        """Shutdown dispatcher and close resources"""
        await self.stop_polling()
        await self.storage.close()
        if self.registry is not None:
            await self.registry.close()
