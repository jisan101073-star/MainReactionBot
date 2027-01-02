"""Owner-only API for the JR Telegram Mini App.

Register this on the existing Flask app. The Mini App and API are served
from the same origin; Telegram initData is verified on every API request.
"""
import asyncio
import hashlib
import hmac
import json
import logging
import os
import sys
import time
from collections import deque
from pathlib import Path
from urllib.parse import parse_qsl

import zin
from flask import jsonify, request, send_from_directory

log = logging.getLogger("jr.miniapp")
EVENTS = deque(maxlen=1500)
STARTED = time.time()
MAX_AUTH_AGE = max(60, int(os.getenv("MINIAPP_AUTH_MAX_AGE", "3600")))


def record(bot_id, chat, message_id, ok):
    """Call once for each worker reaction result."""
    try:
        chat_id = int(chat.id)
        title = getattr(chat, "title", None) or str(chat_id)
        EVENTS.append((
            int(time.time()), chat_id, str(title)[:180],
            int(message_id), int(bot_id), bool(ok)
        ))
    except (AttributeError, TypeError, ValueError):
        log.exception("Could not record Mini App reaction event")


def is_owner(init_data, token, owner_id):
    """Validate Telegram WebApp initData and the authenticated owner ID."""
    try:
        if not init_data or not token or not owner_id:
            return False
        pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True)
        values = {}
        for key, value in pairs:
            if key in values:
                return False
            values[key] = value

        received_hash = values.pop("hash", "")
        if len(received_hash) != 64:
            return False

        auth_date = int(values["auth_date"])
        age = time.time() - auth_date
        if age < -60 or age > MAX_AUTH_AGE:
            return False

        check_string = "\n".join(
            f"{key}={value}" for key, value in sorted(values.items())
        )
        secret = hmac.new(
            b"WebAppData", str(token).encode("utf-8"), hashlib.sha256
        ).digest()
        expected_hash = hmac.new(
            secret, check_string.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(received_hash, expected_hash):
            return False

        user = json.loads(values["user"])
        return int(user["id"]) == int(owner_id)
    except (KeyError, ValueError, TypeError, json.JSONDecodeError):
        return False


async def overview(core):
    registry = await core.get_managed_bots()
    bots = []
    events = list(EVENTS)
    now = time.time()

    for key, rec in registry.items():
        bot_id = int(rec.get("bot_id", key))
        app = core.RUNNING_BOTS.get(bot_id)
        running = bool(app is not None and core._worker_is_running(app))
        runtime = getattr(app, "bot_data", {}) if app is not None else {}
        state = runtime.get("state") or {}
        metrics = state.get("metrics") or {}
        error = runtime.get("runtime_last_error") or (
            "" if running else rec.get("last_start_error", "")
        )
        status = ("problem" if error else "running") if running else (
            "down" if rec.get("enabled") else "stopped"
        )

        bots.append({
            "id": str(bot_id),
            "name": str(rec.get("bot_username") or key).lstrip("@"),
            "status": status,
            "sent": int(metrics.get("reactions_sent", 0) or 0),
            "failed": int(metrics.get("reaction_failures", 0) or 0),
            "error": str(error)[:200],
            "seen": int(metrics.get("messages_seen", 0) or 0),
            "up": max(0, int(now - runtime.get("start_time", now))) if running else 0,
            "last": max((e[0] for e in events if e[4] == bot_id and e[5]), default=0),
            "pauses": len(state.get("reaction_chat_pauses") or {}),
            "chats": [
                str(c.get("title") or chat_id)
                for kind in ("channels", "groups")
                for chat_id, c in (state.get(kind) or {}).items()
            ][:30],
        })

    posts = {}
    for at, chat_id, title, msg, bot_id, ok in events:
        post = posts.setdefault((chat_id, msg), {
            "at": at, "chat": title, "msg": msg, "ok": [], "no": []
        })
        post["ok" if ok else "no"].append(str(bot_id))

    hours = [0] * 12
    for event in events:
        age = int((now - event[0]) // 3600)
        if event[5] and 0 <= age < 12:
            hours[11 - age] += 1

    return {
        "hours": hours,
        "uptime": int(now - STARTED),
        "ram": _ram_mb(),
        "bots": sorted(bots, key=lambda item: item["name"].lower()),
        "posts": sorted(posts.values(), key=lambda item: -item["at"])[:30],
    }


def _ram_mb():
    try:
        import resource
        value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        # Linux: KiB. macOS: bytes.
        return int(value / 1024 if sys.platform.startswith("linux") else value / (1024 * 1024))
    except (ImportError, OSError, ValueError):
        return 0


async def control(core, bot_id, action):
    if action not in ("start", "stop", "restart"):
        raise ValueError("Unknown action")

    async with core.get_bot_lifecycle_lock(bot_id):
        registry = await core.get_managed_bots(force=True, require_fresh=True)
        rec = registry.get(str(bot_id))
        if not rec:
            raise ValueError("Worker not found")

        app = core.RUNNING_BOTS.get(bot_id)
        was_running = bool(app is not None and core._worker_is_running(app))

        if action == "start" and was_running:
            return

        if action == "stop":
            core.MANUALLY_STOPPED.add(bot_id)
            rec["enabled"] = False
            if was_running:
                stopped = await core.stop_managed_bot(bot_id)
                if not stopped:
                    raise RuntimeError("Worker did not stop cleanly")
        else:
            core.MANUALLY_STOPPED.discard(bot_id)
            rec["enabled"] = True
            if was_running:
                stopped = await core.stop_managed_bot(bot_id)
                if not stopped:
                    raise RuntimeError("Worker did not stop cleanly")

        rec.pop("last_start_error", None)
        await core.save_managed_bot(bot_id, rec)

        if action in ("start", "restart"):
            await core.start_managed_bot_from_record(rec)


def register_miniapp(
    flask_app, core, loop, static_folder="miniapp", route_prefix="/miniapp"
):
    """Register routes once on the existing Flask app."""
    prefix = "/" + route_prefix.strip("/")
    api_prefix = prefix + "/api"
    folder = Path(static_folder)
    if not folder.is_absolute():
        folder = Path(__file__).resolve().parent / folder

    def run(coro):
        if loop is None or not loop.is_running():
            coro.close()
            raise RuntimeError("Main bot asyncio loop is not running")
        future = asyncio.run_coroutine_threadsafe(coro, loop)
        return future.result(timeout=90)

    def allowed():
        return is_owner(
            request.headers.get("X-Init-Data", ""),
            getattr(core, "MANAGER_BOT_TOKEN", None),
            getattr(core, "OWNER_ID", None),
        )

    @flask_app.after_request
    def miniapp_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("Cache-Control", "no-store")
        if request.path.startswith(api_prefix):  # the page may live on GitHub Pages
            response.headers["Access-Control-Allow-Origin"] = "*"
            response.headers["Access-Control-Allow-Headers"] = "X-Init-Data, Content-Type"
        return response

    zin.register(flask_app, core, loop, overview, allowed)

    @flask_app.get(prefix)
    @flask_app.get(prefix + "/")
    def miniapp_index():
        return send_from_directory(str(folder), "index.html")

    @flask_app.get(api_prefix + "/overview")
    def api_overview():
        if not allowed():
            return jsonify(error="Owner only"), 403
        try:
            return jsonify(run(overview(core)))
        except Exception:
            log.exception("Mini App overview failed")
            return jsonify(error="Could not load dashboard data"), 500

    @flask_app.post(api_prefix + "/bot/<int:bot_id>/<action>")
    def api_control(bot_id, action):
        if not allowed():
            return jsonify(error="Owner only"), 403
        try:
            run(control(core, bot_id, action))
            return jsonify(ok=True)
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        except Exception:
            log.exception("Mini App control failed for worker %s", bot_id)
            return jsonify(error="Worker command failed; check server logs"), 500


register = register_miniapp
