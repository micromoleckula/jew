"""Vercel entrypoint: ASGI webhook for the /jewish Telegram bot.

Vercel's Python runtime loads the module-level ``app`` callable. Telegram
posts updates to ``/api/telegram``; each update is fed to the same
python-telegram-bot Application used by the local polling mode in bot.py.
Drafts/flows live in the database (bot_drafts), so this is serverless-safe.

Env: BOT_TOKEN (or TELEGRAM_BOT_TOKEN), DATABASE_URL (Neon, pooled),
optional TELEGRAM_WEBHOOK_SECRET / WEBHOOK_SECRET, MAX_MEMBERS.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os

from telegram import Update

from bot import build_application, get_token, load_env, make_store, post_init

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO
)
log = logging.getLogger("jewish-webhook")

_ptb_app = None
_init_lock: asyncio.Lock | None = None


async def _ensure_initialized():
    global _ptb_app, _init_lock
    if _ptb_app is not None:
        return _ptb_app
    if _init_lock is None:
        _init_lock = asyncio.Lock()
    async with _init_lock:
        if _ptb_app is not None:
            return _ptb_app
        load_env(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
        if not get_token():
            raise RuntimeError("BOT_TOKEN/TELEGRAM_BOT_TOKEN is not set")
        store = make_store()
        app = build_application(store)
        await app.initialize()
        try:
            await post_init(app)
        except Exception:
            log.exception("post_init (set_my_commands) failed; continuing")
        _ptb_app = app
        log.info("webhook application initialized (db=%s)",
                 "postgres" if os.environ.get("DATABASE_URL") else "sqlite")
        return _ptb_app


async def _read_body(receive) -> bytes:
    body = b""
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            break
        chunk = message.get("body") or b""
        if chunk:
            body += chunk
        if not message.get("more_body"):
            break
    return body


async def _send_json(send, status: int, payload: dict):
    body = json.dumps(payload).encode("utf-8")
    await send({
        "type": "http.response.start",
        "status": status,
        "headers": [
            [b"content-type", b"application/json"],
            [b"content-length", str(len(body)).encode()],
        ],
    })
    await send({"type": "http.response.body", "body": body})


def _header(scope, name: bytes):
    for key, value in scope.get("headers") or []:
        if key.lower() == name:
            return value.decode("utf-8", "ignore")
    return ""


async def app(scope, receive, send):
    if scope.get("type") == "lifespan":
        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                try:
                    await _ensure_initialized()
                except Exception:
                    log.exception("webhook startup failed")
                    await send({"type": "lifespan.startup.failed"})
                    return
                await send({"type": "lifespan.startup.complete"})
            elif message["type"] == "lifespan.shutdown":
                await send({"type": "lifespan.shutdown.complete"})
                return
        return

    if scope.get("type") != "http":
        return

    method = scope.get("method", "GET")
    path = scope.get("path", "/")

    if method in ("GET", "HEAD") and path in ("/", "/health", "/api/health"):
        await _send_json(send, 200, {"ok": True, "service": "jewish-bot"})
        return

    if path not in ("/api/telegram", "/webhook", "/api/webhook"):
        await _send_json(send, 404, {"ok": False, "error": "not found"})
        return

    if method != "POST":
        await _send_json(send, 405, {"ok": False, "error": "method not allowed"})
        return

    expected_secret = (
        os.environ.get("TELEGRAM_WEBHOOK_SECRET")
        or os.environ.get("WEBHOOK_SECRET")
        or ""
    )
    if expected_secret:
        provided = _header(scope, b"x-telegram-bot-api-secret-token")
        if not hmac.compare_digest(provided, expected_secret):
            await _send_json(send, 403, {"ok": False, "error": "forbidden"})
            return

    raw = await _read_body(receive)
    try:
        payload = json.loads(raw.decode("utf-8") or "{}")
    except Exception:
        await _send_json(send, 400, {"ok": False, "error": "invalid json"})
        return

    try:
        ptb_app = await _ensure_initialized()
        update = Update.de_json(payload, ptb_app.bot)
        await ptb_app.process_update(update)
    except Exception:
        log.exception("failed to process telegram update")
        await _send_json(send, 500, {"ok": False, "error": "internal error"})
        return

    await _send_json(send, 200, {"ok": True})


# Alias some loaders look for.
application = app
