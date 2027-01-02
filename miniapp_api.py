"""JSON API for the Telegram Mini App (owner only)."""
import asyncio, hashlib, hmac, json, resource, time
from collections import deque
from urllib.parse import parse_qsl
from flask import jsonify, request

EVENTS = deque(maxlen=1500)
STARTED = time.time()


def record(bot_id, chat, message_id, ok):
    EVENTS.append((int(time.time()), chat.id, chat.title or str(chat.id), message_id, int(bot_id), ok))


def is_owner(init_data, token, owner_id):
    try:
        data = dict(parse_qsl(init_data, strict_parsing=True))
        got = data.pop("hash")
        check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
        secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
        want = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        return (hmac.compare_digest(got, want)
                and time.time() - int(data["auth_date"]) < 86400
                and int(json.loads(data["user"])["id"]) == int(owner_id))
    except (KeyError, ValueError, TypeError):
        return False


async def overview(core):
    registry = await core.get_managed_bots()
    bots = []
    for key, rec in registry.items():
        bot_id = int(rec.get("bot_id", key))
        app = core.RUNNING_BOTS.get(bot_id)
        running = core._worker_is_running(app)
        data = app.bot_data if app else {}
        metrics = (data.get("state") or {}).get("metrics", {})
        error = data.get("runtime_last_error") or ("" if running else rec.get("last_start_error", ""))
        status = ("problem" if error else "running") if running else ("down" if rec.get("enabled") else "stopped")
        bots.append({"id": str(bot_id), "name": rec.get("bot_username") or key, "status": status,
                     "sent": metrics.get("reactions_sent", 0), "failed": metrics.get("reaction_failures", 0),
                     "error": str(error)[:200]})
    posts = {}
    for at, chat_id, title, msg, bot_id, ok in list(EVENTS):
        post = posts.setdefault((chat_id, msg), {"at": at, "chat": title, "msg": msg, "ok": [], "no": []})
        post["ok" if ok else "no"].append(str(bot_id))
    return {"uptime": int(time.time() - STARTED),
            "ram": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024,
            "bots": sorted(bots, key=lambda b: b["name"].lower()),
            "posts": sorted(posts.values(), key=lambda p: -p["at"])[:30]}


async def control(core, bot_id, action):
    async with core.get_bot_lifecycle_lock(bot_id):
        registry = await core.get_managed_bots(force=True, require_fresh=True)
        rec = registry.get(str(bot_id))
        if not rec or action not in ("start", "stop", "restart"):
            raise ValueError("Unknown bot or action")
        if action == "start" and core._worker_is_running(core.RUNNING_BOTS.get(bot_id)):
            return
        if action == "stop":
            core.MANUALLY_STOPPED.add(bot_id)
        else:
            core.MANUALLY_STOPPED.discard(bot_id)
        if not await core.stop_managed_bot(bot_id):
            raise RuntimeError("Bot did not stop cleanly")
        rec["enabled"] = action != "stop"
        rec.pop("last_start_error", None)
        await core.save_managed_bot(bot_id, rec)
        if action != "stop":
            await core.start_managed_bot_from_record(rec)


def register(flask_app, core, loop):
    def run(coro):
        return asyncio.run_coroutine_threadsafe(coro, loop).result(timeout=90)

    def allowed():
        return is_owner(request.headers.get("X-Init-Data", ""), core.MANAGER_BOT_TOKEN, core.OWNER_ID)

    @flask_app.after_request
    def cors(response):
        response.headers["Access-Control-Allow-Origin"] = "*"
        response.headers["Access-Control-Allow-Headers"] = "X-Init-Data, Content-Type"
        return response

    @flask_app.get("/api/overview")
    def api_overview():
        if not allowed():
            return jsonify(error="Owner only"), 403
        try:
            return jsonify(run(overview(core)))
        except Exception as exc:
            return jsonify(error=str(exc)[:200]), 500

    @flask_app.post("/api/bot/<int:bot_id>/<action>")
    def api_control(bot_id, action):
        if not allowed():
            return jsonify(error="Owner only"), 403
        try:
            run(control(core, bot_id, action))
            return jsonify(ok=True)
        except Exception as exc:
            return jsonify(error=str(exc)[:200]), 500
