"""Vercel entrypoint: FastAPI webhook for the /jewish Telegram bot.

Vercel's Python runtime loads the module-level ``app`` (FastAPI/ASGI).
Telegram posts updates to ``/api/telegram``; each update is fed to the same
python-telegram-bot Application used by the local polling mode in bot.py.
Drafts/flows live in the database (bot_drafts), so this is serverless-safe.

Env: BOT_TOKEN (or TELEGRAM_BOT_TOKEN), DATABASE_URL (Neon, pooled),
optional TELEGRAM_WEBHOOK_SECRET / WEBHOOK_SECRET, MAX_MEMBERS.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import os

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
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
        ptb_app = build_application(store)
        await ptb_app.initialize()
        try:
            await post_init(ptb_app)
        except Exception:
            log.exception("post_init (set_my_commands) failed; continuing")
        _ptb_app = ptb_app
        log.info("webhook application initialized (db=%s)",
                 "postgres" if os.environ.get("DATABASE_URL") else "sqlite")
        return _ptb_app


app = FastAPI()


@app.get("/")
async def health():
    return {"ok": True, "service": "jewish-bot"}


@app.post("/api/telegram")
@app.post("/webhook")
@app.post("/api/webhook")
async def telegram_webhook(request: Request):
    expected_secret = (
        os.environ.get("TELEGRAM_WEBHOOK_SECRET")
        or os.environ.get("WEBHOOK_SECRET")
        or ""
    )
    if expected_secret:
        provided = request.headers.get("x-telegram-bot-api-secret-token", "")
        if not hmac.compare_digest(provided, expected_secret):
            return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)

    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)

    try:
        ptb_app = await _ensure_initialized()
        update = Update.de_json(payload, ptb_app.bot)
        await ptb_app.process_update(update)
    except Exception:
        log.exception("failed to process telegram update")
        return JSONResponse({"ok": False, "error": "internal error"}, status_code=500)

    return {"ok": True}


# Alias some loaders look for.
application = app
