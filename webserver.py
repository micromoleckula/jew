"""HTTP server for the /jewish Telegram Web App (Mini App).

Endpoints are authenticated with Telegram initData (HMAC-SHA256 signature
against the bot token). The same Store instance as the bot is used, so the
WebView and the chat panel always share one synchronized state. Only stdlib
is used; serve it behind HTTPS (e.g. an ngrok tunnel) because Telegram
requires Web Apps over HTTPS.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from money import CURRENCIES, RatesUnavailable, fetch_rates, parse_to_minor, to_base_cents
from store import BankFullError, Store

INDEX_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web", "index.html")
MAX_BODY = 64 * 1024
MAX_INIT_DATA_AGE = 24 * 3600

_index_cache = {"mtime": 0, "body": b""}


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
        if abs(int(time.time()) - int(data.get("auth_date", "0"))) > MAX_INIT_DATA_AGE:
            return None
        user = json.loads(data.get("user") or "{}")
    except Exception:
        return None
    if not user.get("id"):
        return None
    # Chat info is present when launched from a group chat via inline button.
    chat = None
    try:
        chat = json.loads(data["chat"]) if data.get("chat") else None
    except Exception:
        chat = None
    # start_param is part of the signed payload (t.me ?startapp= launch);
    # callers may pin the target bank to it.
    return {"user": user, "chat": chat, "start_param": data.get("start_param") or ""}


def get_rates_sync(st: Store, required: bool = False):
    rates = st.get_rates()
    if rates:
        return rates
    try:
        rates = fetch_rates()
        st.set_rates(rates)
        return rates
    except Exception:
        rates = st.get_rates_any()
        if rates:
            return rates
        if required:
            raise RatesUnavailable("rates unavailable")
        return {"USD": 1.0}


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def _valid_amount_minor(amount_str):
    if amount_str is None:
        raise ApiError(400, "Не указана сумма")
    text = str(amount_str).strip().replace(" ", "")
    minor = parse_to_minor(text)
    if minor <= 0:
        raise ApiError(400, "Сумма должна быть больше нуля")
    return minor


def make_handler(st: Store, token: str, dev_user_id: str = ""):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # keep logs quiet
            pass

        # ---- plumbing --------------------------------------------------
        def _send(self, status, body: bytes, content_type="application/json"):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("ngrok-skip-browser-warning", "true")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, status, obj):
            self._send(status, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

        def _read_json(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > MAX_BODY:
                raise ApiError(400, "Пустой или слишком большой запрос")
            raw = self.rfile.read(length)
            try:
                return json.loads(raw.decode("utf-8"))
            except Exception:
                raise ApiError(400, "Некорректный JSON")

        def _auth_user(self):
            """Telegram user id + profile from initData (or dev override)."""
            init_data = self.headers.get("X-Telegram-Init-Data", "")
            if init_data:
                parsed = validate_init_data(init_data, token)
                if not parsed:
                    raise ApiError(401, "Неподписанный запрос Telegram")
                return parsed["user"], parsed.get("chat")
            dev_id = self.headers.get("X-Dev-User-Id", "")
            if dev_user_id and dev_id and dev_id == str(dev_user_id):
                return {"id": int(dev_id), "first_name": "Dev"}, None
            raise ApiError(401, "Открой это в Telegram (Web App)")

        @staticmethod
        def _uid(user) -> int:
            return int(user["id"])

        def _member_or_403(self, chat_id, user_id):
            member = st.get_member(chat_id, user_id)
            if not member:
                raise ApiError(403, "Сначала вступи в банк")
            return member

        @staticmethod
        def _chat_id(body=None, query=None):
            raw = None
            if body is not None:
                raw = body.get("chat_id")
            if raw is None and query is not None:
                raw = (query.get("chat_id") or [None])[0]
            try:
                chat_id = int(raw)
            except Exception:
                raise ApiError(400, "Не указан chat_id")
            return chat_id

        # ---- GET -------------------------------------------------------
        def do_GET(self):
            try:
                parsed = urllib.parse.urlparse(self.path)
                query = urllib.parse.parse_qs(parsed.query)
                if parsed.path == "/api/health":
                    self._json(200, {"ok": True})
                elif parsed.path == "/api/state":
                    self._state(query)
                elif parsed.path in ("/", "/index.html"):
                    self._send(200, _load_index(), "text/html; charset=utf-8")
                elif parsed.path == "/favicon.ico":
                    self._send(204, b"")
                else:
                    self._json(404, {"error": "not found"})
            except ApiError as exc:
                self._json(exc.status, {"error": exc.message})
            except BrokenPipeError:
                pass
            except Exception as exc:  # pragma: no cover
                try:
                    self._json(500, {"error": str(exc)})
                except Exception:
                    pass

        def _state(self, query):
            user, init_chat = self._auth_user()
            chat_id = self._chat_id(query=query)
            # If Telegram itself told us which chat, never serve another one.
            if init_chat and init_chat.get("id") and int(init_chat["id"]) != chat_id:
                raise ApiError(403, "Чат не совпадает с запуском Web App")
            user_id = self._uid(user)
            st.ensure_bank(chat_id, (init_chat or {}).get("title"))
            bank = st.get_bank(chat_id) or {}
            members = st.list_members(chat_id)
            member = st.get_member(chat_id, user_id)
            rates = get_rates_sync(st)
            base = {
                "chat_id": chat_id,
                "bank_title": bank.get("title") or "Общий банк",
                "member_count": len(members),
                "max_members": st.max_members,
                "rates": rates,
                "is_member": member is not None,
            }
            if not member:
                base["viewer"] = {"id": user_id}
                self._json(200, base)
                return
            balances = st.balances(chat_id)

            def label(m):
                return m.get("username") and "@" + m["username"] or m.get("display_name") or str(m["user_id"])

            names = {m["user_id"]: label(m) for m in members}
            member_rows = []
            for m in members:
                member_rows.append({
                    "id": m["user_id"],
                    "name": names[m["user_id"]],
                    "balance_base": balances.get(m["user_id"], 0),
                    "link_payer": m.get("link_payer"),
                })
            history = []
            for r in st.history(chat_id, 20, 0):
                history.append({
                    "id": r["id"],
                    "kind": r["kind"],
                    "title": r["title"],
                    "payer_id": r["payer"],
                    "payer_name": names.get(r["payer"], str(r["payer"])),
                    "debtor_id": r.get("debtor"),
                    "debtor_name": names.get(r.get("debtor"), ""),
                    "amount_minor": r["amount_minor"],
                    "currency": r["currency"],
                    "amount_base": r["amount_base"],
                    "created_at": r["created_at"],
                })
            transfers = [
                {"from_id": t["from_id"],
                 "from_name": names.get(t["from_id"], str(t["from_id"])),
                 "to_id": t["to_id"],
                 "to_name": names.get(t["to_id"], str(t["to_id"])),
                 "amount_base": t["amount_base"]}
                for t in st.combined_transfers(chat_id)
            ]
            base.update({
                "viewer": {"id": user_id, "currency": member.get("currency") or "USD",
                           "link_payer": member.get("link_payer")},
                "members": member_rows,
                "total_base": st.total_expenses_base(chat_id),
                "transfers": transfers,
                "history": history,
            })
            self._json(200, base)

        # ---- POST ------------------------------------------------------
        def do_POST(self):
            try:
                parsed = urllib.parse.urlparse(self.path)
                body = self._read_json()
                user, init_chat = self._auth_user()
                chat_id = self._chat_id(body=body)
                if init_chat and init_chat.get("id") and int(init_chat["id"]) != chat_id:
                    raise ApiError(403, "Чат не совпадает с запуском Web App")
                user_id = self._uid(user)
                handler = {
                    "/api/join": self._join,
                    "/api/expense": self._expense,
                    "/api/settle": self._settle,
                    "/api/link": self._link,
                    "/api/currency": self._currency,
                    "/api/leave": self._leave,
                }.get(parsed.path)
                if not handler:
                    raise ApiError(404, "not found")
                handler(chat_id, user_id, user, body)
            except ApiError as exc:
                self._json(exc.status, {"error": exc.message})
            except BrokenPipeError:
                pass
            except Exception as exc:  # pragma: no cover
                try:
                    self._json(500, {"error": str(exc)})
                except Exception:
                    pass

        def _join(self, chat_id, user_id, user, body):
            name = ((user.get("first_name") or "") + " " + (user.get("last_name") or "")).strip()
            st.ensure_bank(chat_id, body.get("chat_title"))
            try:
                st.join(chat_id, user_id, user.get("username"), name or str(user_id))
            except BankFullError as exc:
                raise ApiError(400, str(exc))
            self._json(200, {"ok": True})

        def _expense(self, chat_id, user_id, user, body):
            self._member_or_403(chat_id, user_id)
            title = str(body.get("title") or "").strip()[:120]
            if not title:
                raise ApiError(400, "Укажи название траты")
            currency = str(body.get("currency") or "USD").upper()
            if currency not in CURRENCIES:
                raise ApiError(400, "Неподдерживаемая валюта")
            minor = _valid_amount_minor(body.get("amount"))
            payer_id = body.get("payer_id")
            try:
                payer_id = int(payer_id) if payer_id is not None else user_id
            except Exception:
                raise ApiError(400, "Некорректный плательщик")
            if not st.get_member(chat_id, payer_id):
                raise ApiError(400, "Плательщик должен быть участником банка")
            rates = get_rates_sync(st, required=True)
            amount_base = to_base_cents(minor, currency, rates)
            expense_id = st.add_expense(chat_id, payer_id, user_id, title,
                                         minor, currency, amount_base)
            self._json(200, {"ok": True, "expense_id": expense_id})

        def _settle(self, chat_id, user_id, user, body):
            self._member_or_403(chat_id, user_id)
            try:
                debtor_id = int(body.get("debtor_id"))
                payer_id = int(body.get("payer_id"))
            except Exception:
                raise ApiError(400, "Выбери, чей долг и кто платит")
            if not st.get_member(chat_id, debtor_id) or not st.get_member(chat_id, payer_id):
                raise ApiError(400, "Участник не найден в банке")
            scope = str(body.get("scope") or "combined").strip().lower()
            if scope not in ("combined", "shared", "personal"):
                raise ApiError(400, "Неизвестный тип долга")
            creditor_id = None
            if scope == "combined":
                if body.get("creditor_id") is not None:
                    try:
                        creditor_id = int(body.get("creditor_id"))
                    except Exception:
                        raise ApiError(400, "Некорректный получатель платежа")
                    if creditor_id == debtor_id:
                        raise ApiError(400, "Должник не может платить долг самому себе")
                    if not st.get_member(chat_id, creditor_id):
                        raise ApiError(400, "Получатель не найден в банке")
                outgoing = st.outgoing_transfers(chat_id, debtor_id)
                if creditor_id is not None:
                    outgoing = [t for t in outgoing if t["to_id"] == creditor_id]
                if not outgoing:
                    raise ApiError(400, "Этому участнику ничего не должны")
                limit_base = sum(int(t["amount_base"]) for t in outgoing)
            elif scope == "personal":
                if body.get("creditor_id") is None:
                    raise ApiError(400, "Выбери, кому отдаём личный долг")
                try:
                    creditor_id = int(body.get("creditor_id"))
                except Exception:
                    raise ApiError(400, "Некорректный получатель платежа")
                if creditor_id == debtor_id:
                    raise ApiError(400, "Должник не может платить долг самому себе")
                if not st.get_member(chat_id, creditor_id):
                    raise ApiError(400, "Получатель не найден в банке")
                debt = st.personal_debts_map(chat_id).get(
                    (debtor_id, creditor_id), 0)
                if debt <= 0:
                    raise ApiError(400, "Этому участнику ничего не должны")
                limit_base = debt
            else:
                shared = st.shared_balances(chat_id)
                debt = -shared.get(debtor_id, 0)
                if debt <= 0:
                    raise ApiError(400, "У этого участника нет долга")
                limit_base = debt
                if body.get("creditor_id") is not None:
                    try:
                        creditor_id = int(body.get("creditor_id"))
                    except Exception:
                        raise ApiError(400, "Некорректный получатель платежа")
                    if creditor_id == debtor_id:
                        raise ApiError(400, "Должник не может платить долг самому себе")
                    if not st.get_member(chat_id, creditor_id):
                        raise ApiError(400, "Получатель не найден в банке")
                    credit = shared.get(creditor_id, 0)
                    if credit <= 0:
                        raise ApiError(400, "Этому участнику ничего не должны")
                    limit_base = min(debt, credit)
            if body.get("full"):
                amount_base = limit_base
            else:
                currency = str(body.get("currency") or "USD").upper()
                if currency not in CURRENCIES:
                    raise ApiError(400, "Неподдерживаемая валюта")
                minor = _valid_amount_minor(body.get("amount"))
                amount_base = to_base_cents(minor, currency, get_rates_sync(st, required=True))
                if amount_base > limit_base:
                    raise ApiError(400, "Сумма больше долга")
            try:
                if scope == "combined":
                    st.close_combined(chat_id, payer_id, debtor_id, amount_base,
                                      creditor=creditor_id)
                else:
                    st.add_settlement(chat_id, payer_id, debtor_id, amount_base,
                                      creditor=creditor_id, scope=scope)
            except ValueError as exc:
                raise ApiError(400, str(exc))
            self._json(200, {"ok": True, "amount_base": amount_base,
                             "creditor_id": creditor_id, "scope": scope})

        def _link(self, chat_id, user_id, user, body):
            self._member_or_403(chat_id, user_id)
            try:
                who_id = int(body.get("who_id"))
            except Exception:
                raise ApiError(400, "Выбери, кого привязывать")
            payer_raw = body.get("payer_id")
            payer_id = None
            if payer_raw is not None:
                try:
                    payer_id = int(payer_raw)
                except Exception:
                    raise ApiError(400, "Некорректный плательщик")
            if not st.get_member(chat_id, who_id):
                raise ApiError(400, "Участник не найден в банке")
            if payer_id is not None:
                if payer_id == who_id or not st.get_member(chat_id, payer_id):
                    raise ApiError(400, "Плательщик должен быть другим участником банка")
            st.set_link(chat_id, who_id, payer_id)
            self._json(200, {"ok": True})

        def _currency(self, chat_id, user_id, user, body):
            self._member_or_403(chat_id, user_id)
            code = str(body.get("code") or "").upper()
            if code not in CURRENCIES:
                raise ApiError(400, "Неподдерживаемая валюта")
            st.set_currency(chat_id, user_id, code)
            self._json(200, {"ok": True})

        def _leave(self, chat_id, user_id, user, body):
            self._member_or_403(chat_id, user_id)
            if st.balances(chat_id).get(user_id, 0) != 0:
                raise ApiError(400, "Выйти можно только при нулевом балансе")
            st.remove_member(chat_id, user_id)
            self._json(200, {"ok": True})

    return Handler


def start_webserver(st: Store, token: str, port: int = 8080, host: str = "0.0.0.0"):
    dev_user_id = os.environ.get("WEBAPP_DEV_USER_ID", "")
    server = ThreadingHTTPServer((host, int(port)), make_handler(st, token, dev_user_id))
    thread = threading.Thread(target=server.serve_forever, daemon=True,
                                name="jewish-webapp")
    thread.start()
    return server
