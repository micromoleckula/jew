CREATE TABLE IF NOT EXISTS banks (
    chat_id BIGINT PRIMARY KEY,
    title TEXT,
    panel_message_id BIGINT,
    access_code_hash TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE banks ADD COLUMN IF NOT EXISTS access_code_hash TEXT;
CREATE TABLE IF NOT EXISTS members (
    chat_id BIGINT NOT NULL,
    user_id BIGINT NOT NULL,
    username TEXT,
    display_name TEXT,
    currency TEXT NOT NULL DEFAULT 'USD',
    link_payer BIGINT,
    joined_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (chat_id, user_id)
);
CREATE TABLE IF NOT EXISTS expenses (
    id BIGSERIAL PRIMARY KEY,
    chat_id BIGINT NOT NULL,
    kind TEXT NOT NULL,
    title TEXT,
    payer BIGINT,
    added_by BIGINT,
    debtor BIGINT,
    amount_minor BIGINT,
    currency TEXT,
    amount_base BIGINT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS shares (
    expense_id BIGINT NOT NULL,
    chat_id BIGINT NOT NULL,
    debtor BIGINT NOT NULL,
    cents BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS settlement_allocations (
    expense_id BIGINT NOT NULL,
    chat_id BIGINT NOT NULL,
    creditor BIGINT NOT NULL,
    cents BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS rates_cache (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    rates_json TEXT,
    fetched_at TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS bot_drafts (
    chat_id BIGINT NOT NULL,
    user_id BIGINT NOT NULL,
    kind TEXT NOT NULL,
    payload JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (chat_id, user_id, kind)
);
