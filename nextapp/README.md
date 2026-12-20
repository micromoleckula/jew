# /jewish на Next.js + Vercel + Neon

Полностью бесплатный и круглосуточный вариант бота: Mini App и API на Next.js
(хостинг Vercel), бот работает через webhook (grammY), база — Neon Postgres.
Python-версия в корне проекта — запасная, обе одновременно с одним токеном не работают.

## Архитектура

- `app/page.tsx` — Mini App (открывается из Telegram кнопкой «🌐 Открыть WebView»): траты, балансы, долги, привязка, история.
- `app/api/state` — GET состояния банка для WebView (авторизация по подписи initData).
- `app/api/action` — POST действий: join / expense / settle / link / currency / leave.
- `app/api/telegram` — webhook бота: панель `/jewish`, быстрая трата `/jewish Продукты 120 GEL`, балансы, история, инструкция.
- `lib/db.ts` — Neon-слой (та же семантика: деление поровну, привязка, погашение-«подарок»), `lib/money.ts` — парсинг/курсы (exchangerate-api), `lib/auth.ts` — проверка подписи Telegram.
- `schema.sql` — схема базы.

## Деплой (один раз)

1. **Neon**: создай проект на neon.tech, скопируй connection string.
2. **База**: локально
   ```bash
   cp .env.local.example .env.local   # впиши DATABASE_URL и BOT_TOKEN
   npm install
   npm run db:init
   ```
   (Альтернатива: вставить `schema.sql` в Neon SQL Editor.)
3. **Vercel**: импортируй репозиторий, Root Directory = `nextapp`. Задай env:
   `BOT_TOKEN`, `DATABASE_URL`, `APP_URL=https://<твой-проект>.vercel.app`.
4. **Webhook**: после первого деплоя укажи Telegram адрес бота:
   ```bash
   curl "https://api.telegram.org/bot<TOKEN>/setWebhook?url=https://<твой-проект>.vercel.app/api/telegram&drop_pending_updates=true"
   ```
5. **Останови Python-бота**, если он запущен: polling и webhook с одним токеном конфликтуют.

Дальше: в группе `/jewish` → «🌐 Открыть WebView». Никаких туннелей не нужно — адрес постоянный.

## Локальная разработка

```bash
npm install
cp .env.local.example .env.local   # DATABASE_URL, BOT_TOKEN
npm run db:init
npm run dev                        # http://localhost:3000
```

Для теста WebView в обычном браузере: задай `WEBAPP_DEV_USER_ID=<твой Telegram id>`
и открой `http://localhost:3000/?chat_id=<id-группы>&dev_user=<тот же id>`.
В настоящем Telegram для этого ничего не нужно — работает подпись initData.

## Работа без Telegram (браузер)

Сайт самодостаточен: друзья могут пользоваться им в обычном браузере, без Telegram-бота.

1. Любой участник в WebView задаёт код доступа: вкладка «Балансы» → «🔐 Код доступа для браузера» (4–8 цифр).
2. Делишься ссылкой `https://<домен>/?chat_id=<ID-группы>` и кодом.
3. В браузере: ввод ID группы + кода → выбор себя из участников (или «Новый участник» с именем) → сессия в httpOnly-куке на 30 дней.

Telegram остаётся одним из способов входа (initData), боту для браузерного режима не нужно ничего: ни webhook, ни запущенного процесса. Для подписи браузерных сессий используется `AUTH_SECRET`, если не задан — `BOT_TOKEN`.

## Заметки

- Данные Python-версии (SQLite) автоматически не мигрируют — это свежий старт на Neon.
- Vercel Hobby бесплатен для персональных проектов; Neon free — 0.5 GB хранилища, для 5 человек хватит с запасом.
