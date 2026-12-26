"""/jewish — общий банк трат для группового чата.

Команды: /jewish (панель), /jewish <товар сумма валюта>, /add, /balance,
/join, /help. Трата делится поровну между участниками банка; участник с
привязкой платит через своего плательщика; третью лицо может закрыть
чужой долг (подарок: долг списывается). Суммы хранятся в USD-центах по
курсу на момент траты, каждый видит суммы в своей валюте.
"""

from __future__ import annotations

import base64
import io
import logging
import os
import time
from datetime import datetime
from decimal import Decimal, InvalidOperation

from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
    WebAppInfo,
)
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from money import (
    CURRENCIES,
    FALLBACK_RATES,
    RatesUnavailable,
    format_money,
    parse_expense_text,
    parse_simple_amount,
    parse_to_minor,
    to_base_cents,
)
import extras
import statement as statement_mod
from constants import (
    DEFAULT_BANK_TITLE,
    DEFAULT_CATEGORY,
    DEFAULT_CURRENCY,
    DEFAULT_DB_PATH,
    DEFAULT_DEBT_TITLE,
    DEFAULT_MAX_MEMBERS,
    DRAFT_TTL_SECONDS,
    HISTORY_CSV_FILENAME,
    HISTORY_PAGE_SIZE,
    HOUSEKEEPING_FIRST_DELAY_SECONDS,
    HOUSEKEEPING_MIN_INTERVAL_SECONDS,
    HOUSEKEEPING_POLL_INTERVAL_SECONDS,
    KIND_DEBT,
    KIND_SETTLEMENT,
    KINDS,
    MAX_NOTE_LENGTH,
    MAX_RECEIPT_RAW_BYTES,
    MAX_RECURRING_TITLE_LENGTH,
    MAX_STATEMENT_MESSAGE_LENGTH,
    MAX_TITLE_LENGTH,
    META_DIGEST_PREFIX,
    META_LAST_HOUSEKEEPING,
    SECONDS_PER_DAY,
    SPLIT_EQUAL,
    SPLIT_EXACT,
    SPLIT_PARTICIPANTS,
    SPLIT_WEIGHTS,
    STATE_KIND_FSM,
    STATE_PANEL_PREFIX,
    STATEMENT_ALL_SLUG,
    STATEMENT_CSV_FILENAME,
    STATEMENT_FILENAME_PREFIX,
    STATEMENT_TXT_FILENAME,
    STEP_DEBT_AMOUNT,
    STEP_EDIT_AMOUNT,
    STEP_EDIT_NOTE,
    STEP_EDIT_TITLE,
    STEP_EXPENSE_DRAFT,
    STEP_EXPENSE_INPUT,
    STEP_EXPENSE_SHARES,
    STEP_RECEIPT_PHOTO,
    STEP_RECURRING_AMOUNT,
    STEP_RECURRING_CONFIRM,
    STEP_RECURRING_DAY,
    STEP_RECURRING_TITLE,
    STEP_SETTLE_CUSTOM,
    STEP_SETTLE_DRAFT,
    TRASH_RESTORE_WINDOW_SECONDS,
    WEEK_SECONDS,
)
from rates import get_rates as get_store_rates
from services import (
    build_reminder_message,
    close_all_debts,
    display_name,
    member_label,
    member_name_map as name_map,
)
from store import BankFullError, Store
from web_auth import encode_start_param
from time_utils import current_ym
from bot_views import (
    INSTRUCTION_TEXT,
    _draft_order,
    _entry_kind_text,
    _hist_cb,
    _outgoing_totals,
    _settle_limits,
    _settlement_target_html,
    esc,
    fmt_in,
    fmt_signed_in,
    menu_keyboard,
    name_of,
    render_balances,
    render_currency,
    render_debt_creditor,
    render_debt_debtor,
    render_edit_list,
    render_entry_categories,
    render_entry_manage,
    render_entry_member_choice,
    render_expense_categories,
    render_expense_confirm,
    render_expense_parts,
    render_expense_shares_mode,
    render_expense_shares_prompt,
    render_history,
    render_history_delete_confirm,
    render_history_delete_list,
    render_instruction,
    render_leave_confirm,
    render_link_payer,
    render_link_who,
    render_main,
    render_members,
    render_recurring,
    render_recurring_confirm,
    render_reminder_style,
    render_settle_all_confirm,
    render_settle_amount,
    render_settle_confirm,
    render_settle_debtors,
    render_settle_payers,
    render_statement_screen,
    render_stats,
    render_templates,
    render_trash,
    short,
    viewer_currency,
)

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO
)
log = logging.getLogger("jewish")

HISTORY_PAGE = HISTORY_PAGE_SIZE
STATE_TTL = DRAFT_TTL_SECONDS
STATE_KIND = STATE_KIND_FSM
# Public base URL of the Mini App (no trailing slash). Set from WEBAPP_URL /
# APP_URL env or by the webhook layer (app.py) from the request Host.
WEBAPP_URL = ""


def set_webapp_base(url: str = ""):
    global WEBAPP_URL
    env_url = (os.environ.get("WEBAPP_URL") or os.environ.get("APP_URL") or "").rstrip("/")
    WEBAPP_URL = env_url or (url or "").rstrip("/")


BOT_USERNAME = ""


def set_bot_username(name: str = ""):
    global BOT_USERNAME
    BOT_USERNAME = (name or "").lstrip("@")


def webapp_start_param(chat_id: int) -> str:
    """Encode chat_id for t.me ?startapp= (shared with the Mini App auth)."""
    return encode_start_param(chat_id)


def load_env(path=".env"):
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip())


# ---------------------------------------------------------------- helpers
def store(ctx: ContextTypes.DEFAULT_TYPE) -> Store:
    return ctx.application.bot_data["store"]


def get_state(st: Store, chat_id: int, user_id: int):
    state = st.get_draft(chat_id, user_id, STATE_KIND)
    if not state:
        return None
    if time.time() - float(state.get("ts", 0)) > STATE_TTL:
        st.delete_draft(chat_id, user_id, STATE_KIND)
        return None
    return state


def set_state(st: Store, chat_id: int, user_id: int, state: dict):
    payload = dict(state)
    payload["ts"] = time.time()
    st.set_draft(chat_id, user_id, STATE_KIND, payload)


async def get_rates(ctx: ContextTypes.DEFAULT_TYPE, required: bool = False):
    """Cached rates from the shared service (kept as bot-facing wrapper)."""
    return await get_store_rates(store(ctx), required=required)


async def _send_statement_text(ctx, chat_id: int, text: str, slug: str,
                               bank_title: str, period_label: str):
    bot = ctx.application.bot
    if len(text) <= MAX_STATEMENT_MESSAGE_LENGTH:
        await bot.send_message(chat_id=chat_id, text=text, parse_mode=None)
        return
    await bot.send_message(
        chat_id=chat_id, parse_mode="HTML",
        text=(f"📄 <b>Выписка · {esc(bank_title)}</b>\n"
              f"<i>{esc(period_label)}</i>\n\n"
              "Полная выписка во вложении 👇"))
    from telegram import InputFile
    buf = io.BytesIO(text.encode("utf-8"))
    buf.name = STATEMENT_TXT_FILENAME.format(prefix=STATEMENT_FILENAME_PREFIX, slug=slug)
    await bot.send_document(
        chat_id=chat_id,
        document=InputFile(buf, filename=STATEMENT_TXT_FILENAME.format(prefix=STATEMENT_FILENAME_PREFIX, slug=slug)),
        caption="📄 Выписка по банку")


# -------------------------------------------------------------- panel I/O
async def edit_message(query_or_message, text, kb):
    try:
        if hasattr(query_or_message, "edit_message_text"):
            await query_or_message.edit_message_text(
                text, reply_markup=kb, parse_mode="HTML")
        else:
            await query_or_message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except BadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise


async def show_panel(ctx, chat_id: int, viewer_id: int, screen="main", offset=0):
    st = store(ctx)
    st.ensure_bank(chat_id, None)
    rates = await get_rates(ctx)
    if screen == "balances":
        text, kb = render_balances(st, chat_id, viewer_id, rates)
    elif screen == "history":
        text, kb = render_history(st, chat_id, viewer_id, offset, rates)
    elif screen == "members":
        text, kb = render_members(st, chat_id, viewer_id, rates)
    elif screen == "currency":
        text, kb = render_currency(st, chat_id, viewer_id)
    elif screen == "instruction":
        text, kb = render_instruction()
    elif screen == "stats":
        text, kb = render_stats(st, chat_id, viewer_id, rates)
    elif screen == "statement":
        text, kb = render_statement_screen(st, chat_id, viewer_id, rates)
    else:
        text, kb = render_main(st, chat_id, viewer_id, rates)
    bot = ctx.application.bot
    panel_id = get_user_panel_id(st, chat_id, viewer_id)
    if panel_id:
        try:
            await bot.edit_message_text(
                chat_id=chat_id, message_id=panel_id,
                text=text, reply_markup=kb, parse_mode="HTML")
            return
        except BadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return
    msg = await bot.send_message(
        chat_id=chat_id, text=text, reply_markup=kb, parse_mode="HTML")
    set_user_panel_id(st, chat_id, viewer_id, msg.message_id)


def get_user_panel_id(st: Store, chat_id: int, user_id: int):
    """Each member has their OWN panel message (stored as a bot_draft);
    navigating it never changes anyone else's screen."""
    draft = st.get_draft(chat_id, user_id, f"{STATE_PANEL_PREFIX}{user_id}")
    if draft and draft.get("message_id"):
        return int(draft["message_id"])
    return None


def set_user_panel_id(st: Store, chat_id: int, user_id: int, message_id: int):
    st.set_draft(chat_id, user_id, f"{STATE_PANEL_PREFIX}{user_id}", {"message_id": int(message_id)})


async def edit_user_panel(ctx, chat_id: int, user_id: int, text, kb):
    """Edit this user's own panel in place. Returns its id or None."""
    panel_id = get_user_panel_id(store(ctx), chat_id, user_id)
    if panel_id:
        try:
            await ctx.application.bot.edit_message_text(
                chat_id=chat_id, message_id=panel_id,
                text=text, reply_markup=kb, parse_mode="HTML")
            return panel_id
        except Exception:
            pass  # panel too old/deleted: caller falls back to a reply
    return None


async def send_as_user_panel(update, ctx, text, kb=None):
    """Show text on the caller's own panel; send a new personal message
    only if they have no editable panel yet. Returns the message id."""
    chat_id = update.effective_chat.id
    user_id = update.effective_user.id
    edited = await edit_user_panel(ctx, chat_id, user_id, text, kb)
    if edited:
        return edited
    msg = await update.effective_message.reply_text(
        text, reply_markup=kb, parse_mode="HTML")
    set_user_panel_id(store(ctx), chat_id, user_id, msg.message_id)
    return msg.message_id


