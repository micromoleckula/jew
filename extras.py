"""Shared content helpers: categories, CSV export, reminder lines.

Reminders come in three styles:
- "default" — short, friendly, a bit of dry humour;
- "rofl" (рофлан-едишн) — loud profanity, absurd collector vibes and
  shameless nagging, opt-in per bank;
- "soprano" (сопрано-едишн) — mafia-family parody in New Jersey style.

Lines are picked deterministically from small lists so the same day /
recipient doesn't get a different line on every retry.
"""

from __future__ import annotations

import csv
import html
import io
import re
import zlib
from datetime import datetime

from constants import (
    DEFAULT_CATEGORY,
    DEFAULT_CURRENCY,
    DEFAULT_REMINDER_STYLE,
    KIND_DEBT,
    KIND_EXPENSE,
    KIND_SETTLEMENT,
    REMINDER_STYLES,
)

# Spreadsheet apps evaluate cells starting with these characters as formulas.
CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
KIND_LABELS_RU = {
    KIND_EXPENSE: "Трата",
    KIND_SETTLEMENT: "Закрытие долга",
    KIND_DEBT: "Долг",
}


def csv_cell(value):
    """Neutralise CSV formula injection while keeping strings readable."""
    if isinstance(value, str) and value.startswith(CSV_FORMULA_PREFIXES):
        return "'" + value
    return value


def escape_for_telegram(text) -> str:
    """Escape user text for Telegram HTML parse_mode."""
    return html.escape(str(text or ""), quote=False)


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

REMINDER_STYLE_ALIASES = {
    "default": ("default",),
    "rofl": (
        "rofl", "рофл", "рофлан", "рофлан-едишн", "рофлан едишн",
        "рофлан-эдишн", "рофлан эдишн", "roflan", "rofl-edition",
    ),
    "soprano": (
        "soprano", "сопрано", "сопрано-едишн", "сопрано едишн",
        "сопрано-эдишн", "сопрано эдишн", "sopranos", "soprano-edition",
    ),
}
ALL_REMINDER_STYLE_VALUES = {
    alias
    for aliases in REMINDER_STYLE_ALIASES.values()
    for alias in aliases
}
STYLE_LABELS = {
    "default": "Обычные",
    "rofl": "Рофлан-едишн",
    "soprano": "Сопрано-едишн",
}
STYLE_EMOJI = {
    "default": "🙂",
    "rofl": "🤬",
    "soprano": "🕴",
}


def style_label(style) -> str:
    """Emoji + human label for a reminder style (default-safe)."""
    style = normalize_reminder_style(style)
    return f"{STYLE_EMOJI[style]} {STYLE_LABELS[style]}"


def category_meta(code) -> dict:
    return CATEGORIES.get(code) or CATEGORIES[DEFAULT_CATEGORY]


def normalize_category(code) -> str:
    code = str(code or "").strip().lower()
    return code if code in CATEGORIES else DEFAULT_CATEGORY


def guess_category(title: str) -> str:
    s = str(title or "").lower()
    # Negative lookbehind keeps stems anchored at a word start: "рядом"
    # must not trigger "дом" (home), "барабан" must not trigger "бар" (fun).
    checks = [
        ("groceries", r"(?<![а-яёa-z])(продукт|еда|маркет|супер|магаз|grocery|food)"),
        ("transport", r"(?<![а-яёa-z])(такси|taxi|uber|bolt|поезд|метро|транспорт|бензин|заправ|билет)"),
        ("food", r"(?<![а-яёa-z])(кафе|рестор|ужин|обед|завтрак|кофе|пицц|бар(?![а-яёa-z])|dinner|lunch|breakfast)"),
        ("home", r"(?<![а-яёa-z])(жиль|аренд|квартир|дом|отель|rent|airbnb)"),
        ("fun", r"(?<![а-яёa-z])(развлеч|кино|игр|концерт|театр|спорт|зал|фитнес|музей)"),
        ("health", r"(?<![а-яёa-z])(аптек|лекар|врач|клиник|здоров|больниц)"),
        ("bills", r"(?<![а-яёa-z])(счет|счёт|коммун|интернет|связь|электр|вода|газ|подписк)"),
    ]
    for code, pat in checks:
        if re.search(pat, s):
            return code
    return DEFAULT_CATEGORY


