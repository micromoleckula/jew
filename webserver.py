"""HTTP server for the /jewish Telegram Web App (Mini App).

This is the optional local/stdlib server kept for development and ngrok
tunnels; production on Vercel uses ``app.py``. Both share Telegram auth
(``web_auth``), rates (``rates``), validation (``validation``), action logic
(``api_actions``) and response builders (``api_views``). Serve it behind HTTPS:
Telegram requires Web Apps over HTTPS.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import traceback
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import config
import extras
import statement as statement_mod
from api_actions import do_action
from api_views import entry_dict, state_payload
from constants import (
    ACTION_ROUTES,
    API_RATES_UNAVAILABLE,
    APP_NAME,
    CONTENT_TYPE_CSV,
    CONTENT_TYPE_HTML,
    CONTENT_TYPE_JSON,
    CONTENT_TYPE_TEXT,
    DEFAULT_HISTORY_LIMIT,
    HISTORY_CSV_FILENAME,
    KINDS,
    MAX_HISTORY_PAGE_LIMIT,
    MAX_REQUEST_BODY_BYTES,
    MAX_SEARCH_LENGTH,
    STATEMENT_ALL_SLUG,
    STATEMENT_CSV_FILENAME,
    STATEMENT_FILENAME_PREFIX,
    STATEMENT_TXT_FILENAME,
)
from errors import ApiError
from money import CURRENCIES, RatesUnavailable
from rates import get_rates_sync
from services import member_name_map
from store import Store
from validation import parse_int
from web_auth import decode_start_param, validate_init_data

INDEX_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web", "index.html")

_index_cache = {"mtime": 0, "body": b""}


async def _noop_notify(chat_id: int, text: str):
    """The legacy stdlib server does not post group notifications."""
    return None


async def _noop_send_statement(chat_id: int, text: str, bank_title: str,
                               period_label: str, slug: str):
    raise ApiError(501, "Отправка выписки доступна только в основном сервере")


def _load_index() -> bytes:
    try:
        mtime = os.path.getmtime(INDEX_PATH)
    except OSError:
        return b"<html><body>web/index.html not found</body></html>"
    if _index_cache["mtime"] != mtime:
        with open(INDEX_PATH, "rb") as fh:
            _index_cache["body"] = fh.read()
        _index_cache["mtime"] = mtime
    return _index_cache["body"]


def make_handler(st: Store, token: str, dev_user_id: str = ""):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # keep logs quiet
            pass

        # ---- plumbing --------------------------------------------------
        def _send(self, status, body: bytes, content_type=CONTENT_TYPE_JSON,
                  headers=None):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("ngrok-skip-browser-warning", "true")
            if headers:
                for key, value in headers.items():
                    self.send_header(key, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, status, obj):
            self._send(status, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

        def _read_json(self):
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except (TypeError, ValueError):
                raise ApiError(400, "Некорректный JSON")
            if length > MAX_REQUEST_BODY_BYTES:
                raise ApiError(413, "Слишком большой запрос")
            if length <= 0:
                raise ApiError(400, "Пустой или слишком большой запрос")
            raw = self.rfile.read(length)
            try:
                payload = json.loads(raw.decode("utf-8"))
            except Exception:
                raise ApiError(400, "Некорректный JSON")
            if not isinstance(payload, dict):
                raise ApiError(400, "Некорректный JSON")
            return payload

        def _auth_user(self):
            """Telegram user + chat + start_param from initData (or dev override)."""
            init_data = self.headers.get("X-Telegram-Init-Data", "") or ""
            authorization = self.headers.get("Authorization", "") or ""
            if authorization.lower().startswith("bearer "):
                init_data = authorization[7:].strip() or init_data
            if init_data and token:
                parsed = validate_init_data(init_data, token)
                if not parsed:
                    raise ApiError(401, "Неподписанный запрос Telegram")
                return (parsed["user"], parsed.get("chat"),
                        parsed.get("start_param") or "")
            if config.dev_auth_allowed():
                effective_dev = str(
                    dev_user_id or os.environ.get("WEBAPP_DEV_USER_ID", "")
                    or "").strip()
                dev_id = (self.headers.get("X-Dev-User-Id", "") or "").strip()
                if (effective_dev and dev_id and dev_id.isdigit()
                        and dev_id == effective_dev):
                    return {"id": int(dev_id), "first_name": "Dev"}, None, ""
            raise ApiError(401, "Открой это в Telegram (Web App)")

        @staticmethod
        def _uid(user) -> int:
            return int(user["id"])

        @staticmethod
        def _q(query, name, default=""):
            values = query.get(name)
            if not values:
                return default
            return values[0]

        @staticmethod
        def _chat_id(body=None, query=None):
            raw = None
            if body is not None:
                raw = body.get("chat_id")
            if raw is None and query is not None:
                raw = (query.get("chat_id") or [None])[0]
            try:
                return int(raw)
            except Exception:
                raise ApiError(400, "Не указан chat_id")

        @staticmethod
        def _check_chat(init_chat, start_param, chat_id):
            if (init_chat and init_chat.get("id")
                    and init_chat.get("type") in (
                        "group", "supergroup", "channel")):
                if int(init_chat["id"]) != chat_id:
                    raise ApiError(403, "Чат не совпадает с запуском Web App")
                return
            pinned = decode_start_param(start_param)
            if pinned is not None and pinned != chat_id:
                raise ApiError(403, "Чат не совпадает с запуском Web App")

        def _member_or_403(self, chat_id, user_id):
            member = st.get_member(chat_id, user_id)
            if not member:
                raise ApiError(403, "Сначала вступи в банк")
            return member

        # ---- GET -------------------------------------------------------
        def do_GET(self):
            try:
                parsed = urllib.parse.urlparse(self.path)
                query = urllib.parse.parse_qs(parsed.query)
                if parsed.path == "/api/health":
                    self._json(200, {"ok": True, "service": APP_NAME})
                elif parsed.path == "/api/state":
                    self._state(query)
                elif parsed.path == "/api/history":
                    self._history(query)
                elif parsed.path == "/api/receipt":
                    self._receipt(query)
                elif parsed.path == "/api/export":
                    self._export(query)
                elif parsed.path == "/api/statement":
                    self._statement(query)
                elif parsed.path in ("/", "/index.html"):
                    self._send(200, _load_index(), CONTENT_TYPE_HTML)
                elif parsed.path == "/favicon.ico":
                    self._send(204, b"")
                else:
                    self._json(404, {"error": "not found"})
            except ApiError as exc:
                self._json(exc.status, {"error": exc.message})
            except RatesUnavailable:
                self._json(503, {"error": API_RATES_UNAVAILABLE})
            except BrokenPipeError:
                pass
            except Exception:  # pragma: no cover
                traceback.print_exc()
                try:
                    self._json(500, {"error": "internal error"})
                except Exception:
                    pass

        def _state(self, query):
            user, init_chat, start_param = self._auth_user()
            if not query.get("chat_id"):
                # Launched without a chat context (e.g. Menu Button): let the
                # client pick one of the banks this user belongs to.
                self._json(200, {
                    "needs_bank": True,
                    "banks": st.list_user_banks(self._uid(user)),
                })
                return
            chat_id = self._chat_id(query=query)
            # If Telegram itself told us which chat, never serve another one.
            self._check_chat(init_chat, start_param, chat_id)
            st.ensure_bank(chat_id, (init_chat or {}).get("title"))
            self._json(200, state_payload(
                st, chat_id, user, get_rates_sync(st)))

        def _history(self, query):
            user, init_chat, start_param = self._auth_user()
            chat_id = self._chat_id(query=query)
            self._check_chat(init_chat, start_param, chat_id)
            user_id = self._uid(user)
            self._member_or_403(chat_id, user_id)
            kind = (self._q(query, "kind") or "").strip() or None
            if kind and kind not in KINDS:
                raise ApiError(400, "Неизвестный фильтр")
            member_raw = (self._q(query, "member_id") or "").strip()
            member_id = None
            if member_raw:
                try:
                    member_id = parse_int(member_raw, "Некорректный участник")
                except ApiError:
                    raise ApiError(400, "Некорректный участник")
                if not st.get_member(chat_id, member_id):
                    raise ApiError(400, "Участник не найден в банке")
            ym = statement_mod.normalize_ym(self._q(query, "ym"))
            if ym == "":
                raise ApiError(400, "Некорректный месяц")
            search = ((self._q(query, "q") or "").strip()
                      [:MAX_SEARCH_LENGTH] or None)
            try:
                limit = max(1, min(
                    MAX_HISTORY_PAGE_LIMIT,
                    int(self._q(query, "limit") or DEFAULT_HISTORY_LIMIT)))
                offset = max(0, int(self._q(query, "offset") or 0))
            except Exception:
                limit, offset = DEFAULT_HISTORY_LIMIT, 0
            rows = st.history_filtered(
                chat_id, kind, member_id, ym, search, limit, offset)
            names = member_name_map(st, chat_id)
            receipts = st.receipt_ids(chat_id)
            allocs = st.settlement_allocations_map(
                chat_id, [r["id"] for r in rows])
            total = st.history_filtered_count(
                chat_id, kind, member_id, ym, search)
            self._json(200, {
                "ok": True,
                "items": [entry_dict(r, names, user_id, receipts, allocs)
                          for r in rows],
                "total": total, "limit": limit, "offset": offset,
            })

        def _receipt(self, query):
            user, init_chat, start_param = self._auth_user()
            chat_id = self._chat_id(query=query)
            self._check_chat(init_chat, start_param, chat_id)
            user_id = self._uid(user)
            self._member_or_403(chat_id, user_id)
            entry_id = parse_int(self._q(query, "entry_id"), "Не указана запись")
            self._json(200, {"ok": True, "data": st.get_receipt(chat_id, entry_id)})

        def _export(self, query):
            user, init_chat, start_param = self._auth_user()
            chat_id = self._chat_id(query=query)
            self._check_chat(init_chat, start_param, chat_id)
            user_id = self._uid(user)
            self._member_or_403(chat_id, user_id)
            names = member_name_map(st, chat_id)
            csv_bytes = extras.history_to_csv(
                st.all_entries(chat_id), names)
            self._send(
                200, csv_bytes, CONTENT_TYPE_CSV,
                {"Content-Disposition":
                    f'attachment; filename="{HISTORY_CSV_FILENAME}"'})

        def _statement(self, query):
            user, init_chat, start_param = self._auth_user()
            chat_id = self._chat_id(query=query)
            self._check_chat(init_chat, start_param, chat_id)
            user_id = self._uid(user)
            self._member_or_403(chat_id, user_id)
            ym = statement_mod.normalize_ym(self._q(query, "ym"))
            if ym == "":
                raise ApiError(400, "Некорректный месяц")
            fmt = str(self._q(query, "format") or "json").strip().lower()
            if fmt not in ("json", "text", "txt", "csv"):
                raise ApiError(400, "Формат выписки: json, text или csv")
            cur = self._q(query, "currency") or None
            if cur:
                cur = cur.strip().upper()
                if cur not in CURRENCIES:
                    raise ApiError(400, "Неподдерживаемая валюта")
            rates = get_rates_sync(st)
            data = statement_mod.build_statement(
                st, chat_id, user_id, rates, ym=ym, currency=cur)
            if fmt == "json":
                data["text"] = statement_mod.render_statement(
                    data, html_mode=False)
                data["html"] = statement_mod.render_statement(
                    data, html_mode=True)
                self._json(200, data)
                return
            slug = STATEMENT_ALL_SLUG if ym is None else ym
            if fmt in ("text", "txt"):
                text = statement_mod.render_statement(data, html_mode=False)
                filename = STATEMENT_TXT_FILENAME.format(
                    prefix=STATEMENT_FILENAME_PREFIX, slug=slug)
                self._send(
                    200, text.encode("utf-8"), CONTENT_TYPE_TEXT,
                    {"Content-Disposition":
                        f'attachment; filename="{filename}"'})
                return
            csv_bytes = statement_mod.statement_to_csv(data)
            filename = STATEMENT_CSV_FILENAME.format(
                prefix=STATEMENT_FILENAME_PREFIX, slug=slug)
            self._send(
                200, csv_bytes, CONTENT_TYPE_CSV,
                {"Content-Disposition":
                    f'attachment; filename="{filename}"'})

        # ---- POST ------------------------------------------------------
        def do_POST(self):
            action = None
            try:
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path
                mapped = ACTION_ROUTES.get(path)
                if path != "/api/action" and not mapped:
                    raise ApiError(404, "not found")
                body = self._read_json()
                if path == "/api/action":
                    action = str(body.get("action") or "")
                else:
                    action = mapped
                user, init_chat, start_param = self._auth_user()
                chat_id = self._chat_id(body=body)
                self._check_chat(init_chat, start_param, chat_id)
                result = asyncio.run(do_action(
                    st, action, chat_id, user, body,
                    notify=_noop_notify,
                    send_statement=_noop_send_statement))
                self._json(200, result)
            except ApiError as exc:
                if (action == "statement_send" and exc.status == 400
                        and exc.message == "Не получилось отправить выписку в чат"):
                    self._json(501, {
                        "error": "Отправка выписки доступна только в основном сервере"})
                else:
                    self._json(exc.status, {"error": exc.message})
            except RatesUnavailable:
                self._json(503, {"error": API_RATES_UNAVAILABLE})
            except BrokenPipeError:
                pass
            except Exception:  # pragma: no cover
                traceback.print_exc()
                try:
                    self._json(500, {"error": "internal error"})
                except Exception:
                    pass

    return Handler


def start_webserver(st: Store, token: str, port: int = 8080, host: str = "0.0.0.0"):
    dev_user_id = os.environ.get("WEBAPP_DEV_USER_ID", "")
    server = ThreadingHTTPServer((host, int(port)), make_handler(st, token, dev_user_id))
    thread = threading.Thread(target=server.serve_forever, daemon=True,
                              name="jewish-webapp")
    thread.start()
    return server