async def require_member(ctx, chat_id, user_id) -> bool:
    return store(ctx).get_member(chat_id, user_id) is not None


def clear_state(st: Store, chat_id: int, user_id: int):
    st.delete_draft(chat_id, user_id, STATE_KIND)


# --------------------------------------------------------- expense drafting


async def build_expense_draft(ctx, chat_id, user_id, text):
    """Returns (draft, rates) or raises ValueError with user-facing text."""
    st = store(ctx)
    member = st.get_member(chat_id, user_id)
    if not member:
        raise ValueError("Ты не в банке. Сначала нажми «Вступить в общий банк» в /jewish")
    default_currency = member.get("currency") or DEFAULT_CURRENCY
    title, minor, code = parse_expense_text(text, default_currency)
    rates = await get_rates(ctx, required=True)
    payer = member.get("link_payer") or user_id
    if not st.get_member(chat_id, payer):
        payer = user_id
    draft = {
        "title": title,
        "amount_minor": minor,
        "currency": code,
        "amount_base": to_base_cents(minor, code, rates),
        "payer": payer,
        "added_by": user_id,
        "category": extras.guess_category(title),
    }
    return draft, rates


def expense_prompt():
    text = (
        "➕ <b>Новая трата</b>\n\n"
        "Напиши одной строкой товар и сумму с валютой, например:\n"
        "<code>Продукты 120 GEL</code>\n"
        "<code>Такси — 45$</code>\n"
        "<code>Ужин 300 грн</code>\n"
        "<code>Coffee $12.50</code>\n\n"
        "💡 Ответь <b>реплаем</b> на это сообщение (так работает даже с включённым privacy mode)."
    )
    kb = InlineKeyboardMarkup(
        [[InlineKeyboardButton("❌ Отмена", callback_data="exp:cancel")]])
    return text, kb


async def start_expense_prompt(update, ctx):
    chat_id = update.effective_chat.id
    user_id = update.effective_user.id
    st = store(ctx)
    st.ensure_bank(chat_id, update.effective_chat.title)
    if not await require_member(ctx, chat_id, user_id):
        await show_panel(ctx, chat_id, user_id, "main")
        return
    text, kb = expense_prompt()
    prompt_id = await send_as_user_panel(update, ctx, text, kb)
    set_state(st, chat_id, user_id, {
        "step": STEP_EXPENSE_INPUT, "prompt_message_id": prompt_id})


# ---------------------------------------------------------------- commands
async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if getattr(chat, "type", "") == "private":
        kb = None
        if WEBAPP_URL:
            # web_app inline buttons are allowed in private chats.
            kb = InlineKeyboardMarkup([[InlineKeyboardButton(
                "💎 Открыть банк", web_app=WebAppInfo(url=f"{WEBAPP_URL}/"))]])
        lines = [
            "👋 <b>Привет! Я помогаю делить общие траты.</b>",
            "",
            "Добавь меня в группу и напиши там <code>/jewish</code> — "
            "все участники вступят в общий банк, а я буду считать, кто кому сколько должен.",
            "",
            "🧾 Траты делятся поровну, суммы каждый видит в своей валюте "
            "(USD, EUR, GEL, UAH), а долг можно закрыть за себя или за другого.",
        ]
        if kb:
            lines.append("")
            lines.append("Открыть свои банки можно кнопкой ниже или «💎 Банк» в меню.")
        await update.effective_message.reply_text(
            "\n".join(lines), reply_markup=kb, parse_mode="HTML")
        return
    store(ctx).ensure_bank(chat.id, chat.title)
    await show_panel(ctx, chat.id, update.effective_user.id, "main")