def _pick(lines, seed) -> str:
    idx = zlib.crc32(str(seed).encode("utf-8")) % len(lines)
    return lines[idx]


def is_valid_reminder_style(value) -> bool:
    return str(value or "").strip().lower() in ALL_REMINDER_STYLE_VALUES


def normalize_reminder_style(value) -> str:
    v = str(value or "").strip().lower()
    if v in REMINDER_STYLE_ALIASES["rofl"]:
        return "rofl"
    if v in REMINDER_STYLE_ALIASES["soprano"]:
        return "soprano"
    return DEFAULT_REMINDER_STYLE


# --------------------------------------------------------------- default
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

DIGEST_CLEAR_LINES = [
    "Долгов нет — все в расчёте 🎉",
    "Долгов нет — красота, а не банк 🎉",
    "Все в нуле — можно выдохнуть 🎉",
]

RECURRING_LINES = [
    "🔁 Пора записать «{title}» — {amount}. Добавить в общий банк?",
    "🔁 Календарь напоминает: «{title}» ({amount}). Записать в историю?",
    "🔁 Регулярный платёж «{title}» — {amount}. Добавляем?",
]

# ------------------------------------------------------ rofl edition 🤬
# Profanity, absurd collector fantasies and zero shame. Opt-in per bank.
NUDGE_ROFL_LINES = [
    "Э, {name}, ты че, самый умный? {total} висит, а ты молчишь как рыба об лёд. Закинь бабки, не выёбывайся.",
    "💀 {name}, за тобой {total}. Коллектор Валера уже надел треники и выехал. Можешь опередить — нажми кнопку.",
    "Слышь, {name}, {total} — это не «потерялось», это ты забил хуй. Закрой долг, и мы забудем, что ты нас расстроил.",
    "{name}, твой долг {total} уже оброс мхом, как дед в бане. Хватит, блядь, дай ему умереть спокойно.",
    "Добрый день, {name}. Это опять банк, блядь. Ты должен {total}. Не заставляй нас писать твоей маме.",
    "{name}, {total} — это хуйня, а не долг, но он всё ещё висит. Закрой его, и станешь легендой района.",
    "Внимание, {name}: {total}. Мы, конечно, не коллекторы, но уже скачали шаблон письма «Как вернуть бабки».",
    "Алло, {name}, приём. {total} на балансе, а совести — ноль. Коллекторская служба банка в недоумении.",
    "{name}, твой долг {total} громче, чем перфоратор соседа в 7 утра. Заткни его деньгами, что ли.",
    "Хули ты молчишь, {name}? {total} ждёт. Мы уже поставили твоё фото на доску «Почётный должник».",
    "{name}, {total}. Не заставляй нас звонить в 6 утра и дышать в трубку — мы и так устали, блядь.",
    "Опа, {name}, {total}! Мы тут посчитали: это примерно 40 шаурмы. Верни — и мы простим тебе все прошлые мемы.",
    "{name}, {total} само не рассосётся, это тебе не прыщик. Заплати, блядь, и спи спокойно.",
    "Гражданин {name}, ваша задолженность {total} превысила все разумные пределы. Коллектор Борис уже точит лыжи.",
    "{name}, верни {total}, а то расскажем чату, как ты в прошлый раз «забыл» скинуться на такси. Позор, блядь.",
    "Кхм, {name}. {total}. Мы не угрожаем, но наш голубь с письмом уже вылетел. Он, сука, очень настойчивый.",
]

REMIND_ALL_ROFL_LINES = [
    "💀 Внимание, должники: {lines}. Коллекторское отделение банка вышло на охоту.",
    "Сводка по неплательщикам, блядь: {lines}. Время идёт, проценты в виде общественного осуждения капают.",
    "Так, {lines}. Люди добрые (и не очень) ждут свои бабки. Не заставляйте нас включать режим «рофлан-едишн».",
    "🔔 Банк передаёт пламенный привет: {lines}. Долг — как рыбный запах: сам не исчезнет, блядь.",
]

DIGEST_HEADS_ROFL = [
    "💀 Недельная сводка по банку «{bank}». Внимание, коллекторский отдел вышел на связь:",
    "📊 Что происходило в «{bank}» за неделю (спойлер: опять кто-то забил на долги):",
    "🤬 Сводка из «{bank}». Сядьте удобно, это будет больно, но полезно:",
    "📊 Итоги недели · «{bank}». Должники, внимание, остальные могут ржать:",
]

