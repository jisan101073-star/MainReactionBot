"""Pin Manager for MainReactionBot (separate from Broadcast).

The owner sets ONE pinned message from the Manager Bot. Every Reaction Bot
(worker) sends it to its own users in their private chat and pins it there.

* New users who press /start later get the same pin automatically.
* The owner can replace it with a different pin or remove it at any time.
  Removing = unpin + delete the message (no time limit is applied by this
  code; if Telegram refuses to delete, the message is at least unpinned).
* Nothing here touches the Broadcast system or its Firebase paths.

Firebase layout (all new, under ``pin_system``):
    pin_system/active                      {pin_id, html, preview, created_at}
    pin_system/records/<bot_id>/<chat_id>  {pin_id, message_id}

If this file is missing or broken the bot runs normally, just without the
PIN button (same idea as group_manager.py).
"""

from __future__ import annotations

import asyncio
import html as _html
import logging
import time
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError
from telegram.ext import (
    ApplicationHandlerStop,
    CallbackQueryHandler,
    MessageHandler,
    filters,
)

logger = logging.getLogger(__name__)

ROOT = "pin_system"
MAX_PIN_CHARS = 3500          # plain-text length (Telegram limit is 4096)
MAX_PIN_HTML_CHARS = 3900
SEND_DELAY = 0.07             # seconds between users (stays under Telegram's rate limit)
RETRY_AFTER_INLINE_MAX = 30   # sleep up to this many seconds on a flood wait
ACTIVE_CACHE_TTL = 60.0
PROGRESS_EDIT_EVERY = 3.0
RECORD_FLUSH_EVERY = 10

_CTX_KEY = "pin_manager_ctx"
_PENDING_KEY = "pin_manager_pending"

# Module level state shared between the Manager side and the worker hook
# (both run inside the same process).
_ctx = None
_active_cache = {"value": None, "expires": 0.0}
_user_locks = {}
_job_lock = asyncio.Lock()
_tasks = set()


# ---------------------------------------------------------------------------
# Firebase helpers
# ---------------------------------------------------------------------------

def _ref(path):
    return _ctx.db.reference(f"{ROOT}/{path}" if path else ROOT)


async def _fb(func, *args, **kwargs):
    return await _ctx.firebase_call(func, *args, **kwargs)


async def _get_active(force=False):
    now = time.monotonic()
    if not force and now < _active_cache["expires"]:
        return _active_cache["value"]
    data = await _fb(_ref("active").get)
    if not isinstance(data, dict) or not data.get("pin_id") or not data.get("html"):
        data = None
    _active_cache["value"] = data
    _active_cache["expires"] = now + ACTIVE_CACHE_TTL
    return data


def _set_cache(value):
    _active_cache["value"] = value
    _active_cache["expires"] = time.monotonic() + ACTIVE_CACHE_TTL


# ---------------------------------------------------------------------------
# Telegram helpers
# ---------------------------------------------------------------------------

def _retry_seconds(exc):
    value = getattr(exc, "retry_after", 0)
    if hasattr(value, "total_seconds"):
        value = value.total_seconds()
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return 0.0


async def _remove_one(bot, chat_id, message_id):
    """Unpin, then delete one pinned message.

    Returns "ok", "gone" (user unreachable / message already gone) or
    "retry" (temporary problem - keep the record and try again later).
    """
    status = "ok"
    try:
        await bot.unpin_chat_message(chat_id=chat_id, message_id=message_id)
    except RetryAfter as exc:
        wait = _retry_seconds(exc)
        if wait > RETRY_AFTER_INLINE_MAX:
            return "retry"
        await asyncio.sleep(wait + 0.5)
        try:
            await bot.unpin_chat_message(chat_id=chat_id, message_id=message_id)
        except Exception:
            return "retry"
    except Forbidden:
        return "gone"
    except BadRequest:
        status = "ok"  # not pinned any more / message missing - still try to delete
    except TelegramError:
        return "retry"

    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
    except RetryAfter as exc:
        wait = _retry_seconds(exc)
        if wait > RETRY_AFTER_INLINE_MAX:
            return "retry"
        await asyncio.sleep(wait + 0.5)
        try:
            await bot.delete_message(chat_id=chat_id, message_id=message_id)
        except Exception:
            return "retry"
    except Forbidden:
        return "gone"
    except BadRequest:
        return status  # already deleted, or Telegram refused: it is unpinned anyway
    except TelegramError:
        return "retry"
    return status