async def cmd_jewish(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user
    st = store(ctx)
    st.ensure_bank(chat.id, chat.title)
    args = " ".join(ctx.args or []).strip()
    if args:
        # /jewish Продукты 120 GEL  -> draft confirm
        try:
            draft, rates = await build_expense_draft(ctx, chat.id, user.id, args)
        except ValueError as exc:
            await update.effective_message.reply_text(
                f"🤔 Не разобрал трату: {esc(str(exc))}\n\n"
                "Пиши так: <code>/jewish Продукты 120 GEL</code>\n"
                "Или открой Mini App — кнопка «🌐 Открыть банк» на панели.",
                parse_mode="HTML")
            return
        except RatesUnavailable:
            await update.effective_message.reply_text(
                "⚠️ Курсы валют временно недоступны, попробуй чуть позже.")
            return
        set_state(st, chat.id, user.id, {"step": STEP_EXPENSE_DRAFT, "draft": draft})
        text, kb = render_expense_confirm(st, chat.id, draft, rates, user.id)
        await send_as_user_panel(update, ctx, text, kb)
        return
    await show_panel(ctx, chat.id, user.id, "main")


async def cmd_add(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    args = " ".join(ctx.args or []).strip()
    if args:
        ctx.args = [args]
        await cmd_jewish(update, ctx)
    else:
        await start_expense_prompt(update, ctx)


async def cmd_balance(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    store(ctx).ensure_bank(chat.id, chat.title)
    await show_panel(ctx, chat.id, update.effective_user.id, "balances")


async def cmd_stats(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    store(ctx).ensure_bank(chat.id, chat.title)
    await show_panel(ctx, chat.id, update.effective_user.id, "stats")


async def cmd_statement(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    store(ctx).ensure_bank(chat.id, chat.title)
    await show_panel(ctx, chat.id, update.effective_user.id, "statement")


async def cmd_join(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user
    st = store(ctx)
    st.ensure_bank(chat.id, chat.title)
    try:
        st.join(chat.id, user.id, user.username, display_name(user))
    except BankFullError as exc:
        await update.effective_message.reply_text(f"⚠️ {exc}")
        return
    await show_panel(ctx, chat.id, user.id, "main")


HELP_TEXT = INSTRUCTION_TEXT


async def cmd_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(HELP_TEXT, parse_mode="HTML")


# ------------------------------------------------------------------ text
async def _edit_or_reply(ctx, message, prompt_id, chat_id: int, text: str, kb):
    sent = False
    if prompt_id:
        try:
            await ctx.application.bot.edit_message_text(
                chat_id=chat_id, message_id=prompt_id, text=text,
                reply_markup=kb, parse_mode="HTML")
            sent = True
        except BadRequest:
            sent = False
    if not sent:
        await message.reply_text(text, reply_markup=kb, parse_mode="HTML")


async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user
    message = update.effective_message
    if not message or not message.text:
        return
    st = store(ctx)
    state = get_state(st, chat.id, user.id)
    if not state:
        return
    # In groups with privacy mode only replies to the bot / commands arrive,
    # which is exactly the flow we want.
    try:
        await message.delete()
    except Exception:
        pass

    if state.get("step") == STEP_EXPENSE_INPUT:
        try:
            draft, rates = await build_expense_draft(ctx, chat.id, user.id, message.text)
        except ValueError as exc:
            await message.reply_text(f"⚠️ {exc}", parse_mode="HTML")
            return
        except RatesUnavailable:
            await message.reply_text("⚠️ Курсы валют временно недоступны, попробуй чуть позже.")
            return
        set_state(st, chat.id, user.id, {"step": STEP_EXPENSE_DRAFT, "draft": draft})
        text, kb = render_expense_confirm(st, chat.id, draft, rates, user.id)
        prompt_id = state.get("prompt_message_id")
        await _edit_or_reply(ctx, message, prompt_id, chat.id, text, kb)

    elif state.get("step") == STEP_EXPENSE_SHARES:
        draft = dict(state.get("draft") or {})
        mode = draft.get("split_mode") or SPLIT_EXACT
        members = _draft_order(st, chat.id, draft)
        tokens = [x.strip() for x in message.text.replace(";", ",").split(",") if x.strip()]
        if len(tokens) != len(members):
            await message.reply_text(
                f"⚠️ Нужно ровно {len(members)} значений через запятую — по одному на участника.")
            return
        split_values = {}
        if mode == SPLIT_EXACT:
            total = 0
            try:
                for m, tok in zip(members, tokens):
                    val = int(parse_to_minor(tok))
                    if val <= 0:
                        raise ValueError
                    split_values[str(m["user_id"])] = val
                    total += val
            except Exception:
                await message.reply_text(
                    "⚠️ Не разобрал суммы. Пример: <code>500, 300, 200</code>",
                    parse_mode="HTML")
                return
            if total != int(draft["amount_minor"]):
                await message.reply_text(
                    f"⚠️ Сумма долей {format_money(total, draft['currency'])} не равна "
                    f"сумме траты {format_money(draft['amount_minor'], draft['currency'])}. "
                    "Попробуй ещё раз.")
                return
        else:
            scale = Decimal(10000)
            try:
                for m, tok in zip(members, tokens):
                    d = Decimal(tok.replace(" ", "").replace(",", "."))
                    if d < 0:
                        raise ValueError
                    w = int((d * scale).to_integral_value())
                    if w > 0:
                        split_values[str(m["user_id"])] = w
            except (InvalidOperation, ValueError):
                await message.reply_text(
                    "⚠️ Не разобрал доли. Пример: <code>2, 1, 1</code>",
                    parse_mode="HTML")
                return
            if not split_values:
                await message.reply_text("⚠️ Сумма долей должна быть больше нуля.")
                return
        draft["split_mode"] = mode
        draft["split_values"] = split_values
        set_state(st, chat.id, user.id, {"step": STEP_EXPENSE_DRAFT, "draft": draft})
        try:
            rates_req = await get_rates(ctx, required=True)
        except RatesUnavailable:
            rates_req = rates
        text, kb = render_expense_confirm(st, chat.id, draft, rates_req, user.id)
        prompt_id = state.get("prompt_message_id")
        await _edit_or_reply(ctx, message, prompt_id, chat.id, text, kb)

    elif state.get("step") in (STEP_EDIT_TITLE, STEP_EDIT_NOTE):
        draft = state.get("draft") or {}
        entry_id = draft.get("entry_id")
        entry = st.get_entry(chat.id, entry_id) if entry_id else None
        if not entry or not st.can_modify(entry, user.id):
            clear_state(st, chat.id, user.id)
            await message.reply_text("⚠️ Запись не найдена или уже недоступна.")
            return
        raw = (message.text or "").strip()
        if state.get("step") == STEP_EDIT_TITLE:
            if not raw:
                await message.reply_text("⚠️ Название не может быть пустым.")
                return
            updates = {"title": raw[:MAX_TITLE_LENGTH]}
            flash = "✅ Название обновлено"
        else:
            updates = {"note": "" if raw in ("-", "—") else raw[:MAX_NOTE_LENGTH]}
            flash = "✅ Заметка обновлена" if updates["note"] else "✅ Заметка убрана"
        try:
            st.update_entry(chat.id, entry_id, updates)
        except ValueError as exc:
            await message.reply_text(f"⚠️ {exc}")
            return
        clear_state(st, chat.id, user.id)
        rates_req = await get_rates(ctx)
        text, kb = render_entry_manage(st, chat.id, user.id, entry_id, rates_req, flash=flash)
        prompt_id = state.get("prompt_message_id")
        await _edit_or_reply(ctx, message, prompt_id, chat.id, text, kb)

    elif state.get("step") == STEP_EDIT_AMOUNT:
        draft = state.get("draft") or {}
        entry_id = draft.get("entry_id")
        entry = st.get_entry(chat.id, entry_id) if entry_id else None
        if not entry or not st.can_modify(entry, user.id):
            clear_state(st, chat.id, user.id)
            await message.reply_text("⚠️ Запись не найдена или уже недоступна.")
            return
        try:
            minor, code = parse_simple_amount(message.text, entry["currency"])
        except ValueError as exc:
            await message.reply_text(f"⚠️ {exc}")
            return
        try:
            rates_req = await get_rates(ctx, required=True)
            amount_base = to_base_cents(minor, code, rates_req)
        except RatesUnavailable:
            await message.reply_text("⚠️ Курсы валют временно недоступны, попробуй чуть позже.")
            return
        try:
            st.update_entry(chat.id, entry_id, {
                "amount_minor": minor, "currency": code, "amount_base": amount_base})
        except ValueError as exc:
            await message.reply_text(f"⚠️ {exc}")
            return
        clear_state(st, chat.id, user.id)
        text, kb = render_entry_manage(st, chat.id, user.id, entry_id, rates_req,
                                       flash="✅ Сумма обновлена")
        prompt_id = state.get("prompt_message_id")
        await _edit_or_reply(ctx, message, prompt_id, chat.id, text, kb)

    elif state.get("step") in (STEP_RECURRING_TITLE, STEP_RECURRING_AMOUNT, STEP_RECURRING_DAY):
        prompt_id = state.get("prompt_message_id")
        draft = dict(state.get("draft") or {})
        member = st.get_member(chat.id, user.id)
        default_currency = (member or {}).get("currency") or DEFAULT_CURRENCY
        cancel_kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("❌ Отмена", callback_data="rec:cancel")]])
        if state.get("step") == STEP_RECURRING_TITLE:
            raw = (message.text or "").strip()
            if not raw:
                await message.reply_text("⚠️ Название не может быть пустым.")
                return
            draft = {"title": raw[:MAX_RECURRING_TITLE_LENGTH]}
            set_state(st, chat.id, user.id, {
                "step": STEP_RECURRING_AMOUNT, "draft": draft,
                "prompt_message_id": prompt_id})
            text = (
                "🔁 <b>Новый регулярный платёж</b>\n\n"
                f"Название: <b>{esc(draft['title'])}</b>\n\n"
                f"Напиши сумму — например <code>500</code> или <code>20 $</code> "
                f"(валюта по умолчанию — {default_currency}). "
                "Ответь реплаем на это сообщение.")
            await _edit_or_reply(ctx, message, prompt_id, chat.id, text, cancel_kb)
            return
        if state.get("step") == STEP_RECURRING_AMOUNT:
            try:
                minor, code = parse_simple_amount(message.text, default_currency)
            except ValueError as exc:
                await message.reply_text(f"⚠️ {exc}")
                return
            if minor <= 0 or code not in CURRENCIES:
                await message.reply_text("⚠️ Сумма должна быть больше нуля.")
                return
            draft["amount_minor"] = int(minor)
            draft["currency"] = code
            set_state(st, chat.id, user.id, {
                "step": STEP_RECURRING_DAY, "draft": draft,
                "prompt_message_id": prompt_id})
            text = (
                "🔁 <b>Новый регулярный платёж</b>\n\n"
                f"Название: <b>{esc(draft.get('title', ''))}</b>\n"
                f"Сумма: {format_money(int(minor), code)}\n\n"
                "Напиши день месяца числом от 1 до 31 — например <code>15</code>. "
                "В этот день бот напомнит о платеже.")
            await _edit_or_reply(ctx, message, prompt_id, chat.id, text, cancel_kb)
            return
        # recurring_day
        try:
            day = int((message.text or "").strip())
        except ValueError:
            await message.reply_text("⚠️ День месяца — число от 1 до 31.")
            return
        if not 1 <= day <= 31:
            await message.reply_text("⚠️ День месяца — число от 1 до 31.")
            return
        draft["day_of_month"] = day
        payer = (member or {}).get("link_payer") or user.id
        if not st.get_member(chat.id, payer):
            payer = user.id
        draft["payer"] = payer
        draft["category"] = extras.guess_category(draft.get("title", ""))
        set_state(st, chat.id, user.id, {
            "step": STEP_RECURRING_CONFIRM, "draft": draft,
            "prompt_message_id": prompt_id})
        rates = await get_rates(ctx)
        text, kb = render_recurring_confirm(st, chat.id, user.id, draft, rates)
        await _edit_or_reply(ctx, message, prompt_id, chat.id, text, kb)
        return

    elif state.get("step") == STEP_SETTLE_CUSTOM:
        draft = state.get("draft") or {}
        member = st.get_member(chat.id, user.id)
        default_currency = (member or {}).get("currency") or DEFAULT_CURRENCY
        try:
            minor, code = parse_simple_amount(message.text, default_currency)
        except ValueError as exc:
            await message.reply_text(f"⚠️ {exc}")
            return
        try:
            rates = await get_rates(ctx, required=True)
            amount_base = to_base_cents(minor, code, rates)
        except RatesUnavailable:
            await message.reply_text("⚠️ Курсы валют временно недоступны, попробуй чуть позже.")
            return
        debt, creditor, limit = _settle_limits(st, chat.id, draft)
        if debt <= 0:
            await message.reply_text("У этого участника больше нет долга.")
            clear_state(st, chat.id, user.id)
            return
        if creditor is None and draft.get("creditor") is not None:
            await message.reply_text(
                "⚠️ Выбранному получателю уже ничего не должны — начни оплату заново.")
            clear_state(st, chat.id, user.id)
            return
        if amount_base > limit:
            names = name_map(st, chat.id)
            if amount_base > debt:
                why = f"это больше долга ({fmt_in(debt, default_currency, rates)})"
            elif creditor is not None:
                why = (f"этому получателю можно отдать не больше "
                       f"{fmt_in(limit, default_currency, rates)}")
            else:
                why = f"это больше долга ({fmt_in(debt, default_currency, rates)})"
            await message.reply_text(
                f"⚠️ Сумма слишком большая: {why}. "
                "Напиши сумму меньше или нажми «Погасить полностью».")
            return
        draft = dict(draft)
        draft["amount_base"] = amount_base
        set_state(st, chat.id, user.id, {"step": STEP_SETTLE_DRAFT, "draft": draft})
        text, kb = render_settle_confirm(st, chat.id, user.id, draft, rates)
        prompt_id = state.get("prompt_message_id")
        await _edit_or_reply(ctx, message, prompt_id, chat.id, text, kb)

    elif state.get("step") == STEP_DEBT_AMOUNT:
        draft = state.get("draft") or {}
        member = st.get_member(chat.id, user.id)
        default_currency = (member or {}).get("currency") or DEFAULT_CURRENCY
        try:
            minor, code = parse_simple_amount(message.text, default_currency)
        except ValueError as exc:
            await message.reply_text(f"⚠️ {exc}")
            return
        try:
            rates = await get_rates(ctx, required=True)
            amount_base = to_base_cents(minor, code, rates)
        except RatesUnavailable:
            await message.reply_text("⚠️ Курсы валют временно недоступны, попробуй чуть позже.")
            return
        debtor_id, creditor_id = draft.get("debtor"), draft.get("creditor")
        if (not debtor_id or not creditor_id or debtor_id == creditor_id
                or not st.get_member(chat.id, debtor_id)
                or not st.get_member(chat.id, creditor_id)):
            await message.reply_text(
                "⚠️ Участники изменились — начни заново: /jewish → «📌 Повесить долг».")
            clear_state(st, chat.id, user.id)
            return
        debtor_before = int(st.balances(chat.id).get(debtor_id, 0))
        st.add_debt(chat.id, creditor_id, debtor_id, user.id, DEFAULT_DEBT_TITLE,
                    minor, code, amount_base)
        debtor_after = int(st.balances(chat.id).get(debtor_id, 0))
        clear_state(st, chat.id, user.id)
        names = name_map(st, chat.id)
        currency = viewer_currency(st, chat.id, user.id)
        if debtor_before != 0:
            balance_line = (
                f"\nБаланс {esc(name_of(names, debtor_id))}: "
                f"{fmt_signed_in(debtor_before, currency, rates)} → "
                f"{fmt_signed_in(debtor_after, currency, rates)}")
        else:
            balance_line = (
                f"\nБаланс {esc(name_of(names, debtor_id))}: "
                f"{fmt_signed_in(debtor_after, currency, rates)}")
        text = (
            "✅ <b>Долг добавлен</b>\n\n"
            f"📌 <b>{esc(name_of(names, debtor_id))}</b> должен(на) "
            f"<b>{esc(name_of(names, creditor_id))}</b> — {format_money(minor, code)}"
            + (f" ≈ {fmt_in(amount_base, currency, rates)}" if code != currency else "")
            + balance_line
        )
        kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton("↩️ Меню /jewish", callback_data="menu")]])
        prompt_id = state.get("prompt_message_id")
        await _edit_or_reply(ctx, message, prompt_id, chat.id, text, kb)


