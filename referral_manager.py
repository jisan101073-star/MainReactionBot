"""Hidden referral links for MainReactionBot (owner only).

* ``/refer`` works only for the owner (OWNER_ID) and is NOT in the command
  menu. Anybody else gets no reply at all.
* In a Reaction Bot it shows that bot's own link and how many new users came
  through it. In the Manager Bot it shows every bot's link and count plus the
  total.
* Someone opening the link gets the normal /start welcome, no referral text.
* A user is counted only when he opens the referral link AND is new for that
  bot (never pressed /start there before). The owner himself and people who
  arrive without the link are never counted. Every user counts once.
* /stats is not touched: its "Total Users" already includes everybody.

Firebase layout (separate, under ``referral_system``):
    referral_system/codes/<bot_id>            random link code of that bot
    referral_system/joined/<bot_id>/<user_id> time the user was counted
    referral_system/counts/<bot_id>           number of counted users

If this file is missing or broken the bot runs normally without referrals.
"""

from __future__ import annotations

import html as _html
import logging
import secrets
import string
import time
from types import SimpleNamespace

try:
    from telegram.ext import ApplicationHandlerStop
except Exception:  # only when python-telegram-bot is not installed (tests)
    class ApplicationHandlerStop(Exception):
        pass

logger = logging.getLogger(__name__)

ROOT = "referral_system"
CODE_LENGTH = 8
_ALPHABET = string.ascii_lowercase + string.digits
MESSAGE_LIMIT = 3800

_ctx = None
_codes = {}


# ---------------------------------------------------------------------------
# Firebase helpers
# ---------------------------------------------------------------------------

def _ref(path):
    return _ctx.db.reference(f"{ROOT}/{path}")


async def _fb(func, *args, **kwargs):
    return await _ctx.firebase_call(func, *args, **kwargs)


def _new_code():
    return "".join(secrets.choice(_ALPHABET) for _ in range(CODE_LENGTH))


async def _get_code(bot_id, create):
    """Link code of a bot. ``create`` makes one if the bot has none yet."""
    bot_id = int(bot_id)
    code = _codes.get(bot_id)
    if code:
        return code
    stored = await _fb(_ref(f"codes/{bot_id}").get)
    if isinstance(stored, str) and stored:
        _codes[bot_id] = stored
        return stored
    if not create:
        return None
    code = _new_code()
    await _fb(_ref(f"codes/{bot_id}").set, code)
    _codes[bot_id] = code
    return code


async def _get_count(bot_id):
    value = await _fb(_ref(f"counts/{int(bot_id)}").get)
    return value if isinstance(value, int) and value > 0 else 0


async def _increment(bot_id):
    ref = _ref(f"counts/{int(bot_id)}")
    transaction = getattr(ref, "transaction", None)
    if transaction is not None:
        await _fb(transaction, lambda current: (current or 0) + 1)
    else:
        await _fb(ref.set, await _get_count(bot_id) + 1)


def _link(username, code):
    return f"https://t.me/{username}?start={code}"


# ---------------------------------------------------------------------------
# Counting (called from the worker's /start)
# ---------------------------------------------------------------------------

async def record_start(bot_id, user_id, payload, owner_id):
    """Count a new user who arrived through this bot's referral link.

    The caller must only pass ``payload`` for a user who is new to the bot.
    Never raises. Returns True when the user was counted.
    """
    if _ctx is None or bot_id is None or not payload:
        return False
    try:
        if int(user_id) == int(owner_id):
            return False
        code = await _get_code(bot_id, create=False)
        if not code or payload != code:
            return False
        joined = _ref(f"joined/{int(bot_id)}/{int(user_id)}")
        if await _fb(joined.get) is not None:
            return False
        await _fb(joined.set, int(time.time()))
        await _increment(bot_id)
        return True
    except Exception:
        logger.exception("Referral: could not record a start.")
        return False


# ---------------------------------------------------------------------------
# /refer in a Reaction Bot
# ---------------------------------------------------------------------------

def _is_owner(update):
    user = update.effective_user
    return bool(user and _ctx and user.id == _ctx.owner_id)