DIGEST_CLEAR_ROFL_LINES = [
    "Долгов нет, блядь! Все чистенькие… пока что. Коллектор Валера разочарованно уходит в закат.",
    "Долгов ноль. Даже коллекторам скучно, но они вами гордятся.",
    "Чисто! Никто никому не должен. Пиздец, как приятно.",
    "Все в расчёте. Коллекторская служба временно распущена на шашлыки.",
]

RECURRING_ROFL_LINES = [
    "🔁 Эй, спишь? «{title}» ({amount}) само себя не запишет. Жми «Добавить», ну.",
    "🔁 Календарь орёт благим матом: «{title}» — {amount}. Записываем или ты опять забил хуй?",
    "🔁 Напоминание из серии «деньги ушли, а ты не заметил»: «{title}» на {amount}. Добавлять будем?",
    "🔁 «{title}» ({amount}) уже подготовило счёт, а ты всё ещё нет. Нажми кнопку, не позорься.",
]

# ------------------------------------------------------ soprano edition 🕴
# Mafia-family parody: the Don, consigliere, New Jersey, espresso and
# "an offer you can't refuse" — pressure with Italian-American style.
NUDGE_SOPRANO_LINES = [
    "Слышь, {name}. {total}. Ты не в Нью-Джерси на пляже, это семейное дело. Занеси бабки до вечера — и разойдёмся как братья.",
    "🕴 {name}, семья напоминает: {total}. Дон не любит повторять дважды, а Тони тем более. Закрой долг, и никаких стрелок.",
    "{name}, {total}. Мы тут все свои, но крыша тоже кушать хочет. Не заставляй Сильвио звонить и напевать свою песню в трубку.",
    "Слушай, {name}, {total} — это не предложение, от которого можно отказаться. Это предложение, от которого лучше не отказываться. Кнопка внизу.",
    "{name}, за тобой {total}. Паули уже зарядил… кофемашину. Не доводи до разборки в баре «Сатриале».",
    "Дон {name}, у семьи к тебе вопросик: {total}. Верни по-тихому — и все будут делать вид, что ничего не было.",
    "{name}, {total}. Тони бы сказал: «Это бизнес, ничего личного». Но потом бы добавил: «Заплати, блядь, или я расскажу Кармеле».",
    "Уважаемый {name}, ваша задолженность {total} заинтересовала консильери. Он советует заплатить и не тревожить доктора Мелфи.",
    "{name}, {total}. Мы не угрожаем, мы по-семейному просим. Просто если не заплатишь, семья перестанет звать тебя на воскресную пасту.",
    "Капо на связи: {name}, за тобой {total}. В Нью-Джерси такие вопросы решаются за чашкой эспрессо. У тебя есть ровно одна кнопка.",
    "{name}, {total} висит, как тело в багажнике. Шутка. Почти. Заплати, и мы сделаем вид, что верим в твою честность.",
    "{name}, {total}. Хочешь остаться в семье на хорошем счету? Тогда не заставляй нас устраивать «разговор по душам» на стройке.",
]

REMIND_ALL_SOPRANO_LINES = [
    "🕴 Семья собралась на совет: {lines}. Дон не в восторге, но пока улыбается.",
    "Внимание, должники: {lines}. Это не разборка, пока это просто вежливое напоминание от семьи.",
    "Коза Ностра на минималках: {lines}. Заплатите по-хорошему — и все поедут есть пасту.",
    "🔔 Кто-то из семьи опять забыл занести бабки: {lines}. Консильери уже готовит папку.",
]

DIGEST_HEADS_SOPRANO = [
    "🕴 Сводка семьи по банку «{bank}». Садитесь поближе, разговор будет коротким:",
    "📊 Что творилось в «{bank}» за неделю. Тони бы назвал это «бизнесом», но мы-то знаем:",
    "🍝 Итоги недели · «{bank}». Должники, улыбайтесь — это пока просьба:",
    "📊 Недельный отчёт из «{bank}». Не Нью-Джерси, но интриг хватает:",
]

DIGEST_CLEAR_SOPRANO_LINES = [
    "Долгов нет — семья в вас верит. Пока что.",
    "Все в нуле. Дон доволен, а это дорогого стоит.",
    "Чисто, как в кабинете доктора Мелфи. Только без снов про уток.",
    "Долгов ноль. Консильери выдыхает и открывает бутылку красного.",
]