async def _send_and_pin(bot, chat_id, html_text):
    """Send the pin message and pin it. Returns (result, message_id).

    result: "pinned", "blocked", "failed" or "deferred" (flood wait too long).
    """
    for attempt in range(2):
        try:
            sent = await bot.send_message(
                chat_id=chat_id,
                text=html_text,
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
            break
        except RetryAfter as exc:
            wait = _retry_seconds(exc)
            if wait > RETRY_AFTER_INLINE_MAX or attempt == 1:
                return "deferred", None
            await asyncio.sleep(wait + 0.5)
        except Forbidden:
            return "blocked", None
        except TelegramError as exc:
            logger.warning("Pin send failed for chat %s: %s", chat_id, exc)
            return "failed", None
    else:
        return "deferred", None

    message_id = sent.message_id
    try:
        await bot.pin_chat_message(
            chat_id=chat_id, message_id=message_id, disable_notification=True
        )
    except RetryAfter as exc:
        wait = _retry_seconds(exc)
        ok = False
        if wait <= RETRY_AFTER_INLINE_MAX:
            await asyncio.sleep(wait + 0.5)
            try:
                await bot.pin_chat_message(
                    chat_id=chat_id, message_id=message_id, disable_notification=True
                )
                ok = True
            except Exception:
                ok = False
        if not ok:
            await _quiet_delete(bot, chat_id, message_id)
            return "deferred", None
    except Forbidden:
        await _quiet_delete(bot, chat_id, message_id)
        return "blocked", None
    except TelegramError as exc:
        logger.warning("Pin failed for chat %s: %s", chat_id, exc)
        await _quiet_delete(bot, chat_id, message_id)
        return "failed", None
    return "pinned", message_id


async def _quiet_delete(bot, chat_id, message_id):
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Worker side: one user (used for new users pressing /start)
# ---------------------------------------------------------------------------

async def deliver_to_new_user(bot, bot_id, chat_id):
    """Give the active pin to one user if they do not have it yet.

    Called from the worker's /start. Never raises. Does nothing when no pin is
    active or when the Pin Manager is not ready.
    """
    if _ctx is None or bot_id is None:
        return
    try:
        active = await _get_active()
        if not active:
            return
        key = (int(bot_id), int(chat_id))
        lock = _user_locks.setdefault(key, asyncio.Lock())
        async with lock:
            record = await _fb(_ref(f"records/{int(bot_id)}/{int(chat_id)}").get)
            if isinstance(record, dict) and record.get("pin_id") == active["pin_id"]:
                return
            if isinstance(record, dict) and record.get("message_id"):
                outcome = await _remove_one(bot, int(chat_id), int(record["message_id"]))
                if outcome == "retry":
                    return
            result, message_id = await _send_and_pin(bot, int(chat_id), active["html"])
            if result == "pinned":
                await _fb(
                    _ref(f"records/{int(bot_id)}/{int(chat_id)}").set,
                    {"pin_id": active["pin_id"], "message_id": int(message_id)},
                )
            elif isinstance(record, dict):
                await _fb(_ref(f"records/{int(bot_id)}/{int(chat_id)}").delete)
        if len(_user_locks) > 2000:
            _user_locks.clear()
    except Exception:
        logger.exception("Pin Manager: could not give the pin to a new user.")


# ---------------------------------------------------------------------------
# Manager side: bulk work
# ---------------------------------------------------------------------------

def _running_app(bot_id):
    app = _ctx.running_bots.get(bot_id) or _ctx.running_bots.get(str(bot_id))
    if app is None:
        return None
    checker = _ctx.is_worker_running
    if checker is not None:
        try:
            if not checker(app):
                return None
        except Exception:
            return None
    return app


async def _load_workers(only_enabled):
    registry = await _ctx.get_managed_bots()
    workers = []
    seen = set()
    for key, record in registry.items():
        if not isinstance(record, dict):
            continue
        try:
            bot_id = int(record.get("bot_id", key))
        except (TypeError, ValueError):
            continue
        if bot_id in seen:
            continue
        seen.add(bot_id)
        if only_enabled and not record.get("enabled", False):
            continue
        workers.append({
            "id": bot_id,
            "username": str(record.get("bot_username") or f"bot_{bot_id}"),
            "record": record,
        })
    workers.sort(key=lambda w: w["username"].lower())
    return workers


async def _worker_users(worker):
    app = _running_app(worker["id"])
    users = None
    if app is not None:
        state = app.bot_data.get("state")
        if isinstance(state, dict):
            users = state.get("users")
    if users is None:
        users = await _fb(_ctx.db.reference(f"reaction_bots/{worker['id']}/users").get)
    chats = []
    seen = set()
    for key in list((users or {}).keys()):
        try:
            chat_id = int(key)
        except (TypeError, ValueError, OverflowError):
            continue
        if chat_id <= 0 or chat_id in seen:
            continue
        seen.add(chat_id)
        chats.append(chat_id)
    return chats


async def _open_bot(worker):
    """Return (bot, temp_bot). temp_bot must be shut down by the caller."""
    app = _running_app(worker["id"])
    if app is not None:
        return app.bot, None
    encrypted = worker["record"].get("token")
    if not encrypted:
        raise RuntimeError("This bot has no saved token.")
    temp_bot = _ctx.bot_class(token=_ctx.decrypt_token(encrypted))
    await temp_bot.initialize()
    return temp_bot, temp_bot


async def _close_temp(temp_bot):
    if temp_bot is not None:
        try:
            await temp_bot.shutdown()
        except Exception:
            pass


class _Progress:
    def __init__(self, bot, chat_id, message_id, title):
        self.bot = bot
        self.chat_id = chat_id
        self.message_id = message_id
        self.title = title
        self.last = 0.0
        self.lines = []

    async def update(self, text, force=False):
        now = time.monotonic()
        if not force and now - self.last < PROGRESS_EDIT_EVERY:
            return
        self.last = now
        try:
            await self.bot.edit_message_text(
                chat_id=self.chat_id,
                message_id=self.message_id,
                text=f"{self.title}\n\n{text}",
                parse_mode="HTML",
            )
        except Exception:
            pass


async def _sync_worker(worker, active, progress):
    """Bring one worker's users to the active pin (idempotent / resumable)."""
    stats = {"pinned": 0, "same": 0, "replaced": 0, "blocked": 0, "failed": 0,
             "deferred": 0, "error": ""}
    bot_id = worker["id"]
    temp_bot = None
    try:
        bot, temp_bot = await _open_bot(worker)
        chats = await _worker_users(worker)
        records = await _fb(_ref(f"records/{bot_id}").get) or {}
        if not isinstance(records, dict):
            records = {}

        pending_writes = {}
        deletions = []

        async def flush():
            if pending_writes:
                await _fb(_ref(f"records/{bot_id}").update, dict(pending_writes))
                pending_writes.clear()
            while deletions:
                await _fb(_ref(f"records/{bot_id}/{deletions.pop()}").delete)

        total = len(chats)
        for index, chat_id in enumerate(chats):
            record = records.get(str(chat_id))
            if isinstance(record, dict) and record.get("pin_id") == active["pin_id"]:
                stats["same"] += 1
                continue

            if isinstance(record, dict) and record.get("message_id"):
                outcome = await _remove_one(bot, chat_id, int(record["message_id"]))
                if outcome == "retry":
                    stats["deferred"] += 1
                    continue
                stats["replaced"] += 1

            result, message_id = await _send_and_pin(bot, chat_id, active["html"])
            if result == "pinned":
                pending_writes[str(chat_id)] = {
                    "pin_id": active["pin_id"], "message_id": int(message_id)
                }
                stats["pinned"] += 1
            else:
                if isinstance(record, dict):
                    deletions.append(str(chat_id))
                if result == "blocked":
                    stats["blocked"] += 1
                elif result == "deferred":
                    stats["deferred"] += 1
                else:
                    stats["failed"] += 1

            if len(pending_writes) >= RECORD_FLUSH_EVERY:
                await flush()
            await progress.update(
                f"@{_html.escape(worker['username'])}: {index + 1}/{total}"
            )
            await asyncio.sleep(SEND_DELAY)
        await flush()
    except Exception as exc:
        logger.exception("Pin sync failed for worker %s", bot_id)
        stats["error"] = str(exc)[:120]
    finally:
        await _close_temp(temp_bot)
    return stats


async def _clear_worker(worker, progress):
    """Unpin + delete every recorded pin of one worker."""
    stats = {"removed": 0, "gone": 0, "deferred": 0, "error": ""}
    bot_id = worker["id"]
    temp_bot = None
    try:
        records = await _fb(_ref(f"records/{bot_id}").get)
        if not isinstance(records, dict) or not records:
            return stats
        bot, temp_bot = await _open_bot(worker)
        total = len(records)
        for index, (chat_key, record) in enumerate(list(records.items())):
            try:
                chat_id = int(chat_key)
                message_id = int((record or {}).get("message_id"))
            except (TypeError, ValueError, AttributeError):
                await _fb(_ref(f"records/{bot_id}/{chat_key}").delete)
                continue
            outcome = await _remove_one(bot, chat_id, message_id)
            if outcome == "retry":
                stats["deferred"] += 1
            else:
                await _fb(_ref(f"records/{bot_id}/{chat_key}").delete)
                stats["removed" if outcome == "ok" else "gone"] += 1
            await progress.update(
                f"@{_html.escape(worker['username'])}: {index + 1}/{total}"
            )
            await asyncio.sleep(SEND_DELAY)
    except Exception as exc:
        logger.exception("Pin removal failed for worker %s", bot_id)
        stats["error"] = str(exc)[:120]
    finally:
        await _close_temp(temp_bot)
    return stats


def _report_lines(results, labels):
    lines = []
    totals = {}
    for worker, stats in results:
        parts = []
        for key, label in labels:
            value = stats.get(key, 0)
            totals[key] = totals.get(key, 0) + value
            if value:
                parts.append(f"{label} {value}")
        if stats.get("error"):
            parts.append(f"❌ {_html.escape(stats['error'])}")
        lines.append(f"• @{_html.escape(worker['username'])}: " + (" · ".join(parts) or "—"))
    if len(lines) > 25:
        lines = lines[:25] + [f"… +{len(lines) - 25} more bots"]
    total_line = " · ".join(f"{label} {totals.get(key, 0)}" for key, label in labels)
    return lines, total_line


async def _run_set_job(ctx_bot, chat_id, progress_message_id, active):
    title = "📌 <b>PIN IN PROGRESS</b>"
    progress = _Progress(ctx_bot, chat_id, progress_message_id, title)
    async with _job_lock:
        try:
            await _fb(_ref("active").set, active)
            _set_cache(active)
            workers = await _load_workers(only_enabled=True)
            results = []
            for worker in workers:
                results.append((worker, await _sync_worker(worker, active, progress)))
            lines, total_line = _report_lines(results, (
                ("pinned", "📌"), ("same", "✅ already"), ("replaced", "🔁 replaced"),
                ("blocked", "🚫 blocked"), ("failed", "⚠️ failed"), ("deferred", "⏳ later"),
            ))
            text = (
                "✅ <b>PIN FINISHED</b>\n\n" + "\n".join(lines)
                + f"\n\n<b>Total:</b> {total_line}\n"
                "⏳ \"later\" users get it on 🔁 Retry or when they press /start."
            )
        except Exception as exc:
            logger.exception("Pin job failed")
            text = f"❌ <b>PIN FAILED</b>\n<code>{_html.escape(str(exc)[:300])}</code>"
        try:
            await ctx_bot.edit_message_text(
                chat_id=chat_id, message_id=progress_message_id, text=text,
                parse_mode="HTML", reply_markup=_home_button(),
            )
        except Exception:
            pass


async def _run_remove_job(ctx_bot, chat_id, progress_message_id):
    title = "🗑 <b>REMOVING PIN</b>"
    progress = _Progress(ctx_bot, chat_id, progress_message_id, title)
    async with _job_lock:
        try:
            workers = await _load_workers(only_enabled=False)
            results = []
            for worker in workers:
                results.append((worker, await _clear_worker(worker, progress)))
            deferred = sum(stats.get("deferred", 0) for _, stats in results)
            if deferred == 0:
                await _fb(_ref("active").delete)
                _set_cache(None)
                tail = ""
            else:
                tail = (
                    "\n⏳ Some chats were rate-limited. The pin stays active; "
                    "press Remove again to finish them."
                )
            lines, total_line = _report_lines(results, (
                ("removed", "🗑 removed"), ("gone", "🚫 unreachable"), ("deferred", "⏳ later"),
            ))
            text = (
                "✅ <b>PIN REMOVED</b>\n\n" + "\n".join(lines)
                + f"\n\n<b>Total:</b> {total_line}{tail}"
            )
        except Exception as exc:
            logger.exception("Pin removal job failed")
            text = f"❌ <b>REMOVE FAILED</b>\n<code>{_html.escape(str(exc)[:300])}</code>"
        try:
            await ctx_bot.edit_message_text(
                chat_id=chat_id, message_id=progress_message_id, text=text,
                parse_mode="HTML", reply_markup=_home_button(),
            )
        except Exception:
            pass


def _spawn(coro):
    task = asyncio.create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return task


# ---------------------------------------------------------------------------
# Manager screens
# ---------------------------------------------------------------------------

def _home_button():
    return InlineKeyboardMarkup([[InlineKeyboardButton("📌 PIN MENU", callback_data="pm:home")]])


def _is_owner(update):
    user = update.effective_user
    return bool(user and _ctx and user.id == _ctx.owner_id)


def _pending(context):
    return context.application.bot_data.setdefault(_PENDING_KEY, {})


async def _show(update, text, markup):
    """Show a screen by editing the menu message (or sending a new one).

    Returns (chat_id, message_id) of the message that now holds the screen.
    """
    query = update.callback_query
    message = query.message if query else None
    chat = update.effective_chat
    try:
        if message is not None and hasattr(message, "edit_text"):
            result = await message.edit_text(text, parse_mode="HTML", reply_markup=markup)
            sent = result if hasattr(result, "message_id") else message
            return sent.chat.id, sent.message_id
    except BadRequest as exc:
        if "not modified" in str(exc).lower() and message is not None:
            return message.chat.id, message.message_id
    except Exception:
        pass
    if chat is None:
        return None, None
    sent = await update.get_bot().send_message(
        chat.id, text, parse_mode="HTML", reply_markup=markup
    )
    return sent.chat.id, sent.message_id


def _home_screen(active, busy):
    if active:
        created = active.get("created_at", "")
        preview = _html.escape(str(active.get("preview", ""))[:300])
        status = (
            "📌 <b>Active pin:</b>\n"
            f"<blockquote>{preview}</blockquote>\n"
            f"🕒 Set: <code>{_html.escape(str(created))}</code>"
        )
    else:
        status = "📭 <b>No pin is set.</b>"
    busy_line = "\n\n⏳ <i>A pin job is running right now.</i>" if busy else ""
    text = (
        "📌 <b>PIN MESSAGE</b>\n\n"
        "A message pinned at the top of each user's private chat with your "
        "Reaction Bots. New users get it automatically.\n\n"
        f"{status}{busy_line}"
    )
    rows = [[InlineKeyboardButton(
        "🔁 REPLACE PIN" if active else "📌 SET NEW PIN", callback_data="pm:new"
    )]]
    if active:
        rows.append([
            InlineKeyboardButton("🔁 RETRY MISSING", callback_data="pm:retry"),
            InlineKeyboardButton("🗑 REMOVE PIN", callback_data="pm:rm"),
        ])
    rows.append([InlineKeyboardButton("⬅️ BACK", callback_data="mgr:home")])
    return text, InlineKeyboardMarkup(rows)


async def pm_callback(update, context):
    query = update.callback_query
    if query is None:
        return
    if not _is_owner(update):
        await query.answer()
        return
    data = query.data or ""
    owner = _ctx.owner_id
    pending = _pending(context)

    if data == "pm:home":
        pending.pop(owner, None)
        await query.answer()
        try:
            active = await _get_active(force=True)
        except Exception:
            logger.exception("Pin Manager: could not read the active pin.")
            await query.answer("Could not read the pin right now.", show_alert=True)
            return
        text, markup = _home_screen(active, _job_lock.locked())
        await _show(update, text, markup)
        return

    if data == "pm:new":
        if _job_lock.locked():
            await query.answer("A pin job is running. Please wait.", show_alert=True)
            return
        await query.answer()
        pending[owner] = {"mode": "compose"}
        await _show(
            update,
            "✍️ <b>Send the pin message now.</b>\n\n"
            "Plain text with Telegram formatting (bold, italic, links) works.\n"
            f"Maximum {MAX_PIN_CHARS} characters.",
            InlineKeyboardMarkup([[InlineKeyboardButton("❌ CANCEL", callback_data="pm:home")]]),
        )
        return

    if data == "pm:ok":
        item = pending.get(owner)
        if not item or item.get("mode") != "confirm":
            await query.answer("Nothing to confirm. Start again.", show_alert=True)
            return
        if _job_lock.locked():
            await query.answer("A pin job is running. Please wait.", show_alert=True)
            return
        pending.pop(owner, None)
        await query.answer("Started")
        active = {
            "pin_id": uuid.uuid4().hex[:12],
            "html": item["html"],
            "preview": item["preview"],
            "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        }
        chat_id, message_id = await _show(
            update, "📌 <b>PIN IN PROGRESS</b>\n\nStarting…", None
        )
        if message_id is not None:
            _spawn(_run_set_job(update.get_bot(), chat_id, message_id, active))
        return

    if data == "pm:retry":
        if _job_lock.locked():
            await query.answer("A pin job is running. Please wait.", show_alert=True)
            return
        active = await _get_active(force=True)
        if not active:
            await query.answer("No pin is set.", show_alert=True)
            return
        await query.answer("Started")
        chat_id, message_id = await _show(
            update, "📌 <b>PIN IN PROGRESS</b>\n\nStarting…", None
        )
        if message_id is not None:
            _spawn(_run_set_job(update.get_bot(), chat_id, message_id, active))
        return

    if data == "pm:rm":
        active = await _get_active(force=True)
        if not active:
            await query.answer("No pin is set.", show_alert=True)
            return
        await query.answer()
        await _show(
            update,
            "🗑 <b>Remove the pin from everyone?</b>\n\n"
            "It is unpinned and deleted from every user's chat.",
            InlineKeyboardMarkup([[
                InlineKeyboardButton("✅ YES, REMOVE", callback_data="pm:rmok"),
                InlineKeyboardButton("❌ NO", callback_data="pm:home"),
            ]]),
        )
        return

    if data == "pm:rmok":
        if _job_lock.locked():
            await query.answer("A pin job is running. Please wait.", show_alert=True)
            return
        await query.answer("Started")
        chat_id, message_id = await _show(
            update, "🗑 <b>REMOVING PIN</b>\n\nStarting…", None
        )
        if message_id is not None:
            _spawn(_run_remove_job(update.get_bot(), chat_id, message_id))
        return

    await query.answer()


async def pm_text(update, context):
    """Catches the owner's typed pin message (only while composing)."""
    if _ctx is None or not _is_owner(update):
        return
    pending = _pending(context)
    item = pending.get(_ctx.owner_id)
    if not item or item.get("mode") != "compose":
        return
    message = update.effective_message
    plain = (message.text or "").strip()
    if not plain:
        raise ApplicationHandlerStop
    if len(plain) > MAX_PIN_CHARS:
        await message.reply_text(
            f"⚠️ Too long ({len(plain)} characters). Maximum is {MAX_PIN_CHARS}. Send a shorter one."
        )
        raise ApplicationHandlerStop
    html_text = message.text_html
    if len(html_text) > MAX_PIN_HTML_CHARS:
        await message.reply_text("⚠️ The formatting makes it too long. Send a shorter one.")
        raise ApplicationHandlerStop

    pending[_ctx.owner_id] = {
        "mode": "confirm",
        "html": html_text,
        "preview": plain[:300],
    }
    try:
        await context.bot.send_message(
            message.chat_id, html_text, parse_mode="HTML", disable_web_page_preview=True
        )
    except Exception as exc:
        pending.pop(_ctx.owner_id, None)
        await message.reply_text(
            f"⚠️ Telegram could not show this message: {_html.escape(str(exc)[:200])}",
            parse_mode="HTML",
        )
        raise ApplicationHandlerStop
    await context.bot.send_message(
        message.chat_id,
        "👆 <b>This is how the pin will look.</b>\n"
        "Pin it to all users of all enabled bots?",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ PIN NOW", callback_data="pm:ok"),
            InlineKeyboardButton("❌ CANCEL", callback_data="pm:home"),
        ]]),
    )
    raise ApplicationHandlerStop


