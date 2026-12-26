"""Environment and deployment helpers shared by entrypoints."""

from __future__ import annotations

import os

_PRODUCTION_APP_ENVS = ("prod", "production")


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def webhook_secret() -> str:
    return (env("TELEGRAM_WEBHOOK_SECRET") or env("WEBHOOK_SECRET")).strip()


def cron_secret() -> str:
    return env("CRON_SECRET").strip()


def webapp_base_url() -> str:
    """Configured public Mini App base URL (no trailing slash), if any."""
    return (env("WEBAPP_URL") or env("APP_URL")).strip().rstrip("/")


def is_production() -> bool:
    """True on Vercel or when APP_ENV explicitly marks a production deploy."""
    if env("VERCEL"):
        return True
    return env("APP_ENV").strip().lower() in _PRODUCTION_APP_ENVS


def dev_auth_allowed() -> bool:
    """X-Dev-User-Id bypass is only allowed outside production."""
    return not is_production()
