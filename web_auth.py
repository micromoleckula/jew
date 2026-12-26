"""Telegram Mini App auth helpers and startapp deeplink encoding."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import urllib.parse

from constants import MAX_INIT_DATA_AGE_SECONDS


def validate_init_data(init_data: str, token: str):
    """Returns the Telegram user dict from signed initData, or None."""
    if not init_data or not token:
        return None
    try:
        pairs = urllib.parse.parse_qsl(init_data, keep_blank_values=True)
    except Exception:
        return None
    data = dict(pairs)
    received_hash = data.pop("hash", None)
    if not received_hash:
        return None
    data_check = "\n".join(f"{k}={data[k]}" for k in sorted(data))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    calculated = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calculated, received_hash):
        return None
    try:
        if abs(int(time.time()) - int(data.get("auth_date", "0"))) > MAX_INIT_DATA_AGE_SECONDS:
            return None
        user = json.loads(data.get("user") or "{}")
    except Exception:
        return None
    if not isinstance(user, dict):
        return None
    try:
        user_id = int(user.get("id"))
    except (TypeError, ValueError):
        return None
    if user_id <= 0:
        return None
    user["id"] = user_id
    # Chat info is present when launched from a group chat via inline button.
    chat = None
    try:
        chat = json.loads(data["chat"]) if data.get("chat") else None
    except Exception:
        chat = None
    if isinstance(chat, dict):
        try:
            chat_id = int(chat.get("id"))
        except (TypeError, ValueError):
            chat = None
        else:
            if chat_id:
                chat["id"] = chat_id
            else:
                chat = None
    else:
        chat = None
    # start_param is part of the signed payload (t.me ?startapp= launch);
    # callers may pin the target bank to it.
    return {"user": user, "chat": chat, "start_param": data.get("start_param") or ""}


def encode_start_param(chat_id: int) -> str:
    """Encode chat_id for t.me ?startapp= (allowed: A-Za-z0-9_-).

    Group ids are negative (-100...); a leading '-' is fragile in links,
    so encode as g<abs> for groups and p<id> otherwise. The Mini App
    decodes both this form and a raw signed integer.
    """
    return f"g{abs(int(chat_id))}" if int(chat_id) < 0 else f"p{int(chat_id)}"


def decode_start_param(value):
    """t.me startapp value -> chat_id (mirrors encode_start_param)."""
    if not value:
        return None
    value = str(value).strip()
    try:
        if value.startswith("g") and value[1:].isdigit():
            return -int(value[1:])
        if value.startswith("p") and value[1:].isdigit():
            return int(value[1:])
        return int(value)
    except (TypeError, ValueError):
        return None