RECURRING_SOPRANO_LINES = [
    "🕴 Семья напоминает: «{title}» — {amount}. Записываем или будем вызывать на разговор?",
    "🔁 «{title}» ({amount}) ждёт своей участи в бухгалтерии семьи. Нажми «Добавить».",
    "🔁 Дело есть: «{title}» на {amount}. Не заставляй консильери напоминать дважды.",
    "🔁 Календарь дона: «{title}» — {amount}. По-хорошему или как?",
]


def _pick_style(default_pool, rofl_pool, soprano_pool, seed,
                style=DEFAULT_REMINDER_STYLE) -> str:
    style = normalize_reminder_style(style)
    if style == "rofl":
        pool = rofl_pool
    elif style == "soprano":
        pool = soprano_pool
    else:
        pool = default_pool
    return _pick(pool, seed)


def nudge_line(seed, style=DEFAULT_REMINDER_STYLE) -> str:
    return _pick_style(NUDGE_LINES, NUDGE_ROFL_LINES, NUDGE_SOPRANO_LINES, seed, style)


def remind_all_line(seed, style=DEFAULT_REMINDER_STYLE) -> str:
    return _pick_style(REMIND_ALL_LINES, REMIND_ALL_ROFL_LINES,
                       REMIND_ALL_SOPRANO_LINES, seed, style)


def digest_head(seed, style=DEFAULT_REMINDER_STYLE) -> str:
    return _pick_style(DIGEST_HEADS, DIGEST_HEADS_ROFL, DIGEST_HEADS_SOPRANO,
                       seed, style)


def digest_zero_line(seed, style=DEFAULT_REMINDER_STYLE) -> str:
    return _pick_style(DIGEST_ZERO_LINES, DIGEST_CLEAR_ROFL_LINES,
                       DIGEST_CLEAR_SOPRANO_LINES, seed, style)


def digest_clear_line(seed, style=DEFAULT_REMINDER_STYLE) -> str:
    return _pick_style(DIGEST_CLEAR_LINES, DIGEST_CLEAR_ROFL_LINES,
                       DIGEST_CLEAR_SOPRANO_LINES, seed, style)


def recurring_line(seed, style=DEFAULT_REMINDER_STYLE) -> str:
    return _pick_style(RECURRING_LINES, RECURRING_ROFL_LINES,
                       RECURRING_SOPRANO_LINES, seed, style)


def remind_header(style=DEFAULT_REMINDER_STYLE) -> str:
    style = normalize_reminder_style(style)
    if style == "rofl":
        return "💀 <b>Коллекторское отделение банка на связи</b>"
    if style == "soprano":
        return "🕴 <b>Семья напоминает</b>"
    return ""


def history_to_csv(entries, member_names) -> bytes:
    """UTF-8 BOM CSV (semicolon-delimited, Excel-friendly)."""
    out = io.StringIO()
    w = csv.writer(out, delimiter=";", lineterminator="\r\n")
    w.writerow([
        "ID", "Дата", "Тип", "Название", "Категория", "Плательщик",
        "Должник", "Сумма", "Валюта", "Сумма USD", "Кто добавил",
    ])
    for r in entries:
        when = datetime.fromtimestamp(r.get("created_at") or 0).strftime("%d.%m.%Y %H:%M")
        minor = r.get("amount_minor") or 0
        code = r.get("currency") or DEFAULT_CURRENCY
        amount = f"{minor / 100:.2f}".replace(".", ",")
        base = f"{(r.get('amount_base') or 0) / 100:.2f}".replace(".", ",")
        kind = r.get("kind")
        w.writerow([
            r.get("id"),
            when,
            KIND_LABELS_RU.get(kind, kind),
            csv_cell(r.get("title") or ""),
            category_meta(r.get("category")).get("label") if kind == KIND_EXPENSE else "",
            csv_cell(member_names.get(r.get("payer"), r.get("payer") or "")),
            csv_cell(member_names.get(r.get("debtor"), r.get("debtor") or "")) if r.get("debtor") else "",
            amount,
            code,
            base,
            csv_cell(member_names.get(r.get("added_by"), r.get("added_by") or "")),
        ])
    return ("\ufeff" + out.getvalue()).encode("utf-8")
