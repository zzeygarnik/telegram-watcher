import asyncio
import inspect
import logging
import os
import signal
import sys
import time
from typing import Awaitable, Callable, Dict, List, Optional, TypeVar

from pyrogram import Client, filters, idle
from pyrogram.errors import (
    BadRequest,
    FloodWait,
    Forbidden,
    InternalServerError,
    MessageIdInvalid,
    ServiceUnavailable,
)
from pyrogram.handlers import MessageHandler

try:
    from pyrogram.types import ReplyParameters
except ImportError:
    ReplyParameters = None

import config
from storage import Storage

logging.basicConfig(
    level=getattr(logging, config.LOG_LEVEL, logging.INFO),
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("tg_mirror")
logging.getLogger("pyrogram").setLevel(logging.WARNING)

T = TypeVar("T")

app = Client(
    config.SESSION_NAME,
    api_id=config.API_ID,
    api_hash=config.API_HASH,
    workdir=config.SESSION_DIR,
    proxy=config.PROXY,
)
db = Storage(config)

msg_queue: Optional[asyncio.Queue] = None
worker_task: Optional[asyncio.Task] = None
_exit_code: int = 0
_queued_ids: set[int] = set()
# Short-lived cooldown (30s) so sibling parts of an album that just failed in
# the same burst don't hammer the API back-to-back, while periodic catchup still
# retries the album cleanly later.
_failed_album_cooldown: Dict[str, float] = {}
ALBUM_FAIL_COOLDOWN_SEC = 30.0

_alert_last_sent: Dict[str, float] = {}
_source_id: Optional[int] = None
_target_id: Optional[int] = None
_last_polled_id: int = 0

TRANSIENT_ERRORS = (
    asyncio.TimeoutError,
    InternalServerError,
    ServiceUnavailable,
    OSError,
    ConnectionError,
)
RETRY_BACKOFFS = (2, 5, 10)


def is_forwarded(message) -> bool:
    """Compatible across both Pyrogram 2.0 (forward_date) and Kurigram (forward_origin)."""
    return bool(
        getattr(message, "forward_origin", None)
        or getattr(message, "forward_date", None)
    )


def is_skippable(message) -> bool:
    """Service events and empty placeholders cannot be mirrored."""
    return bool(getattr(message, "empty", False) or getattr(message, "service", None))


def _describe_message(message) -> str:
    media = getattr(message, "media", None)
    return (
        f"id={message.id}, media={media}, "
        f"fwd={is_forwarded(message)}, group={getattr(message, 'media_group_id', None)}"
    )


def _build_reply_kwargs(func, target_reply_id: Optional[int]) -> dict:
    """Build reply argument compatible with both Kurigram (ReplyParameters) and Pyrogram."""
    if not target_reply_id:
        return {}
    params = inspect.signature(func).parameters
    if "reply_parameters" in params and ReplyParameters is not None:
        return {"reply_parameters": ReplyParameters(message_id=target_reply_id)}
    if "reply_to_message_id" in params:
        return {"reply_to_message_id": target_reply_id}
    return {}


async def send_alert(key: str, text: str) -> None:
    """Send a throttled alert to ALERT_CHAT_ID (default: Saved Messages 'me')."""
    if not config.ALERT_CHAT_ID:
        return
    now = time.monotonic()
    last = _alert_last_sent.get(key, 0.0)
    if now - last < config.ALERT_COOLDOWN_SEC:
        return
    _alert_last_sent[key] = now
    try:
        await asyncio.wait_for(
            app.send_message(config.ALERT_CHAT_ID, f"⚠️ [tg-mirror]\n{text}"),
            timeout=15,
        )
    except Exception as e:
        logger.warning("Failed to send Telegram alert (%s): %s", key, e)


async def call_with_retry(
    coro_factory: Callable[[], Awaitable[T]],
    *,
    op_name: str,
    timeout: float = config.API_TIMEOUT,
    max_retries: int = 3,
    max_flood_waits: int = 5,
) -> T:
    """Run a Telegram API call with FloodWait handling and exponential retry on transient errors."""
    attempt = 0
    flood_waits = 0

    while True:
        try:
            return await asyncio.wait_for(coro_factory(), timeout=timeout)
        except FloodWait as e:
            flood_waits += 1
            wait_sec = int(getattr(e, "value", 5)) + 1
            logger.warning(
                "⏳ FloodWait during %s: sleeping %ss (%d/%d)",
                op_name,
                wait_sec,
                flood_waits,
                max_flood_waits,
            )
            if flood_waits > max_flood_waits:
                raise
            await asyncio.sleep(wait_sec)
        except TRANSIENT_ERRORS as e:
            attempt += 1
            if attempt > max_retries:
                raise
            delay = RETRY_BACKOFFS[min(attempt - 1, len(RETRY_BACKOFFS) - 1)]
            logger.warning(
                "🔁 Transient error during %s (%s), retry %d/%d in %ss",
                op_name,
                type(e).__name__,
                attempt,
                max_retries,
                delay,
            )
            await asyncio.sleep(delay)


async def _enqueue(message) -> bool:
    """Queue message once, skipping service/empty and already-processed messages."""
    if message is None or is_skippable(message):
        return False
    if message.id in _queued_ids:
        return False
    if await db.is_processed(message.chat.id, message.id):
        return False
    _queued_ids.add(message.id)
    await msg_queue.put(message)
    return True


async def _resolve_reply_target(chat_id: int, message) -> Optional[int]:
    """Map source reply_to_message_id -> target_msg_id for replies inside the same channel."""
    if getattr(message, "external_reply", None):
        return None
    src_reply_id = getattr(message, "reply_to_message_id", None)
    if not src_reply_id:
        return None
    # Guard against cross-chat replies if reply_to_chat is exposed
    reply_chat = getattr(message, "reply_to_chat", None)
    if reply_chat is not None and getattr(reply_chat, "id", chat_id) != chat_id:
        return None
    return await db.get_target_msg_id(chat_id, src_reply_id)


# --- 1. ALBUM COLLECTOR ---
async def collect_album(client: Client, chat_id: int, msg_id: int) -> Optional[List]:
    """Poll get_media_group until two consecutive reads return the same length (debounced)."""
    prev_count = 0
    elapsed = 0.0
    last_group = None

    while elapsed < config.ALBUM_MAX_WAIT:
        await asyncio.sleep(config.ALBUM_POLL_INTERVAL)
        elapsed += config.ALBUM_POLL_INTERVAL

        try:
            group = await asyncio.wait_for(
                client.get_media_group(chat_id, msg_id),
                timeout=10,
            )
        except FloodWait as e:
            wait_sec = int(getattr(e, "value", 3)) + 1
            logger.warning("⏳ FloodWait in collect_album(%s): sleeping %ss", msg_id, wait_sec)
            await asyncio.sleep(wait_sec)
            continue
        except (ValueError, MessageIdInvalid, asyncio.TimeoutError):
            break

        last_group = group
        if len(group) == prev_count and prev_count > 0:
            group.sort(key=lambda m: m.id)
            logger.info(
                "📚 Album %s complete: %d parts in %.1fs",
                msg_id,
                len(group),
                elapsed,
            )
            return group

        prev_count = len(group)

    if last_group:
        last_group.sort(key=lambda m: m.id)
        logger.warning(
            "⚠️ Album %s stabilized by timeout after %.1fs (%d parts)",
            msg_id,
            elapsed,
            len(last_group),
        )
        return last_group

    try:
        group = await asyncio.wait_for(client.get_media_group(chat_id, msg_id), timeout=10)
        group.sort(key=lambda m: m.id)
        return group
    except Exception:
        return None


# --- 2. MIRRORING HELPERS ---
async def _copy_single_with_reply_fallback(message, target_id: int, reply_target_id: Optional[int]):
    reply_kwargs = _build_reply_kwargs(message.copy, reply_target_id)
    try:
        return await call_with_retry(
            lambda: message.copy(target_id, **reply_kwargs),
            op_name=f"copy({message.id})",
        )
    except BadRequest as e:
        if reply_kwargs and "REPLY" in str(e).upper():
            logger.warning(
                "⚠️ Reply target %s invalid for Msg %s (%s), copying without reply",
                reply_target_id,
                message.id,
                e,
            )
            return await call_with_retry(
                lambda: message.copy(target_id),
                op_name=f"copy_no_reply({message.id})",
            )
        raise


async def _copy_album_with_reply_fallback(
    client: Client,
    target_id: int,
    chat_id: int,
    first_msg_id: int,
    reply_target_id: Optional[int],
):
    reply_kwargs = _build_reply_kwargs(client.copy_media_group, reply_target_id)
    try:
        return await call_with_retry(
            lambda: client.copy_media_group(target_id, chat_id, first_msg_id, **reply_kwargs),
            op_name=f"copy_media_group({first_msg_id})",
        )
    except BadRequest as e:
        if reply_kwargs and "REPLY" in str(e).upper():
            logger.warning(
                "⚠️ Reply target %s invalid for Album %s (%s), copying without reply",
                reply_target_id,
                first_msg_id,
                e,
            )
            return await call_with_retry(
                lambda: client.copy_media_group(target_id, chat_id, first_msg_id),
                op_name=f"copy_media_group_no_reply({first_msg_id})",
            )
        raise


def _pair_source_target(source_msgs: List, sent_msgs) -> List[tuple[int, Optional[int]]]:
    if not isinstance(sent_msgs, list):
        sent_msgs = [sent_msgs] if sent_msgs is not None else []
    pairs = []
    for idx, src in enumerate(source_msgs):
        dst_id = sent_msgs[idx].id if idx < len(sent_msgs) and sent_msgs[idx] else None
        pairs.append((src.id, dst_id))
    return pairs


async def _mirror_album(client: Client, target_id: int, message) -> None:
    chat_id = message.chat.id
    msg_id = message.id
    group_id = str(message.media_group_id)

    now = time.monotonic()
    cooldown_until = _failed_album_cooldown.get(group_id, 0.0)
    if now < cooldown_until:
        return

    logger.info("📚 Album detected: group=%s (msg_id=%s)", group_id, msg_id)
    media_group = await collect_album(client, chat_id, msg_id)
    if not media_group:
        media_group = [message]

    # Re-check DB in case all parts were already processed while collecting
    if all(await db.is_processed(chat_id, m.id) for m in media_group):
        return

    first_msg = media_group[0]
    src_ids = [m.id for m in media_group]
    fwd = any(is_forwarded(m) for m in media_group)

    try:
        if fwd:
            sent = await call_with_retry(
                lambda: client.forward_messages(target_id, chat_id, src_ids),
                op_name=f"forward_album({first_msg.id})",
            )
            note = "Album mirrored (forwarded)"
        else:
            reply_target_id = await _resolve_reply_target(chat_id, first_msg)
            try:
                sent = await _copy_album_with_reply_fallback(
                    client, target_id, chat_id, first_msg.id, reply_target_id
                )
                note = "Album mirrored"
            except ValueError as e:
                logger.warning(
                    "⚠️ Can't copy album %s (%s), trying forward fallback...",
                    first_msg.id,
                    e,
                )
                sent = await call_with_retry(
                    lambda: client.forward_messages(target_id, chat_id, src_ids),
                    op_name=f"forward_album_fallback({first_msg.id})",
                )
                note = "Album mirrored (forward fallback)"

        pairs = _pair_source_target(media_group, sent)
        await db.mark_processed_many(chat_id, pairs)
        for m_id in src_ids:
            _queued_ids.discard(m_id)
        _failed_album_cooldown.pop(group_id, None)
        logger.info("✅ Sent Album %s (%d parts)", first_msg.id, len(media_group))
        await db.log_event("SENT", first_msg, note)

    except (MessageIdInvalid, ValueError, Forbidden, BadRequest) as e:
        # Permanent failure (deleted in source or uncopyable/unforwardable):
        # mark processed so periodic catchup does not spin forever every 5 minutes.
        desc = f"Permanent error on Album {first_msg.id} ({_describe_message(first_msg)}): {e}"
        logger.error("❌ %s — marking skipped", desc)
        await db.mark_processed_many(chat_id, [(m_id, None) for m_id in src_ids])
        await db.log_event("SKIPPED", first_msg, desc)
        if not isinstance(e, MessageIdInvalid):
            await send_alert(f"album_perm_{type(e).__name__}", desc)

    except Exception as e:
        # Transient/unexpected failure: DO NOT mark processed — let catchup retry cleanly.
        _failed_album_cooldown[group_id] = time.monotonic() + ALBUM_FAIL_COOLDOWN_SEC
        # Prune stale cooldown entries
        cutoff = time.monotonic()
        for k in [k for k, exp in _failed_album_cooldown.items() if exp <= cutoff]:
            _failed_album_cooldown.pop(k, None)
        raise e


async def _mirror_single(client: Client, target_id: int, message) -> None:
    chat_id = message.chat.id
    msg_id = message.id

    try:
        if is_forwarded(message):
            sent = await call_with_retry(
                lambda: message.forward(target_id),
                op_name=f"forward({msg_id})",
            )
            note = "Message mirrored (forwarded)"
        else:
            reply_target_id = await _resolve_reply_target(chat_id, message)
            try:
                sent = await _copy_single_with_reply_fallback(
                    message, target_id, reply_target_id
                )
                note = "Message mirrored"
            except ValueError as e:
                logger.warning(
                    "⚠️ Can't copy Msg %s (%s): %s — trying forward fallback...",
                    msg_id,
                    _describe_message(message),
                    e,
                )
                sent = await call_with_retry(
                    lambda: message.forward(target_id),
                    op_name=f"forward_fallback({msg_id})",
                )
                note = "Message mirrored (forward fallback)"

        target_msg_id = getattr(sent, "id", None)
        await db.mark_processed(chat_id, msg_id, target_msg_id)
        logger.info("✅ Sent Msg %s -> %s", msg_id, target_msg_id)
        await db.log_event("SENT", message, note)

    except (MessageIdInvalid, ValueError, Forbidden, BadRequest) as e:
        # Permanent failure (deleted before mirroring or Telegram refuses copy+forward):
        # mark processed with target_msg_id=NULL to prevent infinite 5-min catchup loops.
        desc = f"Permanent error on Msg {msg_id} ({_describe_message(message)}): {e}"
        logger.error("❌ %s — marking skipped", desc)
        await db.mark_processed(chat_id, msg_id, None)
        await db.log_event("SKIPPED", message, desc)
        if not isinstance(e, MessageIdInvalid):
            await send_alert(f"msg_perm_{type(e).__name__}", desc)


# --- 3. WORKER ---
async def worker_loop(client: Client, target_id: int) -> None:
    logger.info("👷 Worker started")
    while True:
        message = await msg_queue.get()
        msg_id = getattr(message, "id", None)
        try:
            chat_id = message.chat.id
            if is_skippable(message):
                continue
            if await db.is_processed(chat_id, msg_id):
                continue

            if message.media_group_id:
                await _mirror_album(client, target_id, message)
            else:
                await _mirror_single(client, target_id, message)

            # Pace bursts (e.g. during catchup) without adding latency to live single posts
            if not msg_queue.empty() and config.SEND_DELAY > 0:
                await asyncio.sleep(config.SEND_DELAY)

        except Exception as e:
            desc = f"Worker error on Msg {msg_id}: {type(e).__name__}: {e}"
            logger.error("❌ %s", desc)
            await db.log_event("ERROR", message if msg_id else "System", desc)
            await send_alert(f"worker_{type(e).__name__}", desc)
        finally:
            if msg_id is not None:
                _queued_ids.discard(msg_id)
            msg_queue.task_done()


# --- 4. BACKGROUND LOOPS ---
async def catchup(client: Client, source_id: int, *, quiet_if_empty: bool = False) -> int:
    if not quiet_if_empty:
        logger.info("🔍 Catchup: checking last %d messages...", config.HISTORY_DEPTH)

    async def _fetch():
        items = []
        async for m in client.get_chat_history(source_id, limit=config.HISTORY_DEPTH):
            items.append(m)
        return items

    messages = await call_with_retry(_fetch, op_name="catchup_history", timeout=60)

    queued = 0
    for message in reversed(messages):
        if await _enqueue(message):
            queued += 1

    if queued > 0 or not quiet_if_empty:
        logger.info("✅ Catchup: queued %d unprocessed messages", queued)
    else:
        logger.debug("Catchup: queued 0 unprocessed messages")
    return queued


async def fast_poll_loop() -> None:
    """Cheap polling safety net every FAST_POLL_INTERVAL seconds in case live updates lag."""
    global _last_polled_id
    logger.info("⚡ Fast poll started (interval=%ss)", config.FAST_POLL_INTERVAL)
    while True:
        await asyncio.sleep(config.FAST_POLL_INTERVAL)
        try:
            async def _fetch_latest():
                async for m in app.get_chat_history(_source_id, limit=1):
                    return m
                return None

            latest = await asyncio.wait_for(_fetch_latest(), timeout=20)
            if latest is None:
                continue

            latest_id = latest.id
            if _last_polled_id == 0:
                _last_polled_id = latest_id
                continue
            if latest_id <= _last_polled_id:
                continue

            gap = latest_id - _last_polled_id
            fetch_limit = min(gap + 5, config.HISTORY_DEPTH)

            async def _fetch_delta():
                items = []
                async for m in app.get_chat_history(_source_id, limit=fetch_limit):
                    if m.id <= _last_polled_id:
                        break
                    items.append(m)
                return items

            new_messages = await asyncio.wait_for(_fetch_delta(), timeout=30)

            queued = 0
            for m in reversed(new_messages):
                if await _enqueue(m):
                    queued += 1

            if queued:
                logger.info("⚡ Fast poll: queued %d new messages up to id=%s", queued, latest_id)

            _last_polled_id = latest_id

        except FloodWait as e:
            wait_sec = int(getattr(e, "value", 5)) + 1
            logger.warning("⚡ Fast poll FloodWait: sleeping %ss", wait_sec)
            await asyncio.sleep(wait_sec)
        except Exception as e:
            logger.error("⚡ Fast poll error: %s: %s", type(e).__name__, e)


async def periodic_catchup_loop() -> None:
    """Safety net catchup every CATCHUP_INTERVAL seconds."""
    await asyncio.sleep(config.CATCHUP_INTERVAL)
    while True:
        try:
            await catchup(app, _source_id, quiet_if_empty=True)
        except Exception as e:
            logger.error("🔄 Periodic catchup error: %s: %s", type(e).__name__, e)
        await asyncio.sleep(config.CATCHUP_INTERVAL)


async def keepalive_loop() -> None:
    """Ping Telegram periodically; trigger graceful exit(1) on sustained disconnect so Docker restarts fresh."""
    global _exit_code
    logger.info("💓 Keepalive started (interval=%ss)", config.KEEPALIVE_INTERVAL)
    consecutive_failures = 0
    while True:
        await asyncio.sleep(config.KEEPALIVE_INTERVAL)
        try:
            await asyncio.wait_for(app.get_me(), timeout=20)
            consecutive_failures = 0
        except Exception as e:
            consecutive_failures += 1
            logger.error(
                "💓 Keepalive ping failed (%d/3): %s: %s",
                consecutive_failures,
                type(e).__name__,
                e,
            )
            if consecutive_failures >= 3:
                logger.critical(
                    "💓 Keepalive failed 3 times in a row — initiating clean restart"
                )
                await db.log_event("ERROR", "System", f"Keepalive failed 3x: {e}; restarting")
                _exit_code = 1
                os.kill(os.getpid(), signal.SIGTERM)
                return
            await asyncio.sleep(15)


async def watchdog_loop() -> None:
    global worker_task
    logger.info("🐕 Watchdog started")
    while True:
        await asyncio.sleep(60)
        if worker_task is not None and worker_task.done():
            exc = None
            if not worker_task.cancelled():
                try:
                    exc = worker_task.exception()
                except Exception:
                    pass
            logger.critical("💀 Watchdog: worker died (exc=%s), restarting", exc)
            await send_alert("watchdog_restart", f"Worker died (exc={exc}), restarted automatically")
            worker_task = asyncio.create_task(worker_loop(app, _target_id))


# --- 5. LIVE HANDLERS ---
async def on_new_message(client: Client, message) -> None:
    logger.info("📥 Live message: %s", message.id)
    await _enqueue(message)


async def on_service_message(client: Client, message) -> None:
    logger.debug(
        "ℹ️ Service event in %s (id=%s, service=%s), skipping",
        message.chat.id,
        message.id,
        message.service,
    )


async def resolve_chat(client: Client, identifier) -> int:
    try:
        chat = await client.get_chat(identifier)
        return chat.id
    except Exception:
        async for dialog in client.get_dialogs():
            if str(dialog.chat.id) == str(identifier):
                return dialog.chat.id
            if (
                dialog.chat.username
                and dialog.chat.username.lower() == str(identifier).lower().lstrip("@")
            ):
                return dialog.chat.id
    raise ValueError(f"Chat {identifier} not found")


# --- 6. MAIN ---
async def main() -> None:
    global msg_queue, worker_task, _source_id, _target_id, _last_polled_id
    msg_queue = asyncio.Queue()

    if config.PROXY:
        logger.info(
            "🌐 Proxy: %s://%s:%s",
            config.PROXY["scheme"],
            config.PROXY["hostname"],
            config.PROXY["port"],
        )

    await db.connect()
    logger.info("🚀 Bot starting (Kurigram / Event + Poll + Catchup mode)...")
    await app.start()

    bg_tasks: List[asyncio.Task] = []
    try:
        source_id = await resolve_chat(app, config.SOURCE_CHANNEL)
        target_id = await resolve_chat(app, config.TARGET_CHANNEL)
        logger.info("🎯 Config: %s -> %s", source_id, target_id)

        _source_id = source_id
        _target_id = target_id

        try:
            await app.join_chat(source_id)
            logger.info("✅ Joined source channel %s", source_id)
        except Exception as e:
            logger.info("ℹ️ join_chat: %s (likely already a member)", e)

        logger.info("🔄 Syncing dialogs to initialize channel pts...")
        async for _ in app.get_dialogs():
            pass
        logger.info("✅ Dialogs synced")

        app.add_handler(
            MessageHandler(on_new_message, filters.chat(source_id) & ~filters.service)
        )
        app.add_handler(
            MessageHandler(on_service_message, filters.chat(source_id) & filters.service)
        )

        worker_task = asyncio.create_task(worker_loop(app, target_id))
        bg_tasks = [
            worker_task,
            asyncio.create_task(watchdog_loop()),
            asyncio.create_task(keepalive_loop()),
            asyncio.create_task(periodic_catchup_loop()),
        ]

        # Catch up any missed posts during downtime
        await catchup(app, source_id, quiet_if_empty=False)

        _last_polled_id = await db.get_max_processed_id(source_id)
        logger.info("⚡ Fast poll starting from id=%s", _last_polled_id)
        bg_tasks.append(asyncio.create_task(fast_poll_loop()))

        await idle()
    finally:
        for task in bg_tasks:
            task.cancel()
        if bg_tasks:
            await asyncio.gather(*bg_tasks, return_exceptions=True)
        try:
            await asyncio.wait_for(app.stop(), timeout=10)
        except Exception:
            pass
        await db.close()
        logger.info("🛑 Bot stopped cleanly (exit_code=%d).", _exit_code)
    if _exit_code != 0:
        sys.exit(_exit_code)


if __name__ == "__main__":
    asyncio.run(main())