async def on_photo(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user
    message = update.effective_message
    if not chat or not user or not message or not message.photo:
        return
    st = store(ctx)
    state = get_state(st, chat.id, user.id)
    if not state or state.get("step") != STEP_RECEIPT_PHOTO:
        return
    draft = state.get("draft") or {}
    entry_id = draft.get("entry_id")
    entry = st.get_entry(chat.id, entry_id) if entry_id else None
    if not entry or not st.can_modify(entry, user.id):
        clear_state(st, chat.id, user.id)
        await message.reply_text("⚠️ Запись не найдена или уже недоступна.")
        return
    try:
        await message.delete()
    except Exception:
        pass
    photo = message.photo[-1]
    try:
        tg_file = await ctx.application.bot.get_file(photo.file_id)
        raw = bytes(await tg_file.download_as_bytearray())
        if len(raw) > MAX_RECEIPT_RAW_BYTES:
            await message.reply_text("⚠️ Фото слишком большое — попробуй меньше или сожми.")
            return
        mime = "image/jpeg"
        data = f"data:{mime};base64," + base64.b64encode(raw).decode("ascii")
        st.set_receipt(chat.id, entry_id, data)
    except Exception:
        log.exception("receipt photo failed")
        await message.reply_text("⚠️ Не получилось сохранить фото, попробуй ещё раз.")
        return
    clear_state(st, chat.id, user.id)
    rates = await get_rates(ctx)
    text, kb = render_entry_manage(st, chat.id, user.id, entry_id, rates,
                                   flash="📎 Чек прикреплён")
    prompt_id = state.get("prompt_message_id")
    await _edit_or_reply(ctx, message, prompt_id, chat.id, text, kb)


# -------------------------------------------------------------- callbacks
async def _quiet_edit(query, text, **kwargs):
    """Edit a callback message, ignoring Telegram BadRequest noise."""
    kwargs.setdefault("parse_mode", "HTML")
    try:
        await query.edit_message_text(text, **kwargs)
    except BadRequest:
        pass


async def _cb_recurring_notice(query, ctx, st, chat_id: int, user_id: int, data: str, member, rates: dict, alert):
    rec_action = data.split(":")[1] if data.startswith("rec:") and ":" in data else ""
    if data.startswith("rec:") and rec_action in ("add", "skip"):
        parts = data.split(":")
        action = rec_action
        try:
            rec_id = int(parts[2])
        except (IndexError, ValueError):
            await alert("Некорректный платёж.")
            return
        rec = st.get_recurring(rec_id)
        if not rec or int(rec.get("chat_id")) != int(chat_id):
            await alert("Платёж не найден.")
            return
        if not member:
            await alert("Ты не участник банка. Нажми «Вступить в общий банк».")
            return
        ym = current_ym()
        if action == "skip":
            st.set_recurring_last_run(rec_id, ym)
            await query.answer("Пропущено")
            await _quiet_edit(
                query, f"🔁 «{esc(rec['title'])}» в этом месяце пропущено.")
            return
        if action == "add":
            try:
                rates_req = await get_rates(ctx, required=True)
                amount_base = to_base_cents(
                    int(rec["amount_minor"]), rec["currency"], rates_req)
            except RatesUnavailable:
                await alert("Курсы валют временно недоступны, попробуй позже.")
                return
            payer_id = rec.get("payer") if st.get_member(chat_id, rec.get("payer")) else user_id
            st.add_expense(
                chat_id, payer_id, user_id, rec["title"],
                int(rec["amount_minor"]), rec["currency"], amount_base,
                category=rec.get("category") or extras.guess_category(rec["title"]))
            st.set_recurring_last_run(rec_id, ym)
            await query.answer("✅ Регулярная трата добавлена")
            await _quiet_edit(
                query,
                f"✅ Добавлено: «{esc(rec['title'])}» — "
                f"{format_money(int(rec['amount_minor']), rec['currency'])}")
            return
        await query.answer()
        return


async def _cb_menu(query, ctx, st, chat_id: int, user_id: int, data: str, member, rates: dict, alert):
    if data == "menu":
        text, kb = render_main(st, chat_id, user_id, rates)
        await edit_message(query, text, kb)
        await query.answer()
        return


async def _cb_join(query, ctx, st, chat_id: int, user_id: int, data: str, member, rates: dict, alert):
    if data == "join":
        try:
            st.join(chat_id, user_id, user.username, display_name(user))
        except BankFullError as exc:
            await alert(str(exc))
            return
        text, kb = render_main(st, chat_id, user_id, rates)
        await edit_message(query, text, kb)
        await query.answer("✅ Ты в банке")
        return


async def _cb_view(query, ctx, st, chat_id: int, user_id: int, data: str, member, rates: dict, alert):
    if data.startswith("view:"):
        parts = data.split(":")
        screen = parts[1] if len(parts) > 1 else "main"
        offset = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        if screen == "balances":
            text, kb = render_balances(st, chat_id, user_id, rates)
        elif screen == "history":
            text, kb = render_history(st, chat_id, user_id, offset, rates)
        elif screen == "members":
            text, kb = render_members(st, chat_id, user_id, rates)
        elif screen == "currency":
            text, kb = render_currency(st, chat_id, user_id)
        elif screen == "instruction":
            text, kb = render_instruction()
        elif screen == "stats":
            text, kb = render_stats(st, chat_id, user_id, rates)
        elif screen == "statement":
            text, kb = render_statement_screen(st, chat_id, user_id, rates)
        elif screen == "remind_style":
            text, kb = render_reminder_style(st, chat_id, user_id)
        else:
            text, kb = render_main(st, chat_id, user_id, rates)
        await edit_message(query, text, kb)
        await query.answer()
        return


async def _cb_currency(query, ctx, st, chat_id: int, user_id: int, data: str, member, rates: dict, alert):
    if data.startswith("cur:"):
        if not member:
            await alert("Сначала вступи в банк.")
            return
        code = data[4:]
        if code in CURRENCIES:
            st.set_currency(chat_id, user_id, code)
        text, kb = render_currency(st, chat_id, user_id)
        await edit_message(query, text, kb)
        await query.answer(f"Валюта: {code}")
        return


async def _cb_leave(query, ctx, st, chat_id: int, user_id: int, data: str, member, rates: dict, alert):
    if data == "leave":
        if not member:
            await alert("Ты не в банке.")
            return
        text, kb = render_leave_confirm()
        await edit_message(query, text, kb)
        await query.answer()
        return


async def _cb_leave_yes(query, ctx, st, chat_id: int, user_id: int, data: str, member, rates: dict, alert):
    if data == "leave:yes":
        if not member:
            await alert("Ты не в банке.")
            return
        bal = st.balances(chat_id).get(user_id, 0)
        if bal != 0:
            currency = viewer_currency(st, chat_id, user_id)
            await alert(
                f"Выйти можно только при нулевом балансе. Твой баланс: "
                f"{fmt_signed_in(bal, currency, rates)}")
            return
        st.remove_member(chat_id, user_id)
        clear_state(st, chat_id, user_id)
        text, kb = render_main(st, chat_id, user_id, rates)
        await edit_message(query, text, kb)
        await query.answer("Ты вышел из банка")
        return


async def _cb_recurring(query, ctx, st, chat_id: int, user_id: int, data: str, member, rates: dict, alert):
    if data.startswith("rec:"):
        parts = data.split(":")
        action = parts[1] if len(parts) > 1 else ""
        if action == "list":
            text, kb = render_recurring(st, chat_id, user_id, rates)
            await edit_message(query, text, kb)
            await query.answer()
            return
        if action == "new":
            prompt = (
                "🔁 <b>Новый регулярный платёж</b>\n\n"
                "Напиши название — например, «Аренда» или «Интернет». "
                "Ответь реплаем на это сообщение.")
            kb = InlineKeyboardMarkup([[
                InlineKeyboardButton("❌ Отмена", callback_data="rec:cancel")]])
            set_state(st, chat_id, user_id, {
                "step": STEP_RECURRING_TITLE,
                "prompt_message_id": query.message.message_id})
            await edit_message(query, prompt, kb)
            await query.answer()
            return
        if action == "del" and len(parts) > 2 and parts[2].isdigit():
            ok = st.delete_recurring(chat_id, int(parts[2]))
            text, kb = render_recurring(
                st, chat_id, user_id, rates,
                flash="✅ Платёж удалён" if ok else "Платёж уже удалён")
            await edit_message(query, text, kb)
            await query.answer("Платёж удалён" if ok else "Не найден")
            return
        if action == "cancel":
            clear_state(st, chat_id, user_id)
            text, kb = render_recurring(st, chat_id, user_id, rates)
            await edit_message(query, text, kb)
            await query.answer("Отменено")
            return
        if action == "create":
            state = get_state(st, chat_id, user_id) or {}
            draft = state.get("draft") or {}
            try:
                title = (draft.get("title") or "").strip()[:MAX_RECURRING_TITLE_LENGTH]
                minor = int(draft.get("amount_minor") or 0)
                code = draft.get("currency") or ""
                day = int(draft.get("day_of_month") or 0)
                payer = int(draft.get("payer") or 0)
                if (not title or minor <= 0 or code not in CURRENCIES
                        or not 1 <= day <= 31 or not st.get_member(chat_id, payer)):
                    raise ValueError
            except (TypeError, ValueError):
                clear_state(st, chat_id, user_id)
                await alert("Черновик устарел — начни заново.")
                text, kb = render_recurring(st, chat_id, user_id, rates)
                await edit_message(query, text, kb)
                return
            st.add_recurring(
                chat_id, title, minor, code,
                extras.guess_category(title), payer, day, user_id)
            clear_state(st, chat_id, user_id)
            text, kb = render_recurring(st, chat_id, user_id, rates,
                                        flash=f"✅ «{esc(title)}» сохранён")
            await edit_message(query, text, kb)
            await query.answer("✅ Регулярный платёж добавлен")
            return
        await query.answer()
        return


async def _cb_history(query, ctx, st, chat_id: int, user_id: int, data: str, member, rates: dict, alert):
    if data.startswith("hist:"):
        parts = data.split(":")
        kind = parts[1] if len(parts) > 1 else ""
        if kind not in KINDS:
            kind = None
        offset = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        text, kb = render_history(st, chat_id, user_id, offset, rates, kind=kind)
        await edit_message(query, text, kb)
        await query.answer()
        return


async def _cb_trash(query, ctx, st, chat_id: int, user_id: int, data: str, member, rates: dict, alert):
    if data == "trash":
        text, kb = render_trash(st, chat_id, user_id, rates)
        await edit_message(query, text, kb)
        await query.answer()
        return


async def _cb_restore(query, ctx, st, chat_id: int, user_id: int, data: str, member, rates: dict, alert):
    if data.startswith("restore:"):
        try:
            entry_id = int(data.split(":", 1)[1])
        except ValueError:
            await alert("Некорректная запись.")
            return
        if st.restore_entry(chat_id, entry_id, within=TRASH_RESTORE_WINDOW_SECONDS):
            await query.answer("↩️ Запись возвращена в историю")
        else:
            await alert("Вернуть можно только в течение 24 часов.")
        text, kb = render_trash(st, chat_id, user_id, rates)
        await edit_message(query, text, kb)
        return


async def _cb_remind_style(query, ctx, st, chat_id: int, user_id: int, data: str, member, rates: dict, alert):
    if data.startswith("remind_style:"):
        raw = data.split(":", 1)[1].strip().lower()
        if not extras.is_valid_reminder_style(raw):
            await alert("Неизвестный стиль напоминаний.")
            return
        style = extras.normalize_reminder_style(raw)
        st.set_reminder_style(chat_id, style)
        flashed = "✅ Стиль: " + extras.style_label(style)
        text, kb = render_reminder_style(st, chat_id, user_id, flash=flashed)
        await edit_message(query, text, kb)
        await query.answer("Стиль сохранён")
        return


async def _cb_remind(query, ctx, st, chat_id: int, user_id: int, data: str, member, rates: dict, alert):
    if data == "remind":
        style = st.get_reminder_style(chat_id)
        text, count = build_reminder_message(st, chat_id, rates, style=style)
        if not count:
            await alert("Долгов нет — напоминать некому 🎉")
            return
        try:
            await ctx.application.bot.send_message(
                chat_id=chat_id, text=text, parse_mode="HTML")
            await query.answer("🔔 Напоминание отправлено в чат")
        except Exception:
            log.exception("remind failed")
            await alert("Не получилось отправить напоминание.")
        return


async def _cb_export(query, ctx, st, chat_id: int, user_id: int, data: str, member, rates: dict, alert):
    if data == "export":
        names = name_map(st, chat_id)
        csv_bytes = extras.history_to_csv(st.all_entries(chat_id), names)
        try:
            from telegram import InputFile
            buf = io.BytesIO(csv_bytes)
            buf.name = HISTORY_CSV_FILENAME
            await ctx.application.bot.send_document(
                chat_id=chat_id,
                document=InputFile(buf, filename=HISTORY_CSV_FILENAME),
                caption="📤 История банка (CSV)")
            await query.answer("📤 CSV отправлен в чат")
        except Exception:
            log.exception("export failed")
            await alert("Не получилось отправить CSV.")
        return


async def _cb_settle_all(query, ctx, st, chat_id: int, user_id: int, data: str, member, rates: dict, alert):
    if data == "settle_all":
        if not st.combined_transfers(chat_id):
            await alert("Долгов нет — все в расчёте 🎉")
            return
        text, kb = render_settle_all_confirm(st, chat_id, user_id, rates)
        await edit_message(query, text, kb)
        await query.answer()
        return


async def _cb_settle_all_yes(query, ctx, st, chat_id: int, user_id: int, data: str, member, rates: dict, alert):
    if data == "settle_all:yes":
        if not st.combined_transfers(chat_id):
            await alert("Долгов уже нет 🎉")
            return
        close_all_debts(st, chat_id)
        clear_state(st, chat_id, user_id)
        text, kb = render_balances(st, chat_id, user_id, rates)
        await edit_message(query, text, kb)
        await query.answer("🧹 Все долги закрыты")
        return


async def _cb_templates(query, ctx, st, chat_id: int, user_id: int, data: str, member, rates: dict, alert) -> bool:
    if data.startswith("tpl:"):
        parts = data.split(":")
        action = parts[1] if len(parts) > 1 else ""
        if action == "list":
            text, kb = render_templates(st, chat_id, user_id, rates)
            await edit_message(query, text, kb)
            await query.answer()
            return True
        if action == "del" and len(parts) > 2 and parts[2].isdigit():
            st.delete_template(chat_id, user_id, int(parts[2]))
            text, kb = render_templates(st, chat_id, user_id, rates)
            await edit_message(query, text, kb)
            await query.answer("Шаблон удалён")
            return True
        if action == "use" and len(parts) > 2 and parts[2].isdigit():
            tpl = next((x for x in st.list_templates(chat_id, user_id)
                        if int(x["id"]) == int(parts[2])), None)
            if not tpl:
                await alert("Шаблон не найден.")
                return True
            try:
                rates_req = await get_rates(ctx, required=True)
            except RatesUnavailable:
                await alert("Курсы валют временно недоступны.")
                return True
            payer = member.get("link_payer") or user_id
            if not st.get_member(chat_id, payer):
                payer = user_id
            draft = {
                "title": tpl["title"],
                "amount_minor": int(tpl["amount_minor"]),
                "currency": tpl["currency"],
                "amount_base": to_base_cents(
                    int(tpl["amount_minor"]), tpl["currency"], rates_req),
                "payer": payer,
                "added_by": user_id,
                "category": tpl.get("category") or extras.guess_category(tpl["title"]),
            }
            set_state(st, chat_id, user_id, {"step": STEP_EXPENSE_DRAFT, "draft": draft})
            text, kb = render_expense_confirm(st, chat_id, draft, rates_req, user_id)
            await edit_message(query, text, kb)
            await query.answer()
            return True
        return False


async def _cb_edit(query, ctx, st, chat_id: int, user_id: int, data: str, member, rates: dict, alert) -> bool:
    if data.startswith("edit:"):
        parts = data.split(":")
        action = parts[1] if len(parts) > 1 else ""
        if action == "list":
            offset = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
            text, kb = render_edit_list(st, chat_id, user_id, offset, rates)
            await edit_message(query, text, kb)
            await query.answer()
            return True
        try:
            entry_id = int(parts[2]) if len(parts) > 2 else 0
        except ValueError:
            await alert("Некорректная запись.")
            return True
        entry = st.get_entry(chat_id, entry_id)
        if not entry:
            await alert("Запись не найдена или удалена.")
            return True
        if not st.can_modify(entry, user_id):
            await alert("Менять можно только свои записи (кто добавил или платил).")
            return True
        if action == "open":
            text, kb = render_entry_manage(st, chat_id, user_id, entry_id, rates)
            await edit_message(query, text, kb)
            await query.answer()
            return True
        if action in ("title", "amount", "note"):
            if entry["kind"] == KIND_SETTLEMENT:
                await alert("Закрытие долга нельзя изменить.")
                return True
            prompts = {
                "title": (f"✏️ <b>Новое название</b>\n\nЗапись №{entry_id}: "
                          f"{esc(entry['title'] or '')}\n\nНапиши название и ответь "
                          "реплаем на это сообщение."),
                "amount": (f"✏️ <b>Новая сумма</b>\n\nЗапись №{entry_id}: "
                           f"{format_money(entry['amount_minor'], entry['currency'])}\n\n"
                           f"Напиши сумму одной строкой, например <code>500</code> или "
                           f"<code>20 $</code> (валюта по умолчанию — {entry['currency']})."),
                "note": (f"📝 <b>Заметка к записи №{entry_id}</b>\n\n"
                         "Напиши текст заметки (или <code>-</code>, чтобы убрать). "
                         "Ответь реплаем на это сообщение."),
            }
            kb = InlineKeyboardMarkup([[
                InlineKeyboardButton("❌ Отмена", callback_data=f"edit:open:{entry_id}:0")]])
            await edit_message(query, prompts[action], kb)
            set_state(st, chat_id, user_id, {
                "step": f"edit_{action}",
                "draft": {"entry_id": entry_id},
                "prompt_message_id": query.message.message_id})
            await query.answer()
            return True
        if action == "cat":
            text, kb = render_entry_categories(entry_id, entry.get("category") or DEFAULT_CATEGORY)
            await edit_message(query, text, kb)
            await query.answer()
            return True
        if action == "setcat" and len(parts) > 3:
            code = parts[3]
            if code not in extras.CATEGORIES:
                await alert("Неизвестная категория.")
                return True
            st.update_entry(chat_id, entry_id, {"category": code})
            text, kb = render_entry_manage(st, chat_id, user_id, entry_id, rates,
                                           flash="✅ Категория обновлена")
            await edit_message(query, text, kb)
            await query.answer()
            return True
        if action in ("payer", "debtor"):
            text, kb = render_entry_member_choice(
                st, chat_id, user_id, entry_id, action, rates)
            await edit_message(query, text, kb)
            await query.answer()
            return True
        if action in ("setpayer", "setdebtor") and len(parts) > 3:
            try:
                uid = int(parts[3])
            except ValueError:
                await alert("Некорректный участник.")
                return True
            if not st.get_member(chat_id, uid):
                await alert("Участник не найден в банке.")
                return True
            if action == "setdebtor":
                if entry["kind"] != KIND_DEBT:
                    await alert("У траты нет должника.")
                    return True
                if uid == int(entry["payer"]):
                    await alert("Должник и получатель должны быть разными.")
                    return True
                updates = {"debtor": uid}
            else:
                if entry["kind"] == KIND_DEBT and uid == int(entry["debtor"]):
                    await alert("Должник и получатель должны быть разными.")
                    return True
                updates = {"payer": uid}
            try:
                st.update_entry(chat_id, entry_id, updates)
            except ValueError as exc:
                await alert(str(exc))
                return True
            text, kb = render_entry_manage(st, chat_id, user_id, entry_id, rates,
                                           flash="✅ Участник обновлён")
            await edit_message(query, text, kb)
            await query.answer()
            return True
        if action == "receipt":
            if entry["kind"] == KIND_SETTLEMENT:
                await alert("К закрытию долга чек не прикрепить.")
                return True
            prompt = (
                "📎 <b>Чек к записи №%s</b>\n\n"
                "Пришли фото чека одним сообщением (ответь на это сообщение)." % entry_id)
            kb = InlineKeyboardMarkup([[
                InlineKeyboardButton("❌ Отмена", callback_data=f"edit:open:{entry_id}:0")]])
            await edit_message(query, prompt, kb)
            set_state(st, chat_id, user_id, {
                "step": STEP_RECEIPT_PHOTO,
                "draft": {"entry_id": entry_id},
                "prompt_message_id": query.message.message_id})
            await query.answer()
            return True
        if action == "receipt_off":
            st.delete_receipt(chat_id, entry_id)
            text, kb = render_entry_manage(st, chat_id, user_id, entry_id, rates,
                                           flash="🗑 Чек убран")
            await edit_message(query, text, kb)
            await query.answer()
            return True
        return False


async def _cb_debt_menu(query, ctx, st, chat_id: int, user_id: int, data: str, member, rates: dict, alert):
    if data == "debt":
        text, kb = render_debt_debtor(st, chat_id, user_id, rates)
        await edit_message(query, text, kb)
        await query.answer()
        return


async def _cb_debt(query, ctx, st, chat_id: int, user_id: int, data: str, member, rates: dict, alert) -> bool:
    if data.startswith("debt:"):
        action = data[5:]
        if action == "cancel":
            clear_state(st, chat_id, user_id)
            text, kb = render_main(st, chat_id, user_id, rates)
            await edit_message(query, text, kb)
            await query.answer("Отменено")
            return True
        if action.startswith("who:"):
            try:
                debtor_id = int(action.split(":", 1)[1])
            except ValueError:
                await alert("Некорректный участник.")
                return True
            if not st.get_member(chat_id, debtor_id):
                await alert("Участник не найден в банке.")
                return True
            if len(st.list_members(chat_id)) < 2:
                await alert("В банке пока один участник — нужен хотя бы ещё один.")
                return True
            text, kb = render_debt_creditor(st, chat_id, user_id, debtor_id, rates)
            await edit_message(query, text, kb)
            await query.answer()
            return True
        if action.startswith("cred:"):
            parts = action.split(":")
            if len(parts) != 3:
                await alert("Некорректный выбор.")
                return True
            try:
                debtor_id, creditor_id = int(parts[1]), int(parts[2])
            except ValueError:
                await alert("Некорректный выбор.")
                return True
            if (debtor_id == creditor_id or not st.get_member(chat_id, debtor_id)
                    or not st.get_member(chat_id, creditor_id)):
                await alert("Некорректный выбор.")
                return True
            names = name_map(st, chat_id)
            currency = viewer_currency(st, chat_id, user_id)
            text = (
                f"✏️ <b>Сумма долга</b>\n\n"
                f"📌 <b>{esc(name_of(names, debtor_id))}</b> → "
                f"<b>{esc(name_of(names, creditor_id))}</b>\n"
                f"Напиши сумму одной строкой, например <code>500</code> или "
                f"<code>20 $</code> (валюта по умолчанию — {currency})."
            )
            kb = InlineKeyboardMarkup(
                [[InlineKeyboardButton("❌ Отмена", callback_data="debt:cancel")]])
            await edit_message(query, text, kb)
            set_state(st, chat_id, user_id, {
                "step": STEP_DEBT_AMOUNT,
                "draft": {"debtor": debtor_id, "creditor": creditor_id},
                "prompt_message_id": query.message.message_id})
            await query.answer()
            return True
        return False


async def _cb_delete(query, ctx, st, chat_id: int, user_id: int, data: str, member, rates: dict, alert) -> bool:
    if data.startswith("del:"):
        parts = data.split(":")
        action = parts[1] if len(parts) > 1 else ""
        offset = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
        if action == "list":
            offset = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
            text, kb = render_history_delete_list(st, chat_id, user_id, offset, rates)
            await edit_message(query, text, kb)
            await query.answer()
            return True
        if action == "confirm" and len(parts) >= 3:
            try:
                entry_id = int(parts[2])
            except ValueError:
                await alert("Некорректная запись.")
                return True
            entry = st.get_entry(chat_id, entry_id)
            if entry and not st.can_modify(entry, user_id):
                await alert("Удалять можно только свои записи (кто добавил или платил).")
                return True
            text, kb = render_history_delete_confirm(
                st, chat_id, user_id, entry_id, offset, rates)
            if text is None:
                await alert("Запись уже удалена.")
                text, kb = render_history_delete_list(st, chat_id, user_id, offset, rates)
                await edit_message(query, text, kb)
                return True
            await edit_message(query, text, kb)
            await query.answer()
            return True
        if action == "yes" and len(parts) >= 3:
            try:
                entry_id = int(parts[2])
            except ValueError:
                await alert("Некорректная запись.")
                return True
            entry = st.get_entry(chat_id, entry_id)
            if entry and not st.can_modify(entry, user_id):
                await alert("Удалять можно только свои записи (кто добавил или платил).")
                return True
            if st.delete_entry(chat_id, entry_id, deleted_by=user_id):
                await query.answer("🗑 Удалено (вернуть можно 24 ч в корзине)")
            else:
                await alert("Запись уже удалена.")
            text, kb = render_history(st, chat_id, user_id, offset, rates)
            await edit_message(query, text, kb)
            return True
        return False


async def _cb_add(query, ctx, st, chat_id: int, user_id: int, data: str, member, rates: dict, alert):
    if data == "add":
        await query.answer()
        await start_expense_prompt_from_query(query, ctx, chat_id, user_id)
        return


async def _cb_expense(query, ctx, st, chat_id: int, user_id: int, data: str, member, rates: dict, alert) -> bool:
    if data.startswith("exp:"):
        action = data[4:]
        if action == "cancel":
            clear_state(st, chat_id, user_id)
            text, kb = render_main(st, chat_id, user_id, rates)
            await edit_message(query, text, kb)
            await query.answer("Отменено")
            return True
        state = get_state(st, chat_id, user_id) or {}
        draft = state.get("draft")
        if not draft:
            await alert("Трата устарела, добавь её заново.")
            return True
        if action.startswith("payer:"):
            payer_id = int(action.split(":", 1)[1])
            if st.get_member(chat_id, payer_id):
                draft = dict(draft)
                draft["payer"] = payer_id
                set_state(st, chat_id, user_id,
                          {"step": STEP_EXPENSE_DRAFT, "draft": draft})
                text, kb = render_expense_confirm(st, chat_id, draft, rates, user_id)
                await edit_message(query, text, kb)
            await query.answer()
            return True
        if action == "back":
            set_state(st, chat_id, user_id, {"step": STEP_EXPENSE_DRAFT, "draft": dict(draft)})
            text, kb = render_expense_confirm(st, chat_id, draft, rates, user_id)
            await edit_message(query, text, kb)
            await query.answer()
            return True
        if action == "cat":
            text, kb = render_expense_categories(
                extras.normalize_category(draft.get("category")))
            await edit_message(query, text, kb)
            await query.answer()
            return True
        if action.startswith("setcat:"):
            code = action.split(":", 1)[1]
            if code not in extras.CATEGORIES:
                await alert("Неизвестная категория.")
                return True
            draft = dict(draft)
            draft["category"] = code
            set_state(st, chat_id, user_id, {"step": STEP_EXPENSE_DRAFT, "draft": draft})
            text, kb = render_expense_confirm(st, chat_id, draft, rates, user_id)
            await edit_message(query, text, kb)
            await query.answer("🏷 Категория выбрана")
            return True
        if action == "parts":
            text, kb = render_expense_parts(st, chat_id, draft)
            await edit_message(query, text, kb)
            await query.answer()
            return True
        if action.startswith("part:"):
            try:
                uid = int(action.split(":", 1)[1])
            except ValueError:
                await alert("Некорректный участник.")
                return True
            members = st.list_members(chat_id)
            all_ids = {m["user_id"] for m in members}
            if uid not in all_ids:
                await alert("Участник не найден в банке.")
                return True
            current = ({int(x) for x in draft["participants"]}
                       if draft.get("participants") is not None else set(all_ids))
            if uid in current:
                current.discard(uid)
            else:
                current.add(uid)
            draft = dict(draft)
            ordered = [m["user_id"] for m in members if m["user_id"] in current]
            draft["participants"] = None if set(ordered) == all_ids else ordered
            draft.pop("split_mode", None)
            draft.pop("split_values", None)
            set_state(st, chat_id, user_id, {"step": STEP_EXPENSE_DRAFT, "draft": draft})
            text, kb = render_expense_parts(st, chat_id, draft)
            await edit_message(query, text, kb)
            await query.answer()
            return True
        if action == "parts:all":
            draft = dict(draft)
            draft["participants"] = None
            draft.pop("split_mode", None)
            draft.pop("split_values", None)
            set_state(st, chat_id, user_id, {"step": STEP_EXPENSE_DRAFT, "draft": draft})
            text, kb = render_expense_parts(st, chat_id, draft)
            await edit_message(query, text, kb)
            await query.answer()
            return True
        if action == "parts:done":
            if draft.get("participants") is not None and not draft.get("participants"):
                await alert("Выбери хотя бы одного участника.")
                return True
            set_state(st, chat_id, user_id, {"step": STEP_EXPENSE_DRAFT, "draft": dict(draft)})
            text, kb = render_expense_confirm(st, chat_id, draft, rates, user_id)
            await edit_message(query, text, kb)
            await query.answer()
            return True
        if action == "shares":
            text, kb = render_expense_shares_mode(st, chat_id, draft)
            await edit_message(query, text, kb)
            await query.answer()
            return True
        if action.startswith("sharemode:"):
            mode = action.split(":", 1)[1]
            if mode not in (SPLIT_EXACT, SPLIT_WEIGHTS):
                await alert("Некорректный режим.")
                return True
            draft = dict(draft)
            draft["split_mode"] = mode
            draft.pop("split_values", None)
            text, kb = render_expense_shares_prompt(st, chat_id, draft, mode)
            await edit_message(query, text, kb)
            set_state(st, chat_id, user_id, {
                "step": STEP_EXPENSE_SHARES, "draft": draft,
                "prompt_message_id": query.message.message_id})
            await query.answer()
            return True
        if action == "tpl":
            st.add_template(
                chat_id, user_id, draft["title"], int(draft["amount_minor"]),
                draft["currency"],
                draft.get("category") or extras.guess_category(draft["title"]))
            await query.answer("⭐ Шаблон сохранён")
            return True
        if action == "confirm":
            try:
                rates_req = await get_rates(ctx, required=True)
            except RatesUnavailable:
                await alert("Курсы валют временно недоступны.")
                return True
            mode = draft.get("split_mode") or SPLIT_EQUAL
            participants = draft.get("participants")
            split_values = draft.get("split_values")
            if mode not in (SPLIT_EXACT, SPLIT_WEIGHTS):
                mode = SPLIT_EQUAL
            if mode == SPLIT_EQUAL and participants is not None and not participants:
                await alert("Выбери хотя бы одного участника.")
                return True
            kwargs = {"category": draft.get("category")
                      or extras.guess_category(draft["title"])}
            if mode in (SPLIT_EXACT, SPLIT_WEIGHTS) and split_values:
                kwargs["split_mode"] = mode
                kwargs["split_values"] = split_values
            elif participants is not None:
                kwargs["split_mode"] = SPLIT_PARTICIPANTS
                kwargs["participants"] = participants
            expense_id = st.add_expense(
                chat_id, draft["payer"], draft.get("added_by") or user_id,
                draft["title"], draft["amount_minor"], draft["currency"],
                draft["amount_base"], **kwargs)
            clear_state(st, chat_id, user_id)
            names = name_map(st, chat_id)
            members = st.list_members(chat_id)
            currency = viewer_currency(st, chat_id, user_id)
            if mode in (SPLIT_EXACT, SPLIT_WEIGHTS) and split_values:
                share_line = "Доли распределены по выбору"
            elif participants is not None:
                share_line = f"Делится на {len(participants)} участников"
            else:
                share = draft["amount_base"] // max(len(members), 1)
                share_line = f"Доля каждого: ≈ {fmt_in(share, currency, rates_req)}"
            cat_meta = extras.category_meta(kwargs["category"])
            text = (
                "✅ <b>Трата добавлена</b>\n\n"
                f"🛒 {esc(draft['title'])} — {format_money(draft['amount_minor'], draft['currency'])}\n"
                f"🏷 {cat_meta['emoji']} {cat_meta['label']}\n"
                f"Платил(а): {esc(name_of(names, draft['payer']))}\n"
                f"{share_line}\n"
                f"№ {expense_id}"
            )
            kb = InlineKeyboardMarkup(
                [[InlineKeyboardButton("↩️ Меню /jewish", callback_data="menu")]])
            await edit_message(query, text, kb)
            await query.answer("✅ Добавлено")
            return True
        return False


async def _cb_statement(query, ctx, st, chat_id: int, user_id: int, data: str, member, rates: dict, alert):
    if data.startswith("stmt:"):
        parts = data.split(":", 2)
        action = parts[1] if len(parts) > 1 else "view"
        arg = parts[2] if len(parts) > 2 else "all"
        ym = statement_mod.normalize_ym(arg)
        if ym == "":
            await alert("Некорректный месяц.")
            return
        slug = STATEMENT_ALL_SLUG if ym is None else ym
        if action == "view":
            text, kb = render_statement_screen(
                st, chat_id, user_id, rates, arg)
            await edit_message(query, text, kb)
            await query.answer()
            return
        if action == "send":
            try:
                report = statement_mod.build_statement(
                    st, chat_id, user_id, rates, ym=ym)
                body_text = statement_mod.render_statement(
                    report, html_mode=False)
                await _send_statement_text(
                    ctx, chat_id, body_text, slug, report["bank_title"],
                    report["period"]["label"])
                await query.answer("📄 Выписка отправлена в чат")
            except Exception:
                log.exception("statement send failed")
                await alert("Не получилось отправить выписку.")
            return
        if action == "csv":
            try:
                report = statement_mod.build_statement(
                    st, chat_id, user_id, rates, ym=ym)
                csv_bytes = statement_mod.statement_to_csv(report)
                from telegram import InputFile
                buf = io.BytesIO(csv_bytes)
                buf.name = STATEMENT_CSV_FILENAME.format(prefix=STATEMENT_FILENAME_PREFIX, slug=slug)
                await ctx.application.bot.send_document(
                    chat_id=chat_id,
                    document=InputFile(buf, filename=STATEMENT_CSV_FILENAME.format(prefix=STATEMENT_FILENAME_PREFIX, slug=slug)),
                    caption="📄 Выписка (CSV)")
                await query.answer("⬇️ CSV выписки отправлен в чат")
            except Exception:
                log.exception("statement csv failed")
                await alert("Не получилось отправить CSV выписки.")
            return
        await alert("Неизвестное действие выписки.")
        return


async def _cb_settle_menu(query, ctx, st, chat_id: int, user_id: int, data: str, member, rates: dict, alert):
    if data == "settle":
        text, kb = render_settle_debtors(st, chat_id, user_id, rates)
        await edit_message(query, text, kb)
        await query.answer()
        return


async def _cb_settle(query, ctx, st, chat_id: int, user_id: int, data: str, member, rates: dict, alert) -> bool:
    if data.startswith("set:"):
        state = get_state(st, chat_id, user_id) or {}
        draft = dict(state.get("draft") or {})
        rest = data[4:]
        if rest.startswith("debtor:"):
            raw_target = rest.split(":", 1)[1]
            if raw_target.startswith("personal:"):
                raw_target = raw_target.split(":", 1)[1]
            try:
                debtor_id = int(raw_target)
            except ValueError:
                await alert("Некорректный должник.")
                return True
            rows_out = st.outgoing_transfers(chat_id, debtor_id)
            if not rows_out:
                await alert("У этого участника нет долга.")
                return True
            draft["debtor"] = debtor_id
            draft["creditor"] = (
                int(rows_out[0]["to_id"]) if len(rows_out) == 1 else None)
            draft.pop("scope", None)
            draft.setdefault("payer", user_id)
            set_state(st, chat_id, user_id, {"step": STEP_SETTLE_DRAFT, "draft": draft})
            text, kb = render_settle_payers(st, chat_id, draft)
            await edit_message(query, text, kb)
            await query.answer()
            return True
        if rest.startswith("payer:"):
            draft["payer"] = int(rest.split(":", 1)[1])
            set_state(st, chat_id, user_id, {"step": STEP_SETTLE_DRAFT, "draft": draft})
            text, kb = render_settle_amount(st, chat_id, user_id, draft, rates)
            await edit_message(query, text, kb)
            await query.answer()
            return True
        if rest.startswith("creditor:"):
            raw_creditor = rest.split(":", 1)[1]
            debtor_id = draft.get("debtor")
            if raw_creditor == "all":
                draft.pop("creditor", None)
            else:
                try:
                    creditor_id = int(raw_creditor)
                except ValueError:
                    await alert("Некорректный получатель.")
                    return True
                if creditor_id == debtor_id:
                    await alert("Должник не может платить сам себе.")
                    return True
                row = next(
                    (t for t in st.outgoing_transfers(chat_id, int(debtor_id))
                     if int(t["to_id"]) == creditor_id),
                    None,
                )
                if not row:
                    await alert("Этому участнику ничего не должны.")
                    return True
                draft["creditor"] = creditor_id
            set_state(st, chat_id, user_id, {"step": STEP_SETTLE_DRAFT, "draft": draft})
            text, kb = render_settle_amount(st, chat_id, user_id, draft, rates)
            await edit_message(query, text, kb)
            await query.answer("Получатель выбран")
            return True
        if rest == "full":
            debt, creditor, limit = _settle_limits(st, chat_id, draft)
            if debt <= 0:
                await alert("Долга уже нет.")
                return True
            if draft.get("creditor") is not None and creditor is None:
                draft.pop("creditor", None)
                set_state(st, chat_id, user_id, {"step": STEP_SETTLE_DRAFT, "draft": draft})
                text, kb = render_settle_amount(st, chat_id, user_id, draft, rates)
                await edit_message(query, text, kb)
                await query.answer("Этому получателю уже ничего не должны — выбери другого.", show_alert=True)
                return True
            if limit <= 0:
                await alert("Этому получателю уже ничего не должны.")
                return True
            draft["amount_base"] = limit
            set_state(st, chat_id, user_id, {"step": STEP_SETTLE_DRAFT, "draft": draft})
            text, kb = render_settle_confirm(st, chat_id, user_id, draft, rates)
            await edit_message(query, text, kb)
            await query.answer()
            return True
        if rest == "custom":
            text = (
                "✏️ Напиши сумму одной строкой, например <code>45</code> или <code>45 $</code> "
                "(ответь реплаем на это сообщение)."
            )
            kb = InlineKeyboardMarkup(
                [[InlineKeyboardButton("❌ Отмена", callback_data="set:cancel")]])
            await edit_message(query, text, kb)
            set_state(st, chat_id, user_id, {
                "step": STEP_SETTLE_CUSTOM, "draft": draft,
                "prompt_message_id": query.message.message_id})
            await query.answer()
            return True
        if rest == "cancel":
            clear_state(st, chat_id, user_id)
            text, kb = render_main(st, chat_id, user_id, rates)
            await edit_message(query, text, kb)
            await query.answer("Отменено")
            return True
        if rest == "confirm":
            amount = draft.get("amount_base")
            if not amount or not draft.get("debtor") or not draft.get("payer"):
                await alert("Оплата устарела, начни заново.")
                return True
            creditor = draft.get("creditor")
            try:
                res = st.close_combined(
                    chat_id, draft["payer"], draft["debtor"],
                    int(amount), creditor=creditor)
            except ValueError as exc:
                await alert(str(exc))
                return True
            amount = int(res.get("amount_base") or amount)
            clear_state(st, chat_id, user_id)
            names = name_map(st, chat_id)
            currency = viewer_currency(st, chat_id, user_id)
            creditor_ids = sorted({int(p[0]) for p in res.get("parts") or []})
            target = ""
            if len(creditor_ids) == 1:
                target = f" перед {esc(name_of(names, creditor_ids[0]))}"
            elif len(creditor_ids) > 1:
                target = " перед кредиторами"
            text = (
                "✅ <b>Долг закрыт</b>\n\n"
                f"{esc(name_of(names, draft['payer']))} закрыл(а) долг "
                f"{esc(name_of(names, draft['debtor']))}{target} на "
                f"{fmt_in(int(amount), currency, rates)}.\n"
                f"Баланс {esc(name_of(names, draft['debtor']))}: "
                f"{fmt_signed_in(st.balances(chat_id).get(draft['debtor'], 0), currency, rates)}"
            )
            kb = InlineKeyboardMarkup(
                [[InlineKeyboardButton("↩️ Меню /jewish", callback_data="menu")]])
            await edit_message(query, text, kb)
            await query.answer("✅ Долг закрыт")
            return True
        return False


async def _cb_link_menu(query, ctx, st, chat_id: int, user_id: int, data: str, member, rates: dict, alert):
    if data == "link":
        text, kb = render_link_who(st, chat_id, user_id)
        await edit_message(query, text, kb)
        await query.answer()
        return


async def _cb_links(query, ctx, st, chat_id: int, user_id: int, data: str, member, rates: dict, alert) -> bool:
    if data.startswith("lnk:"):
        rest = data[4:]
        if rest.startswith("who:"):
            who_id = int(rest.split(":", 1)[1])
            text, kb = render_link_payer(st, chat_id, who_id)
            await edit_message(query, text, kb)
            await query.answer()
            return True
        if rest.startswith("payer:"):
            _, who_s, payer_s = rest.split(":")
            who_id, payer_id = int(who_s), int(payer_s)
            members = st.list_members(chat_id)
            ids = {m["user_id"] for m in members}
            if who_id in ids and payer_id in ids and who_id != payer_id:
                st.set_link(chat_id, who_id, payer_id)
                text, kb = render_link_who(st, chat_id, user_id)
                await edit_message(query, text, kb)
                await query.answer("✅ Привязка сохранена")
                return True
            await alert("Некорректный выбор.")
            return True
        if rest.startswith("off:"):
            who_id = int(rest.split(":", 1)[1])
            st.set_link(chat_id, who_id, None)
            text, kb = render_link_who(st, chat_id, user_id)
            await edit_message(query, text, kb)
            await query.answer("Привязка снята")
            return True
        return False


async def on_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.message:
        return
    chat_id = query.message.chat.id
    user = query.from_user
    user_id = user.id
    data = query.data or ""
    st = store(ctx)
    st.ensure_bank(chat_id, query.message.chat.title)
    rates = await get_rates(ctx)
    member = st.get_member(chat_id, user_id)

    def alert(text):
        return query.answer(text, show_alert=True)

    rec_action = data.split(":")[1] if data.startswith("rec:") and ":" in data else ""
    if data.startswith("rec:") and rec_action in ("add", "skip"):
        await _cb_recurring_notice(
            query, ctx, st, chat_id, user_id, data, member, rates, alert)
        return

    # Panels are personal: never let a click on someone else's panel
    # change it (or act as for them).
    my_panel = get_user_panel_id(st, chat_id, user_id)
    if query.message.message_id != my_panel:
        await alert("Это панель другого участника. Открой свою командой /jewish")
        return

    if data == "menu":
        await _cb_menu(query, ctx, st, chat_id, user_id, data, member, rates, alert)
        return

    if data == "join":
        await _cb_join(query, ctx, st, chat_id, user_id, data, member, rates, alert)
        return

    if data.startswith("view:"):
        await _cb_view(query, ctx, st, chat_id, user_id, data, member, rates, alert)
        return

    if data.startswith("cur:"):
        await _cb_currency(query, ctx, st, chat_id, user_id, data, member, rates, alert)
        return

    if data == "leave":
        await _cb_leave(query, ctx, st, chat_id, user_id, data, member, rates, alert)
        return

    if data == "leave:yes":
        await _cb_leave_yes(query, ctx, st, chat_id, user_id, data, member, rates, alert)
        return

    # Everything below requires membership.
    if not member:
        await alert("Ты не участник банка. Нажми «Вступить в общий банк».")
        text, kb = render_main(st, chat_id, user_id, rates)
        await edit_message(query, text, kb)
        return

    if data.startswith("rec:"):
        await _cb_recurring(query, ctx, st, chat_id, user_id, data, member, rates, alert)
        return

    if data.startswith("hist:"):
        await _cb_history(query, ctx, st, chat_id, user_id, data, member, rates, alert)
        return

    if data == "trash":
        await _cb_trash(query, ctx, st, chat_id, user_id, data, member, rates, alert)
        return

    if data.startswith("restore:"):
        await _cb_restore(query, ctx, st, chat_id, user_id, data, member, rates, alert)
        return

    if data.startswith("remind_style:"):
        await _cb_remind_style(query, ctx, st, chat_id, user_id, data, member, rates, alert)
        return

    if data == "remind":
        await _cb_remind(query, ctx, st, chat_id, user_id, data, member, rates, alert)
        return

    if data == "export":
        await _cb_export(query, ctx, st, chat_id, user_id, data, member, rates, alert)
        return

    if data == "settle_all":
        await _cb_settle_all(query, ctx, st, chat_id, user_id, data, member, rates, alert)
        return

    if data == "settle_all:yes":
        await _cb_settle_all_yes(query, ctx, st, chat_id, user_id, data, member, rates, alert)
        return

    if data.startswith("tpl:"):
        if await _cb_templates(query, ctx, st, chat_id, user_id, data, member, rates, alert):
            return

    if data.startswith("edit:"):
        if await _cb_edit(query, ctx, st, chat_id, user_id, data, member, rates, alert):
            return

    if data == "debt":
        await _cb_debt_menu(query, ctx, st, chat_id, user_id, data, member, rates, alert)
        return

    if data.startswith("debt:"):
        if await _cb_debt(query, ctx, st, chat_id, user_id, data, member, rates, alert):
            return

    if data.startswith("del:"):
        if await _cb_delete(query, ctx, st, chat_id, user_id, data, member, rates, alert):
            return

    if data == "add":
        await _cb_add(query, ctx, st, chat_id, user_id, data, member, rates, alert)
        return

    if data.startswith("exp:"):
        if await _cb_expense(query, ctx, st, chat_id, user_id, data, member, rates, alert):
            return

    if data.startswith("stmt:"):
        await _cb_statement(query, ctx, st, chat_id, user_id, data, member, rates, alert)
        return

    if data == "settle":
        await _cb_settle_menu(query, ctx, st, chat_id, user_id, data, member, rates, alert)
        return

    if data.startswith("set:"):
        if await _cb_settle(query, ctx, st, chat_id, user_id, data, member, rates, alert):
            return

    if data == "link":
        await _cb_link_menu(query, ctx, st, chat_id, user_id, data, member, rates, alert)
        return

    if data.startswith("lnk:"):
        if await _cb_links(query, ctx, st, chat_id, user_id, data, member, rates, alert):
            return

    await query.answer()


async def start_expense_prompt_from_query(query, ctx, chat_id, user_id):
    st = store(ctx)
    text, kb = expense_prompt()
    await edit_message(query, text, kb)
    set_state(st, chat_id, user_id, {
        "step": STEP_EXPENSE_INPUT, "prompt_message_id": query.message.message_id})


async def run_housekeeping(app, now=None, force: bool = False, force_digest: bool = False):
    """Idempotent background chores: purge old trash, recurring payments,
    weekly digest. Called after webhook updates, by /api/cron, and by the
    polling job queue when available."""
    bot_data = getattr(app, "bot_data", None)
    st = bot_data.get("store") if bot_data else None
    if not st:
        return {"skipped": True}
    ts = int(now if now is not None else time.time())
    if not force:
        last = st.get_meta(META_LAST_HOUSEKEEPING)
        try:
            if last and ts - int(last) < HOUSEKEEPING_MIN_INTERVAL_SECONDS:
                return {"skipped": True}
        except ValueError:
            pass
    st.set_meta(META_LAST_HOUSEKEEPING, str(ts))
    result = {"purged": 0, "recurring": 0, "digests": 0}
    rates = st.get_rates_any() or dict(FALLBACK_RATES)
    now_dt = datetime.fromtimestamp(ts)
    ym = current_ym(now_dt)
    for bank in st.all_banks():
        chat_id = bank["chat_id"]
        title = bank.get("title") or DEFAULT_BANK_TITLE
        try:
            style = st.get_reminder_style(chat_id)
            result["purged"] += int(st.purge_old_deleted(chat_id) or 0)
            for rec in st.list_recurring(chat_id):
                if rec.get("last_run_ym") == ym:
                    continue
                try:
                    day = int(rec.get("day_of_month") or 1)
                except (TypeError, ValueError):
                    day = 1
                if day > now_dt.day:
                    continue
                if not st.list_members(chat_id):
                    continue
                line = extras.recurring_line(
                    f"{chat_id}:{rec['id']}:{ym}", style=style).format(
                    title=esc(rec["title"]),
                    amount=format_money(int(rec["amount_minor"]), rec["currency"]))
                kb = InlineKeyboardMarkup([[
                    InlineKeyboardButton("✅ Добавить", callback_data=f"rec:add:{rec['id']}"),
                    InlineKeyboardButton("Пропустить", callback_data=f"rec:skip:{rec['id']}"),
                ]])
                try:
                    await app.bot.send_message(
                        chat_id=chat_id, text=line, reply_markup=kb, parse_mode="HTML")
                    st.set_recurring_last_run(rec["id"], ym)
                    result["recurring"] += 1
                except Exception:
                    log.exception("recurring reminder failed for chat %s", chat_id)

            key = f"{META_DIGEST_PREFIX}{chat_id}"
            last_digest = st.get_meta(key)
            if not last_digest:
                st.set_meta(key, str(ts))
            else:
                try:
                    due = force_digest or ts - int(last_digest) >= WEEK_SECONDS
                except ValueError:
                    due = True
                if due:
                    members = st.list_members(chat_id)
                    if len(members) >= 2:
                        outgoing = _outgoing_totals(st, chat_id)
                        debtors = [(m, outgoing[int(m["user_id"])])
                                   for m in members
                                   if outgoing.get(int(m["user_id"]), 0) > 0]
                        week = st.expenses_since(chat_id, ts - WEEK_SECONDS)
                        week_total = sum(int(r["amount_base"]) for r in week)
                        if debtors or week_total:
                            digest_seed = f"{chat_id}:{ym}:{ts // SECONDS_PER_DAY}"
                            lines = [extras.digest_head(
                                digest_seed, style=style).format(bank=esc(title))]
                            if week_total:
                                lines.append(
                                    f"💸 За неделю потрачено: <b>{format_money(week_total, DEFAULT_CURRENCY)}</b>")
                            if debtors:
                                lines.append("")
                                if style == "rofl":
                                    lines.append("💀 Должники:")
                                elif style == "soprano":
                                    lines.append("🕴 Должники перед семьёй:")
                                else:
                                    lines.append("Долги:")
                                for m, debt in debtors:
                                    code = m.get("currency") or DEFAULT_CURRENCY
                                    total = fmt_in(debt, code, rates)
                                    lines.append(f"• {esc(member_label(m))} — <b>{total}</b>")
                            else:
                                lines.append(extras.digest_clear_line(
                                    digest_seed, style=style))
                            await app.bot.send_message(
                                chat_id=chat_id, text="\n".join(lines), parse_mode="HTML")
                            result["digests"] += 1
                        st.set_meta(key, str(ts))
        except Exception:
            log.exception("housekeeping failed for chat %s", chat_id)
    return result


async def housekeeping_job(ctx: ContextTypes.DEFAULT_TYPE):
    try:
        await run_housekeeping(ctx.application, force=True)
    except Exception:
        log.exception("housekeeping job failed")


async def on_error(update, ctx):
    log.exception("update failed", exc_info=ctx.error)


async def post_init(app: Application):
    set_bot_username(app.bot.username)
    await app.bot.set_my_commands([
        BotCommand("jewish", "Панель общего банка"),
        BotCommand("add", "Добавить трату: /add Продукты 120 GEL"),
        BotCommand("balance", "Балансы участников"),
        BotCommand("stats", "Итоги месяца"),
        BotCommand("statement", "Выписка: кто что платил и кто кому платит"),
        BotCommand("join", "Вступить в общий банк"),
        BotCommand("help", "Как пользоваться"),
    ])
    try:
        jq = app.job_queue
        if jq is not None:
            jq.run_repeating(housekeeping_job, interval=HOUSEKEEPING_POLL_INTERVAL_SECONDS,
                            first=HOUSEKEEPING_FIRST_DELAY_SECONDS)
    except Exception:
        pass  # job-queue extra not installed (Vercel cron / webhook hooks handle it)


def get_token() -> str:
    return os.environ.get("TELEGRAM_BOT_TOKEN") or os.environ.get("BOT_TOKEN") or ""


def make_store() -> Store:
    try:
        max_members = int(os.environ.get("MAX_MEMBERS", str(DEFAULT_MAX_MEMBERS)))
    except ValueError:
        max_members = DEFAULT_MAX_MEMBERS
    database_url = os.environ.get("DATABASE_URL")
    if database_url:
        return Store(max_members=max_members, database_url=database_url)
    return Store(os.environ.get("DB_PATH", DEFAULT_DB_PATH), max_members=max_members)


def build_application(app_store: Store) -> Application:
    token = get_token()
    if not token:
        raise SystemExit(
            "Нет TELEGRAM_BOT_TOKEN. Создай бота у @BotFather и укажи токен "
            "в .env (см. .env.example) или в переменной окружения.")
    app = (
        Application.builder()
        .token(token)
        .post_init(post_init)
        .build()
    )
    app.bot_data["store"] = app_store
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("jewish", cmd_jewish))
    app.add_handler(CommandHandler("add", cmd_add))
    app.add_handler(CommandHandler("balance", cmd_balance))
    app.add_handler(CommandHandler("stats", cmd_stats))
    app.add_handler(CommandHandler("statement", cmd_statement))
    app.add_handler(CommandHandler("join", cmd_join))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.PHOTO, on_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_error_handler(on_error)
    return app


def main():
    load_env()
    if not get_token():
        raise SystemExit(
            "Нет TELEGRAM_BOT_TOKEN. Создай бота у @BotFather и укажи токен "
            "в .env (см. .env.example) или в переменной окружения.")
    app_store = make_store()
    app = build_application(app_store)
    where = "postgres" if os.environ.get("DATABASE_URL") else os.environ.get("DB_PATH", DEFAULT_DB_PATH)
    log.info("jewish bot starting (polling, db=%s)", where)
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
