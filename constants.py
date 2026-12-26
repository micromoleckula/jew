"""Shared constants for the Jewish shared-expense bot.

Keep magic numbers, repeated literals and shared defaults here so every module
(bot, API, storage, statement, frontend-facing payloads) uses one source of
truth.
"""

from __future__ import annotations

APP_NAME = "jewish-bot"
DEFAULT_BANK_TITLE = "Общий банк"
DEFAULT_CURRENCY = "USD"
DEFAULT_DEBT_TITLE = "Долг"
DEFAULT_SETTLEMENT_TITLE = "Закрытие долга"
DEFAULT_CATEGORY = "other"
DEFAULT_REMINDER_STYLE = "default"
DEFAULT_DB_PATH = "jewish.db"
DEFAULT_MAX_MEMBERS = 5

# Entry kinds and settlement scopes.
KIND_EXPENSE = "expense"
KIND_DEBT = "debt"
KIND_SETTLEMENT = "settlement"
KINDS = (KIND_EXPENSE, KIND_DEBT, KIND_SETTLEMENT)

SCOPE_COMBINED = "combined"
SCOPE_SHARED = "shared"
SCOPE_PERSONAL = "personal"
SCOPES = (SCOPE_COMBINED, SCOPE_SHARED, SCOPE_PERSONAL)
STORED_SCOPES = (None, SCOPE_SHARED, SCOPE_PERSONAL)

# Split modes for expenses.
SPLIT_EQUAL = "equal"
SPLIT_PARTICIPANTS = "participants"
SPLIT_WEIGHTS = "weights"
SPLIT_EXACT = "exact"
SPLIT_MODES = (SPLIT_EQUAL, SPLIT_PARTICIPANTS, SPLIT_WEIGHTS, SPLIT_EXACT)

REMINDER_STYLES = ("default", "rofl", "soprano")

# Input limits.
MAX_TITLE_LENGTH = 120
MAX_NOTE_LENGTH = 500
MAX_RECURRING_TITLE_LENGTH = 80
MAX_SEARCH_LENGTH = 80
MAX_NAME_LENGTH = 60
MAX_SHORT_TEXT_DEFAULT = 18
MAX_RECEIPT_DATA_URL_LENGTH = 2_000_000
MAX_RECEIPT_RAW_BYTES = 1_500_000
RECEIPT_IMAGE_PREFIXES = (
    "data:image/jpeg;base64,",
    "data:image/png;base64,",
    "data:image/webp;base64,",
    "data:image/gif;base64,",
)

# Pagination / UI limits.
HISTORY_PAGE_SIZE = 8
HISTORY_STATE_LIMIT = 20
DEFAULT_HISTORY_LIMIT = 50
MAX_HISTORY_PAGE_LIMIT = 200
TEMPLATES_LIMIT = 20
STATS_TOP_PAYERS = 5
STATEMENT_MONTH_BUTTONS = 4
MAX_STATEMENT_MESSAGE_LENGTH = 4000
STATEMENT_PREVIEW_LENGTH = 3000
STATEMENT_PREVIEW_DEFAULT_LENGTH = 3200

# Time-related values (seconds).
SECONDS_PER_MINUTE = 60
SECONDS_PER_HOUR = 3600
SECONDS_PER_DAY = 86400
DRAFT_TTL_SECONDS = 10 * SECONDS_PER_MINUTE
TRASH_RESTORE_WINDOW_SECONDS = 24 * SECONDS_PER_HOUR
TRASH_VISIBLE_SECONDS = 24 * SECONDS_PER_HOUR
TRASH_PURGE_AFTER_SECONDS = 7 * SECONDS_PER_DAY
RATES_CACHE_TTL_SECONDS = 30 * SECONDS_PER_MINUTE
RATES_MAX_AGE_SECONDS = 3 * SECONDS_PER_DAY
RATES_FUTURE_TOLERANCE_SECONDS = 2 * SECONDS_PER_DAY
HOUSEKEEPING_MIN_INTERVAL_SECONDS = 300
HOUSEKEEPING_POLL_INTERVAL_SECONDS = 6 * SECONDS_PER_HOUR
HOUSEKEEPING_FIRST_DELAY_SECONDS = 300
WEEK_SECONDS = 7 * SECONDS_PER_DAY
MAX_INIT_DATA_AGE_SECONDS = 24 * SECONDS_PER_HOUR
HTTP_TIMEOUT_SECONDS = 5.0
# Covers a receipt data-URL (MAX_RECEIPT_DATA_URL_LENGTH) plus JSON overhead.
MAX_REQUEST_BODY_BYTES = 3 * 1024 * 1024

# FSM state steps (stored in bot_drafts).
STATE_KIND_FSM = "fsm"
STATE_PANEL_PREFIX = "panel:"
STEP_EXPENSE_INPUT = "expense_input"
STEP_EXPENSE_SHARES = "expense_shares"
STEP_EXPENSE_DRAFT = "expense_draft"
STEP_EDIT_TITLE = "edit_title"
STEP_EDIT_NOTE = "edit_note"
STEP_EDIT_AMOUNT = "edit_amount"
STEP_RECURRING_TITLE = "recurring_title"
STEP_RECURRING_AMOUNT = "recurring_amount"
STEP_RECURRING_DAY = "recurring_day"
STEP_RECURRING_CONFIRM = "recurring_confirm"
STEP_SETTLE_CUSTOM = "settle_custom"
STEP_SETTLE_DRAFT = "settle_draft"
STEP_DEBT_AMOUNT = "debt_amount"
STEP_RECEIPT_PHOTO = "receipt_photo"

# Meta keys.
META_LAST_HOUSEKEEPING = "last_housekeeping"
META_DIGEST_PREFIX = "digest:"
META_REMINDER_STYLE_PREFIX = "reminder_style:"

# Web / API constants.
CONTENT_TYPE_JSON = "application/json"
CONTENT_TYPE_TEXT = "text/plain; charset=utf-8"
CONTENT_TYPE_CSV = "text/csv; charset=utf-8"
CONTENT_TYPE_HTML = "text/html; charset=utf-8"
HISTORY_CSV_FILENAME = "bank-history.csv"
STATEMENT_FILENAME_PREFIX = "statement"
STATEMENT_ALL_SLUG = "all"
STATEMENT_TXT_FILENAME = "{prefix}-{slug}.txt"
STATEMENT_CSV_FILENAME = "{prefix}-{slug}.csv"
API_RATES_UNAVAILABLE = "rates unavailable"

# POST route -> api_actions.do_action action name (shared by app.py and webserver.py).
ACTION_ROUTES = {
    "/api/join": "join",
    "/api/expense": "expense",
    "/api/settle": "settle",
    "/api/debt": "debt",
    "/api/update": "update",
    "/api/delete": "delete",
    "/api/restore": "restore",
    "/api/settle_all": "settle_all",
    "/api/statement_send": "statement_send",
    "/api/remind": "remind",
    "/api/reminder_style": "reminder_style",
    "/api/receipt": "receipt",
    "/api/template/add": "template_add",
    "/api/template/delete": "template_delete",
    "/api/recurring/add": "recurring_add",
    "/api/recurring/delete": "recurring_delete",
    "/api/link": "link",
    "/api/currency": "currency",
    "/api/leave": "leave",
}
