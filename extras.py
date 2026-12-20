"""Shared content helpers: categories, CSV export, reminder lines.

Reminder texts are intentionally short and dry: a bit of humour, no cringe,
no slang overload. They are picked deterministically from small lists so the
same day / recipient doesn't get a different line on every retry.
"""

from __future__ import annotations

import csv
import io
import zlib
from datetime import datetime

CATEGORIES = {
    "food": {"label": "Еда", "emoji": "🍽"},
    "groceries": {"label": "Продукты", "emoji": "🛒"},
    "transport": {"label": "Транспорт", "emoji": "🚕"},
    "home": {"label": "Жильё", "emoji": "🏠"},
    "fun": {"label": "Развлечения", "emoji": "🎬"},
    "health": {"label": "Здоровье", "emoji": "💊"},
    "bills": {"label": "Счета", "emoji": "🧾"},
    "other": {"label": "Другое", "emoji": "📦"},
}


def category_meta(code) -> dict:
    return CATEGORIES.get(code) or CATEGORIES["other"]


def normalize_category(code) -> str:
    code = str(code or "").strip().lower()
    return code if code in CATEGORIES else "other"


def guess_category(title: str) -> str:
    s = str(title or "").lower()
    checks = [
        ("groceries", r"(продукт|еда|маркет|супер|магаз|grocery|food)"),
        ("transport", r"(такси|taxi|uber|bolt|поезд|метро|транспорт|бензин|заправ|билет)"),
        ("food", r"(кафе|рестор|ужин|обед|завтрак|кофе|пицц|бар|dinner|lunch|breakfast)"),
        ("home", r"(жиль|аренд|квартир|дом|отель|rent|airbnb)"),
        ("fun", r"(развлеч|кино|игр|концерт|театр|спорт|зал|фитнес|музей)"),
        ("health", r"(аптек|лекар|врач|клиник|здоров|больниц)"),
        ("bills", r"(счет|счёт|коммун|интернет|связь|электр|вода|газ|подписк)"),
    ]
    import re

    for code, pat in checks:
        if re.search(pat, s):
            return code
    return "other"


def _pick(lines, seed) -> str:
    idx = zlib.crc32(str(seed).encode("utf-8")) % len(lines)
    return lines[idx]


NUDGE_LINES = [
    "{name}, за тобой {total}. Бот не торопит — просто ведёт учёт и всё помнит.",
    "Напоминание из общего банка: {name}, твой долг — {total}. Без паники, просто к сведению.",
    "{name}, в банке числится {total}. Друзья делают вид, что забыли, а бот — нет.",
    "Небольшой апдейт: {name}, у тебя долг {total}. Закрыть можно в пару тапов в Mini App.",
    "{name}, долг всё ещё с нами: {total}. Хороший повод нажать пару кнопок.",
    "Банк на связи: {name}, за тобой {total}. Всё под контролем — просто напоминаем.",
]

REMIND_ALL_LINES = [
    "🔔 Долги под присмотром: {lines}. Без давления — просто чтобы все помнили.",
    "🔔 Сводка по долгам: {lines}. Mini App рядом, если что.",
    "Дружеское напоминание: {lines}. Никто не спешит, но бот ведёт учёт.",
]

DIGEST_HEADS = [
    "📊 Недельная сводка по банку «{bank}»:",
    "📊 Как прошла неделя в банке «{bank}»:",
    "📊 Коротко по итогам недели · «{bank}»:",
]

DIGEST_ZERO_LINES = [
    "📊 В банке «{bank}» всё в нуле. Редкое зрелище — можно спокойно тратить дальше.",
    "📊 Сводка по банку «{bank}»: все в нуле. Идеальный баланс, так держать.",
    "📊 «{bank}»: долгов нет, все свободны. Хорошая неделя.",
]

RECURRING_LINES = [
    "🔁 Пора записать «{title}» — {amount}. Добавить в общий банк?",
    "🔁 Календарь напоминает: «{title}» ({amount}). Записать в историю?",
    "🔁 Регулярный платёж «{title}» — {amount}. Добавляем?",
]


def nudge_line(seed) -> str:
    return _pick(NUDGE_LINES, seed)


def remind_all_line(seed) -> str:
    return _pick(REMIND_ALL_LINES, seed)


def digest_head(seed) -> str:
    return _pick(DIGEST_HEADS, seed)


def digest_zero_line(seed) -> str:
    return _pick(DIGEST_ZERO_LINES, seed)


def recurring_line(seed) -> str:
    return _pick(RECURRING_LINES, seed)


def history_to_csv(entries, member_names) -> bytes:
    """UTF-8 BOM CSV (semicolon-delimited, Excel-friendly)."""
    out = io.StringIO()
    w = csv.writer(out, delimiter=";", lineterminator="\r\n")
    w.writerow([
        "ID", "Дата", "Тип", "Название", "Категория", "Плательщик",
        "Должник", "Сумма", "Валюта", "Сумма USD", "Кто добавил",
    ])
    kind_ru = {"expense": "Трата", "settlement": "Закрытие долга", "debt": "Долг"}
    for r in entries:
        when = datetime.fromtimestamp(r.get("created_at") or 0).strftime("%d.%m.%Y %H:%M")
        minor = r.get("amount_minor") or 0
        code = r.get("currency") or "USD"
        amount = f"{minor / 100:.2f}".replace(".", ",")
        base = f"{(r.get('amount_base') or 0) / 100:.2f}".replace(".", ",")
        w.writerow([
            r.get("id"),
            when,
            kind_ru.get(r.get("kind"), r.get("kind")),
            r.get("title") or "",
            category_meta(r.get("category")).get("label") if r.get("kind") == "expense" else "",
            member_names.get(r.get("payer"), r.get("payer") or ""),
            member_names.get(r.get("debtor"), r.get("debtor") or "") if r.get("debtor") else "",
            amount,
            code,
            base,
            member_names.get(r.get("added_by"), r.get("added_by") or ""),
        ])
    return ("\ufeff" + out.getvalue()).encode("utf-8")