async def worker_refer(update, context):
    """Owner only. Everybody else: silence."""
    if _ctx is None or not _is_owner(update) or update.effective_message is None:
        return
    try:
        bot_id = context.application.bot_data.get("bot_id")
        username = context.bot.username
        if bot_id is None or not username:
            return
        code = await _get_code(bot_id, create=True)
        count = await _get_count(bot_id)
        await update.effective_message.reply_text(
            f"🔗 <code>{_html.escape(_link(username, code))}</code>\n\n"
            f"👥 Referral joins: <b>{count}</b>",
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
    except Exception:
        logger.exception("Referral: /refer failed in a Reaction Bot.")


# ---------------------------------------------------------------------------
# /refer in the Manager Bot
# ---------------------------------------------------------------------------

async def _manager_chunks():
    """Text of the Manager screen, split to fit Telegram's message limit."""
    registry = await _ctx.get_managed_bots()
    bots = []
    seen = set()
    for key, record in (registry or {}).items():
        if not isinstance(record, dict):
            continue
        try:
            bot_id = int(record.get("bot_id", key))
        except (TypeError, ValueError):
            continue
        username = record.get("bot_username")
        if bot_id in seen or not username:
            continue
        seen.add(bot_id)
        bots.append((str(username), bot_id))
    bots.sort(key=lambda item: item[0].lower())

    if not bots:
        return ["🔗 <b>REFERRAL LINKS</b>\n\nNo bots yet."]

    counts = await _fb(_ref("counts").get)
    counts = counts if isinstance(counts, dict) else {}

    blocks = []
    total = 0
    for index, (username, bot_id) in enumerate(bots, start=1):
        code = await _get_code(bot_id, create=True)
        raw = counts.get(str(bot_id), counts.get(bot_id, 0))
        count = raw if isinstance(raw, int) and raw > 0 else 0
        total += count
        blocks.append(
            f"{index}. @{_html.escape(username)}  —  <b>{count}</b>\n"
            f"<code>{_html.escape(_link(username, code))}</code>"
        )

    header = "🔗 <b>REFERRAL LINKS</b>\n\n"
    footer = f"\n\n👥 <b>Total referral joins: {total}</b>"
    chunks = []
    current = header
    for block in blocks:
        if len(current) + len(block) + 2 > MESSAGE_LIMIT:
            chunks.append(current.rstrip())
            current = ""
        current += block + "\n\n"
    chunks.append(current.rstrip() + footer)
    return chunks


async def manager_refer(update, context):
    """/refer in the Manager Bot. Owner only; everybody else: silence.

    For the owner the update is stopped here, so the Manager's general text
    handler never sees "/refer" (it could otherwise treat it as a broadcast
    text or a bot token while one of those is pending).
    """
    if _ctx is None or not _is_owner(update) or update.effective_message is None:
        return
    message = update.effective_message
    try:
        for chunk in await _manager_chunks():
            await message.reply_text(
                chunk, parse_mode="HTML", disable_web_page_preview=True
            )
    except Exception:
        logger.exception("Referral: /refer failed in the Manager Bot.")
    raise ApplicationHandlerStop


def _manager_keyboard():
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔄 REFRESH", callback_data="rf:home")],
        [InlineKeyboardButton("⬅️ BACK", callback_data="mgr:home")],
    ])


async def manager_refer_callback(update, context):
    """The 🔗 REFERRAL LINKS button of the Manager menu (owner only)."""
    query = update.callback_query
    if query is None:
        return
    if _ctx is None or not _is_owner(update):
        await query.answer()
        return
    try:
        chunks = await _manager_chunks()
        markup = _manager_keyboard()
        await query.answer()
        if len(chunks) == 1:
            try:
                await query.message.edit_text(
                    chunks[0], parse_mode="HTML", reply_markup=markup,
                    disable_web_page_preview=True,
                )
            except Exception as exc:
                if "not modified" not in str(exc).lower():
                    raise
            return
        await query.message.edit_text(
            chunks[0], parse_mode="HTML", disable_web_page_preview=True
        )
        chat_id = query.message.chat.id
        for index, chunk in enumerate(chunks[1:], start=1):
            last = index == len(chunks) - 1
            await context.bot.send_message(
                chat_id, chunk, parse_mode="HTML", disable_web_page_preview=True,
                reply_markup=markup if last else None,
            )
    except Exception:
        logger.exception("Referral: the Manager referral screen failed.")
        try:
            await query.answer("Could not load the referral links.", show_alert=True)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

def _configure(owner_id, firebase_call, db, get_managed_bots=None):
    global _ctx
    previous = _ctx
    _ctx = SimpleNamespace(
        owner_id=int(owner_id),
        firebase_call=firebase_call,
        db=db,
        get_managed_bots=get_managed_bots
        or (getattr(previous, "get_managed_bots", None)),
    )


def register_worker(app, *, owner_id, firebase_call, db):
    """Add the hidden /refer command to a Reaction Bot application."""
    from telegram.ext import CommandHandler, filters

    handler = CommandHandler("refer", worker_refer, filters=filters.ChatType.PRIVATE)
    _configure(owner_id, firebase_call, db)
    app.add_handler(handler)


def register_manager(app, *, owner_id, firebase_call, db, get_managed_bots):
    """Add the hidden /refer command to the Manager Bot application."""
    from telegram.ext import CallbackQueryHandler, CommandHandler, filters

    handler = CommandHandler("refer", manager_refer, filters=filters.ChatType.PRIVATE)
    button = CallbackQueryHandler(manager_refer_callback, pattern=r"^rf:home$")
    _configure(owner_id, firebase_call, db, get_managed_bots)
    # Own handler group so no other handler of the Manager can shadow them.
    app.add_handler(handler, group=-6)
    app.add_handler(button, group=-6)
