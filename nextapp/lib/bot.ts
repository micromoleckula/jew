// Telegram bot (grammY) for the /jewish shared bank, webhook edition.
// The chat panel is a launchpad + quick actions; full flows (expenses,
// settlements, linking) live in the WebView Mini App. Drafts for the quick
// expense command are stored in the DB (bot_drafts) — serverless-safe.

import { Bot, InlineKeyboard, type Context } from "grammy";
import {
  CURRENCIES,
  formatMoney,
  formatSigned,
  fromBaseCents,
  parseExpenseText,
  RatesUnavailable,
  toBaseCents,
} from "./money";
import {
  addExpense,
  balances as getBalances,
  BankFullError,
  deleteDraft,
  ensureBank,
  getBank,
  getDraft,
  getMember,
  getRates,
  history,
  historyCount,
  joinMember,
  listMembers,
  MAX_MEMBERS,
  memberLabel,
  removeMember,
  setCurrency,
  setDraft,
  setPanelMessageId,
  simplifyDebts,
  totalExpensesBase,
  type Member,
} from "./db";

const HISTORY_PAGE = 8;

export function appUrl(): string {
  const raw =
    process.env.APP_URL ||
    process.env.NEXT_PUBLIC_APP_URL ||
    (process.env.VERCEL_URL ? `https://${process.env.VERCEL_URL}` : "");
  return raw.replace(/\/$/, "");
}

const INSTRUCTION_TEXT = `📖 <b>Инструкция — общий банк /jewish</b>

<b>1. Вступи в банк</b>
На панели /jewish нажми «✅ Вступить в общий банк» (в банке до 5 человек). С этого момента новые траты делятся и на тебя.

<b>2. Добавь трату</b>
Кнопка «🌐 Открыть WebView» — там форма: товар, сумма, валюта, кто платил.
Или одной командой: <code>/jewish Продукты 120 GEL</code> — потом подтверди карточку.
Поддерживаются USD, EUR, GEL, UAH; курс фиксируется при записи.

<b>3. Валюта 🌍</b>
Каждый выбирает свою валюту отображения на панели и в WebView.

<b>4. Балансы 💰</b>
<code>+</code> — тебе должны, <code>−</code> — ты должен. Внизу — подсказка, кто кому переводит одной суммой.

<b>5. Оплатить долг 💸</b>
Во WebView можно погасить свой долг или закрыть долг другого человека (полностью или частично). Чужой долг списывается как подарок.

<b>6. Привязка 🔗</b>
Во WebView привяжи участника к другому: доли привязанного автоматически платит его плательщик («платит за двоих»).

<b>Прочее</b>
🧾 История — последние траты и оплаты. 👥 Участники — состав и кнопка выхода (выйти можно только при нулевом балансе). Команды: /balance, /join, /help.`;