async def pm_reset_on_other_action(update, context):
    """Drop a half-written pin when the owner does something else."""
    if _ctx is None or not _is_owner(update):
        return
    _pending(context).pop(_ctx.owner_id, None)


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

def register(
    app,
    *,
    owner_id,
    get_managed_bots,
    running_bots,
    decrypt_token,
    firebase_call,
    db,
    bot_class,
    is_worker_running=None,
):
    """Attach the Pin Manager to the Manager Bot application.

    Handlers are built first and added at the end, so a failure while
    preparing leaves the Manager untouched.
    """
    global _ctx
    ctx = SimpleNamespace(
        owner_id=int(owner_id),
        get_managed_bots=get_managed_bots,
        running_bots=running_bots,
        decrypt_token=decrypt_token,
        firebase_call=firebase_call,
        db=db,
        bot_class=bot_class,
        is_worker_running=is_worker_running,
    )
    handlers = [
        # Own handler groups, different from the Group Manager's (-2 / -1).
        (CallbackQueryHandler(
            pm_reset_on_other_action, pattern=r"^(?:mgr:|mgrbot:|jrbc:|gm:)"), -4),
        (MessageHandler(filters.COMMAND & filters.ChatType.PRIVATE, pm_reset_on_other_action), -4),
        (CallbackQueryHandler(pm_callback, pattern=r"^pm:"), -3),
        (MessageHandler(
            filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE, pm_text), -5),
    ]
    app.bot_data[_CTX_KEY] = ctx
    app.bot_data.setdefault(_PENDING_KEY, {})
    for handler, group in handlers:
        app.add_handler(handler, group=group)
    _ctx = ctx
    logger.info("Pin Manager registered on the Manager Bot.")
    return ctx
