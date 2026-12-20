# /jewish на Next.js + Vercel + Neon (только бот)

> ⚠️ Устарело: прод переехал на Python-версию в корне репозитория (`app.py` на Vercel, Neon Postgres — та же схема БД, данные совместимы). Эта папка больше не деплоится, оставлена как запасной вариант/источник схемы.

Бесплатный круглосуточный Telegram-бот без веб-интерфейса: Next.js на Vercel
принимает webhook (grammY), база — Neon Postgres. Всё управление — кнопками
в чате: траты, погашение долгов, привязка, балансы, история, инструкция.

Python-версия в корне проекта — запасная локальная, обе одновременно с одним
токеном не работают.

## Архитектура

- `app/api/telegram` — webhook: вся логика бота (панель `/jewish`, трата кнопкой или `/jewish Продукты 120 GEL`, погашение долгов полностью/частично, привязка плательщика, балансы, история, валюта, инструкция). Многошаговые флоу хранят черновики в таблице `bot_drafts`.
- `lib/bot.ts` — рендер экранов панели и обработчики команд/колбэков/ответов на подсказки.
- `lib/db.ts` — Neon-слой: банки по чатам, до 5 участников, деление поровну, доля привязанного уходит его плательщику, погашение чужого долга — «подарок».
- `lib/money.ts` — парсинг сумм (USD/EUR/GEL/UAH), курсы exchangerate-api, хранение в USD-центах по курсу момента траты.
- `schema.sql` — схема базы.

## Деплой (один раз)

1. **Neon**: создай проект (регион — ближе к Vercel-функциям, напр. Frankfurt `eu-central-1`), скопируй connection string.
2. **База**: локально
   ```bash
   cp .env.local.example .env.local   # впиши DATABASE_URL и BOT_TOKEN
   npm install
   npm run db:init
   ```
   (Альтернатива: вставить `schema.sql` в Neon SQL Editor.)
3. **Vercel**: импортируй репозиторий, Root Directory = `nextapp`. Задай env: `BOT_TOKEN`, `DATABASE_URL` (Production). Регион функций — тот же, что у Neon (напр. `fra1`).
4. **Webhook**:
   ```bash
   curl "https://api.telegram.org/bot<TOKEN>/setWebhook?url=https://<твой-проект>.vercel.app/api/telegram&drop_pending_updates=true"
   ```
5. **Останови Python-бота**, если запущен: polling и webhook с одним токеном конфликтуют.

Дальше: в группе `/jewish` — панель бота. Никаких туннелей и серверов не нужно.

## Локальная разработка

```bash
npm install
cp .env.local.example .env.local   # DATABASE_URL, BOT_TOKEN
npm run db:init
npm run dev                        # http://localhost:3000/api/telegram — только webhook
```

Локально бота гонять удобнее всё же Python-версией из корня (polling), Next-версия — продовая.

## Заметки

- Данные Python-версии (SQLite) автоматически не мигрируют — это свежий старт на Neon.
- Vercel Hobby бесплатен для персональных проектов; Neon free — 0.5 GB хранилища, для 5 человек хватит с запасом.
- Колонка `banks.access_code_hash` в существующей базе может остаться от удалённого браузерного входа — не используется, можно дропнуть вручную.