function esc(s: unknown): string {
  return String(s ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}

function short(text: string, limit = 18): string {
  return text.length <= limit ? text : text.slice(0, limit - 1) + "…";
}

function fmtIn(centsBase: number, code: string, rates: Record<string, number>): string {
  return formatMoney(fromBaseCents(centsBase, code, rates), code);
}

function fmtSignedIn(centsBase: number, code: string, rates: Record<string, number>): string {
  return formatSigned(fromBaseCents(centsBase, code, rates), code);
}

function viewerCurrency(member: Member | null): string {
  return member && member.currency in CURRENCIES ? member.currency : "USD";
}

function when(tsSec: number): string {
  return new Date(tsSec * 1000).toLocaleString("ru-RU", {
    day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit",
  });
}

// ------------------------------------------------------------------ renders
function mainKeyboard(chatId: number, isMember: boolean, currency: string) {
  const kb = new InlineKeyboard();
  const url = appUrl();
  if (url) {
    kb.webApp("🌐 Открыть WebView", `${url}/?chat_id=${chatId}`).row();
  }
  if (!isMember) {
    kb.text("✅ Вступить в общий банк", "join").row();
  } else {
    kb.text("➕ Быстрая трата", "addhint").row();
  }
  kb.text("💰 Балансы", "view:balances").text("🧾 История", "view:history:0").row();
  kb.text("👥 Участники", "view:members")
    .text(`🌍 Валюта: ${currency}`, "view:currency")
    .row();
  kb.text("📖 Инструкция", "view:instruction");
  return kb;
}

async function renderMain(chatId: number, viewerId: number, rates: Record<string, number>) {
  const bank = await getBank(chatId);
  const members = await listMembers(chatId);
  const member = await getMember(chatId, viewerId);
  const currency = viewerCurrency(member);
  const lines = [
    "💎 <b>/jewish — общий банк</b>",
    `👥 Участников: ${members.length}/${MAX_MEMBERS}`,
  ];
  if (bank?.title) lines.push(`💬 ${esc(bank.title)}`);
  if (member) {
    const bal = (await getBalances(chatId))[viewerId] ?? 0;
    lines.push(`💼 Твой баланс: <b>${fmtSignedIn(bal, currency, rates)}</b>`);
    lines.push(
      bal > 0 ? "Тебе должны — ты в плюсе 🙂"
      : bal < 0 ? "Ты должен банку — открой WebView, чтобы погасить"
      : "Всё в ноль 🎉"
    );
  } else {
    lines.push(
      "",
      "Ты пока не в банке. Нажми «Вступить», когда будешь готов(а) делить траты с остальными."
    );
  }
  const total = await totalExpensesBase(chatId);
  if (total) lines.push(`📊 Всего потрачено: ${fmtIn(total, currency, rates)}`);
  lines.push("", "<i>Траты делятся поровну между участниками. Полный интерфейс — в WebView.</i>");
  return { text: lines.join("\n"), keyboard: mainKeyboard(chatId, member !== null, currency) };
}

async function renderBalances(chatId: number, viewerId: number, rates: Record<string, number>) {
  const currency = viewerCurrency(await getMember(chatId, viewerId));
  const members = await listMembers(chatId);
  const bals = await getBalances(chatId);
  const names = new Map(members.map((m) => [m.user_id, memberLabel(m)]));
  const lines = [`💰 <b>Балансы</b> <i>(в ${currency})</i>`, ""];
  const ordered = [...members].sort((a, b) => (bals[b.user_id] ?? 0) - (a.user_id ? (bals[a.user_id] ?? 0) : 0));
  for (const m of ordered) {
    const bal = bals[m.user_id] ?? 0;
    const note = bal > 0 ? "ему должны" : bal < 0 ? "должен" : "в ноль";
    const mark = m.user_id === viewerId ? " &larr; ты" : "";
    let line = `• ${esc(memberLabel(m))}: <b>${fmtSignedIn(bal, currency, rates)}</b> (${note})${mark}`;
    if (m.link_payer && names.has(m.link_payer)) {
      line += `\n  🔗 платит за него ${esc(names.get(m.link_payer))}`;
    }
    lines.push(line);
  }
  const transfers = simplifyDebts(bals);
  if (transfers.length) {
    lines.push("", "↔️ <b>Проще всего так:</b>");
    for (const [d, c, v] of transfers) {
      lines.push(`• ${esc(names.get(d) ?? d)} → ${esc(names.get(c) ?? c)}: ${fmtIn(v, currency, rates)}`);
    }
  }
  return {
    text: lines.join("\n"),
    keyboard: new InlineKeyboard().text("↩️ Меню", "menu"),
  };
}

async function renderHistory(
  chatId: number,
  viewerId: number,
  offset: number,
  rates: Record<string, number>
) {
  const currency = viewerCurrency(await getMember(chatId, viewerId));
  const members = await listMembers(chatId);
  const names = new Map(members.map((m) => [m.user_id, memberLabel(m)]));
  const total = await historyCount(chatId);
  const rows = await history(chatId, HISTORY_PAGE, offset);
  const lines = [`🧾 <b>История</b> <i>(суммы в ${currency})</i>`, ""];
  if (!rows.length) lines.push("Пока пусто: добавь первую трату командой /jewish Продукты 120 GEL");
  for (const r of rows) {
    if (r.kind === "settlement") {
      lines.push(
        `💸 <b>${esc(names.get(r.payer) ?? r.payer)}</b> закрыл(а) долг <b>${esc(names.get(r.debtor) ?? r.debtor)}</b>: ${fmtIn(r.amount_base ?? 0, "USD", rates)} · ${when(r.created_at)}`
      );
    } else {
      const original = formatMoney(r.amount_minor ?? 0, r.currency || "USD");
      const approx = r.currency !== currency ? ` ≈ ${fmtIn(r.amount_base ?? 0, currency, rates)}` : "";
      lines.push(
        `🛒 ${esc(r.title)} — <b>${original}</b>${approx}\n   платил(а) ${esc(names.get(r.payer) ?? r.payer)} · ${when(r.created_at)}`
      );
    }
  }
  const page = Math.floor(offset / HISTORY_PAGE) + 1;
  const pages = Math.max(1, Math.ceil(total / HISTORY_PAGE));
  lines.push(`\nСтраница ${page}/${pages}`);
  const kb = new InlineKeyboard();
  if (offset > 0) kb.text("⬅️ Раньше", `view:history:${offset - HISTORY_PAGE}`);
  if (offset + HISTORY_PAGE < total) kb.text("➡️ Позже", `view:history:${offset + HISTORY_PAGE}`);
  kb.text("↩️ Меню", "menu");
  return { text: lines.join("\n"), keyboard: kb };
}

async function renderMembers(chatId: number, viewerId: number, rates: Record<string, number>) {
  const currency = viewerCurrency(await getMember(chatId, viewerId));
  const members = await listMembers(chatId);
  const bals = await getBalances(chatId);
  const lines = [`👥 <b>Участники</b> (${members.length}/${MAX_MEMBERS})`, ""];
  if (!members.length) lines.push("Пока никого. Нажми «Вступить в общий банк».");
  members.forEach((m, i) => {
    let extra = "";
    const payer = m.link_payer ? members.find((x) => x.user_id === m.link_payer) : null;
    if (payer) extra = ` · 🔗 платит ${esc(memberLabel(payer))}`;
    lines.push(`${i + 1}. ${esc(memberLabel(m))} — ${fmtSignedIn(bals[m.user_id] ?? 0, currency, rates)}${extra}`);
  });
  const kb = new InlineKeyboard();
  if (await getMember(chatId, viewerId)) kb.text("🚪 Покинуть банк", "leave").row();
  kb.text("↩️ Меню", "menu");
  return { text: lines.join("\n"), keyboard: kb };
}

function renderCurrency(chatId: number, viewerId: number, member: Member | null) {
  const current = viewerCurrency(member);
  const kb = new InlineKeyboard();
  const codes = Object.keys(CURRENCIES);
  codes.forEach((code, i) => {
    kb.text(`${code} ${CURRENCIES[code]}${code === current ? " ✅" : ""}`, `cur:${code}`);
    if (i % 2 === 1) kb.row();
  });
  kb.row().text("↩️ Меню", "menu");
  const text = `🌍 <b>Твоя валюта отображения</b>\n\nСуммы на панели и в WebView покажутся в этой валюте. Текущая: <b>${current}</b> (участник: ${viewerId}, чат ${chatId}).`;
  return { text, keyboard: kb };
}

interface ExpenseDraft {
  title: string;
  amount_minor: number;
  currency: string;
  amount_base: number;
  payer: number;
  added_by: number;
  ts: number;
}

async function renderExpenseConfirm(
  chatId: number,
  draft: ExpenseDraft,
  viewerId: number,
  rates: Record<string, number>
) {
  const currency = viewerCurrency(await getMember(chatId, viewerId));
  const members = await listMembers(chatId);
  const names = new Map(members.map((m) => [m.user_id, memberLabel(m)]));
  const original = formatMoney(draft.amount_minor, draft.currency);
  const lines = [
    "🧾 <b>Подтверди трату</b>",
    "",
    `🛒 ${esc(draft.title)}`,
    `💵 ${original}` +
      (draft.currency !== currency ? ` ≈ ${fmtIn(draft.amount_base, currency, rates)}` : ""),
    `👤 Платил(а): <b>${esc(names.get(draft.payer) ?? draft.payer)}</b>`,
    `👥 Делим на ${members.length} чел. поровну`,
    "",
    "Выбери, кто платил, и нажми «Добавить».",
  ];
  const kb = new InlineKeyboard();
  members.forEach((m, i) => {
    kb.text(`${short(memberLabel(m), 14)}${m.user_id === draft.payer ? " ✅" : ""}`, `exp:payer:${m.user_id}`);
    if (i % 3 === 2) kb.row();
  });
  kb.row().text("✅ Добавить трату", "exp:confirm").text("❌ Отмена", "exp:cancel");
  return { text: lines.join("\n"), keyboard: kb };
}

// --------------------------------------------------------------------- bot
export function createBot(): Bot {
  const token = process.env.BOT_TOKEN || "";
  if (!token) throw new Error("BOT_TOKEN не задан");
  const bot = new Bot(token);
  bot.catch((err) => console.error("bot error", err.error ?? err));

  async function showPanel(ctx: Context, screen = "main", offset = 0) {
    const chatId = ctx.chat!.id;
    const viewerId = ctx.from!.id;
    await ensureBank(chatId, ctx.chat!.title ?? null);
    const rates = await getRates(false);
    let rendered;
    if (screen === "balances") rendered = await renderBalances(chatId, viewerId, rates);
    else if (screen === "history") rendered = await renderHistory(chatId, viewerId, offset, rates);
    else if (screen === "members") rendered = await renderMembers(chatId, viewerId, rates);
    else if (screen === "currency")
      rendered = renderCurrency(chatId, viewerId, await getMember(chatId, viewerId));
    else if (screen === "instruction")
      rendered = { text: INSTRUCTION_TEXT, keyboard: new InlineKeyboard().text("↩️ Меню", "menu") };
    else rendered = await renderMain(chatId, viewerId, rates);

    const bank = await getBank(chatId);
    if (bank?.panel_message_id) {
      try {
        await ctx.api.editMessageText(chatId, Number(bank.panel_message_id), rendered.text, {
          parse_mode: "HTML",
          reply_markup: rendered.keyboard,
        });
        return;
      } catch {
        // message too old / deleted — fall through and send a fresh panel
      }
    }
    const msg = await ctx.api.sendMessage(chatId, rendered.text, {
      parse_mode: "HTML",
      reply_markup: rendered.keyboard,
    });
    await setPanelMessageId(chatId, msg.message_id);
  }

  async function editCurrent(ctx: Context, text: string, keyboard: InlineKeyboard) {
    try {
      await ctx.editMessageText(text, { parse_mode: "HTML", reply_markup: keyboard });
    } catch (e: any) {
      if (!String(e?.description || e).toLowerCase().includes("message is not modified")) {
        throw e;
      }
    }
  }

  async function startExpenseFromText(ctx: Context, text: string) {
    const chatId = ctx.chat!.id;
    const userId = ctx.from!.id;
    await ensureBank(chatId, ctx.chat!.title ?? null);
    const member = await getMember(chatId, userId);
    if (!member) {
      await ctx.reply("Ты не в банке. Сначала нажми «Вступить в общий банк» в /jewish", {
        parse_mode: "HTML",
      });
      return;
    }
    let parsed: { title: string; minor: number; currency: string };
    try {
      parsed = parseExpenseText(text, member.currency || "USD");
    } catch (e: any) {
      await ctx.reply(`⚠️ ${e.message}\n\nПример: <code>/jewish Продукты 120 GEL</code>`, {
        parse_mode: "HTML",
      });
      return;
    }
    let rates: Record<string, number>;
    try {
      rates = await getRates(true);
    } catch (e) {
      if (e instanceof RatesUnavailable) {
        await ctx.reply("⚠️ Курсы валют временно недоступны, попробуй чуть позже.");
        return;
      }
      throw e;
    }
    let payer = member.link_payer && (await getMember(chatId, member.link_payer)) ? member.link_payer : userId;
    const draft: ExpenseDraft = {
      title: parsed.title,
      amount_minor: parsed.minor,
      currency: parsed.currency,
      amount_base: toBaseCents(parsed.minor, parsed.currency, rates),
      payer,
      added_by: userId,
      ts: Date.now(),
    };
    await setDraft(chatId, userId, "expense", draft);
    const rendered = await renderExpenseConfirm(chatId, draft, userId, rates);
    await ctx.reply(rendered.text, { parse_mode: "HTML", reply_markup: rendered.keyboard });
  }

  bot.command("start", async (ctx) => {
    await ensureBank(ctx.chat.id, ctx.chat.title ?? null);
    await showPanel(ctx, "main");
  });

  bot.command("jewish", async (ctx) => {
    const args = (ctx.match || "").trim();
    if (args) {
      await startExpenseFromText(ctx, args);
      return;
    }
    await showPanel(ctx, "main");
  });

  bot.command("add", async (ctx) => {
    const args = (ctx.match || "").trim();
    if (args) {
      await startExpenseFromText(ctx, args);
      return;
    }
    const url = appUrl();
    const kb = new InlineKeyboard();
    if (url) kb.webApp("🌐 Открыть WebView", `${url}/?chat_id=${ctx.chat.id}`);
    await ctx.reply(
      "➕ Добавь трату в WebView или одной командой:\n<code>/jewish Продукты 120 GEL</code>",
      { parse_mode: "HTML", reply_markup: kb.inline_keyboard.length ? kb : undefined }
    );
  });

  bot.command("balance", async (ctx) => {
    await showPanel(ctx, "balances");
  });

  bot.command("join", async (ctx) => {
    const chatId = ctx.chat.id;
    const user = ctx.from!;
    await ensureBank(chatId, ctx.chat.title ?? null);
    try {
      const name = `${user.first_name || ""} ${user.last_name || ""}`.trim();
      const { created } = await joinMember(chatId, user.id, user.username ?? null, name || String(user.id));
      await showPanel(ctx, "main");
      if (created) await ctx.reply("✅ Ты в общем банке. Траты теперь будут делиться и на тебя.");
    } catch (e) {
      if (e instanceof BankFullError) await ctx.reply(`⚠️ ${e.message}`);
      else throw e;
    }
  });

  bot.command("help", async (ctx) => {
    await ctx.reply(INSTRUCTION_TEXT, { parse_mode: "HTML" });
  });

  bot.on("callback_query:data", async (ctx) => {
    const data = ctx.callbackQuery.data;
    const chatId = ctx.callbackQuery.message?.chat.id;
    const userId = ctx.from.id;
    if (!chatId) {
      await ctx.answerCallbackQuery({ text: "Открой это из панели /jewish в групповом чате" });
      return;
    }
    await ensureBank(chatId, ctx.callbackQuery.message?.chat.title ?? null);
    const member = await getMember(chatId, userId);
    const rates = await getRates(false);

    if (data === "menu") {
      const r = await renderMain(chatId, userId, rates);
      await editCurrent(ctx, r.text, r.keyboard);
      await ctx.answerCallbackQuery();
      return;
    }

    if (data === "join") {
      try {
        const name = `${ctx.from.first_name || ""} ${ctx.from.last_name || ""}`.trim();
        await joinMember(chatId, userId, ctx.from.username ?? null, name || String(userId));
      } catch (e) {
        if (e instanceof BankFullError) {
          await ctx.answerCallbackQuery({ text: e.message, show_alert: true });
          return;
        }
        throw e;
      }
      const r = await renderMain(chatId, userId, rates);
      await editCurrent(ctx, r.text, r.keyboard);
      await ctx.answerCallbackQuery({ text: "✅ Ты в банке" });
      return;
    }

    if (data.startsWith("view:")) {
      const parts = data.split(":");
      const screen = parts[1] || "main";
      const offset = parseInt(parts[2] || "0", 10) || 0;
      let rendered;
      if (screen === "balances") rendered = await renderBalances(chatId, userId, rates);
      else if (screen === "history") rendered = await renderHistory(chatId, userId, offset, rates);
      else if (screen === "members") rendered = await renderMembers(chatId, userId, rates);
      else if (screen === "currency") rendered = renderCurrency(chatId, userId, member);
      else if (screen === "instruction")
        rendered = { text: INSTRUCTION_TEXT, keyboard: new InlineKeyboard().text("↩️ Меню", "menu") };
      else rendered = await renderMain(chatId, userId, rates);
      await editCurrent(ctx, rendered.text, rendered.keyboard);
      await ctx.answerCallbackQuery();
      return;
    }

    if (data.startsWith("cur:")) {
      if (!member) {
        await ctx.answerCallbackQuery({ text: "Сначала вступи в банк.", show_alert: true });
        return;
      }
      const code = data.slice(4);
      if (code in CURRENCIES) await setCurrency(chatId, userId, code);
      const r = renderCurrency(chatId, userId, await getMember(chatId, userId));
      await editCurrent(ctx, r.text, r.keyboard);
      await ctx.answerCallbackQuery({ text: `Валюта: ${code}` });
      return;
    }

    if (data === "leave") {
      if (!member) {
        await ctx.answerCallbackQuery({ text: "Ты не в банке.", show_alert: true });
        return;
      }
      const kb = new InlineKeyboard()
        .text("🚪 Да, выйти", "leave:yes")
        .text("↩️ Отмена", "view:members");
      await editCurrent(ctx, "🚪 <b>Выйти из банка?</b>\n\nВыйти можно только при балансе 0.", kb);
      await ctx.answerCallbackQuery();
      return;
    }

    if (data === "leave:yes") {
      if (!member) return;
      const bal = (await getBalances(chatId))[userId] ?? 0;
      if (bal !== 0) {
        await ctx.answerCallbackQuery({
          text: `Выйти можно только при нулевом балансе. Твой баланс: ${fmtSignedIn(bal, viewerCurrency(member), rates)}`,
          show_alert: true,
        });
        return;
      }
      await removeMember(chatId, userId);
      const r = await renderMain(chatId, userId, rates);
      await editCurrent(ctx, r.text, r.keyboard);
      await ctx.answerCallbackQuery({ text: "Ты вышел из банка" });
      return;
    }

    if (!member) {
      await ctx.answerCallbackQuery({
        text: "Ты не участник банка. Нажми «Вступить в общий банк».",
        show_alert: true,
      });
      const r = await renderMain(chatId, userId, rates);
      await editCurrent(ctx, r.text, r.keyboard);
      return;
    }

    if (data === "addhint") {
      const url = appUrl();
      const kb = new InlineKeyboard();
      if (url) kb.webApp("🌐 Открыть WebView", `${url}/?chat_id=${chatId}`).row();
      kb.text("↩️ Меню", "menu");
      await editCurrent(
        ctx,
        "➕ <b>Быстрая трата</b>\n\nОтправь командой:\n<code>/jewish Продукты 120 GEL</code>\n\nИли открой WebView — там удобная форма с валютой и плательщиком.",
        kb
      );
      await ctx.answerCallbackQuery();
      return;
    }

    if (data.startsWith("exp:")) {
      const draft = await getDraft<ExpenseDraft>(chatId, userId, "expense");
      if (!draft || Date.now() - (draft.ts || 0) > 10 * 60 * 1000) {
        await ctx.answerCallbackQuery({ text: "Трата устарела, добавь её заново.", show_alert: true });
        return;
      }
      const action = data.slice(4);
      if (action.startsWith("payer:")) {
        const payerId = parseInt(action.split(":")[1], 10);
        if (await getMember(chatId, payerId)) {
          const updated = { ...draft, payer: payerId };
          await setDraft(chatId, userId, "expense", updated);
          const r = await renderExpenseConfirm(chatId, updated, userId, rates);
          await editCurrent(ctx, r.text, r.keyboard);
        }
        await ctx.answerCallbackQuery();
        return;
      }
      if (action === "cancel") {
        await deleteDraft(chatId, userId, "expense");
        const r = await renderMain(chatId, userId, rates);
        await editCurrent(ctx, r.text, r.keyboard);
        await ctx.answerCallbackQuery({ text: "Отменено" });
        return;
      }
      if (action === "confirm") {
        const expenseId = await addExpense(
          chatId, draft.payer, draft.added_by, draft.title,
          draft.amount_minor, draft.currency, draft.amount_base
        );
        await deleteDraft(chatId, userId, "expense");
        const members = await listMembers(chatId);
        const names = new Map(members.map((m) => [m.user_id, memberLabel(m)]));
        const share = Math.floor(draft.amount_base / Math.max(members.length, 1));
        const currency = viewerCurrency(member);
        const text =
          `✅ <b>Трата добавлена</b>\n\n🛒 ${esc(draft.title)} — ${formatMoney(draft.amount_minor, draft.currency)}\n` +
          `Платил(а): ${esc(names.get(draft.payer) ?? draft.payer)}\n` +
          `Доля каждого: ≈ ${fmtIn(share, currency, rates)}\n№ ${expenseId}`;
        const kb = new InlineKeyboard().text("↩️ Меню /jewish", "menu");
        await editCurrent(ctx, text, kb);
        await ctx.answerCallbackQuery({ text: "✅ Добавлено" });
        return;
      }
    }

    await ctx.answerCallbackQuery();
  });

  return bot;
}
