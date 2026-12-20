// Telegram bot (grammY) for the /jewish shared bank, webhook edition.
// Full chat UI: panel with buttons for expenses, settlements and linking.
// Multi-step flows use bot_drafts in the DB (serverless-safe).
// The Mini App page still exists in the deployment but is not linked from
// the bot anymore.

import { Bot, InlineKeyboard, type Context } from "grammy";
import {
  CURRENCIES,
  formatMoney,
  formatSigned,
  fromBaseCents,
  parseExpenseText,
  parseSimpleAmount,
  RatesUnavailable,
  toBaseCents,
} from "./money";
import {
  addExpense,
  addSettlement,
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
  setLink,
  setPanelMessageId,
  simplifyDebts,
  totalExpensesBase,
  type Member,
} from "./db";

const HISTORY_PAGE = 8;
const DRAFT_TTL_MS = 10 * 60 * 1000;

const INSTRUCTION_TEXT = `📖 <b>Инструкция — общий банк /jewish</b>

<b>1. Вступи в банк</b>
На панели /jewish нажми «✅ Вступить в общий банк» (в банке до 5 человек). С этого момента новые траты делятся и на тебя.

<b>2. Добавь трату</b>
Кнопка «➕ Добавить трату» — бот попросит строку, ответь реплаем, например <code>Продукты 120 GEL</code>. Или одной командой: <code>/jewish Продукты 120 GEL</code>. Потом проверь карточку и подтверди.
Поддерживаются USD, EUR, GEL, UAH; курс фиксируется при записи.

<b>3. Валюта 🌍</b>
Каждый выбирает свою валюту отображения на панели. Писать траты можно в любой из четырёх.

<b>4. Балансы 💰</b>
<code>+</code> — тебе должны, <code>−</code> — ты должен. Внизу — подсказка, кто кому переводит одной суммой.

<b>5. Оплатить долг 💸</b>
Кнопка «Оплатить долг»: можно погасить свой долг или закрыть долг другого человека (полностью или частично). Чужой долг списывается как подарок — баланс плательщика не меняется.

<b>6. Привязка 🔗</b>
Кнопка «Привязка»: укажи участника и того, кто за него платит. Доли привязанного автоматически платит его плательщик («платит за двоих»).

<b>Прочее</b>
🧾 История — последние траты и оплаты. 👥 Участники — состав и кнопка выхода (выйти можно только при нулевом балансе). Команды: /balance, /join, /help.

⚙️ Если бот не видит твой обычный текст в группе — это privacy mode Телеграма: отвечай <b>реплаем</b> на сообщение бота или отключи прайваси у @BotFather (/setprivacy → Disable).`;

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

interface ExpenseDraft {
  title: string;
  amount_minor: number;
  currency: string;
  amount_base: number;
  payer: number;
  added_by: number;
  ts: number;
}

interface SettleDraft {
  debtor: number;
  payer: number;
  amount_base?: number;
  ts: number;
}

interface AwaitDraft {
  step: "expense" | "settle_amount";
  prompt_message_id: number | null;
  settle: SettleDraft | null;
  ts: number;
}

// ------------------------------------------------------------------ renders
function mainKeyboard(isMember: boolean, currency: string) {
  const kb = new InlineKeyboard();
  if (!isMember) {
    kb.text("✅ Вступить в общий банк", "join").row();
  } else {
    kb.text("➕ Добавить трату", "add").row();
  }
  kb.text("💰 Балансы", "view:balances").text("🧾 История", "view:history:0").row();
  if (isMember) {
    kb.text("💸 Оплатить долг", "settle").text("🔗 Привязка", "link").row();
  }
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
      : bal < 0 ? "Ты должен банку — можно закрыть кнопкой «Оплатить долг»"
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
  lines.push("", "<i>Всё управление — кнопками этой панели и командами /jewish, /balance, /help.</i>");
  return { text: lines.join("\n"), keyboard: mainKeyboard(member !== null, currency) };
}

async function renderBalances(chatId: number, viewerId: number, rates: Record<string, number>) {
  const currency = viewerCurrency(await getMember(chatId, viewerId));
  const members = await listMembers(chatId);
  const bals = await getBalances(chatId);
  const names = new Map(members.map((m) => [m.user_id, memberLabel(m)]));
  const lines = [`💰 <b>Балансы</b> <i>(в ${currency}, по текущему курсу)</i>`, ""];
  const ordered = [...members].sort((a, b) => (bals[b.user_id] ?? 0) - (bals[a.user_id] ?? 0));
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
  return { text: lines.join("\n"), keyboard: new InlineKeyboard().text("↩️ Меню", "menu") };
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
  if (!rows.length) lines.push("Пока пусто: добавь первую трату кнопкой «➕ Добавить трату».");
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

function renderCurrency(member: Member | null) {
  const current = viewerCurrency(member);
  const kb = new InlineKeyboard();
  Object.keys(CURRENCIES).forEach((code, i) => {
    kb.text(`${code} ${CURRENCIES[code]}${code === current ? " ✅" : ""}`, `cur:${code}`);
    if (i % 2 === 1) kb.row();
  });
  kb.row().text("↩️ Меню", "menu");
  const text = `🌍 <b>Твоя валюта отображения</b>\n\nСуммы на панели покажутся в этой валюте. Записывать траты можно в любой из четырёх — курс зафиксируется в момент записи.`;
  return { text, keyboard: kb };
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
  ];
  const linked = members.filter((m) => m.link_payer);
  if (linked.length) {
    const notes = linked
      .map((m) => {
        const payer = members.find((x) => x.user_id === m.link_payer);
        return payer ? `${esc(memberLabel(m))} → ${esc(memberLabel(payer))}` : null;
      })
      .filter(Boolean)
      .join(", ");
    if (notes) lines.push(`🔗 Доли с привязкой: ${notes}`);
  }
  lines.push("", "Выбери, кто платил, и нажми «Добавить».");
  const kb = new InlineKeyboard();
  members.forEach((m, i) => {
    kb.text(`${short(memberLabel(m), 14)}${m.user_id === draft.payer ? " ✅" : ""}`, `exp:payer:${m.user_id}`);
    if (i % 3 === 2) kb.row();
  });
  kb.row().text("✅ Добавить трату", "exp:confirm").text("❌ Отмена", "exp:cancel");
  return { text: lines.join("\n"), keyboard: kb };
}

async function namesMap(chatId: number) {
  const members = await listMembers(chatId);
  return { members, names: new Map(members.map((m) => [m.user_id, memberLabel(m)])) };
}

async function renderSettleDebtors(chatId: number, viewerId: number, rates: Record<string, number>) {
  const currency = viewerCurrency(await getMember(chatId, viewerId));
  const { members } = await namesMap(chatId);
  const bals = await getBalances(chatId);
  const lines = ["💸 <b>Оплатить долг</b>", "", "Чей долг закрываем?"];
  const kb = new InlineKeyboard();
  for (const m of members) {
    const bal = bals[m.user_id] ?? 0;
    if (bal < 0) {
      kb.text(`${short(memberLabel(m), 12)} — ${fmtIn(-bal, currency, rates)}`, `set:debtor:${m.user_id}`).row();
    }
  }
  if (!kb.inline_keyboard.length) lines.push("Долгов нет 🎉");
  kb.text("↩️ Меню", "menu");
  return { text: lines.join("\n"), keyboard: kb };
}

async function renderSettlePayers(chatId: number, draft: SettleDraft) {
  const { members, names } = await namesMap(chatId);
  const text =
    `💸 <b>Оплатить долг</b>\n\nДолг закрываем у <b>${esc(names.get(draft.debtor) ?? draft.debtor)}</b>.\n` +
    `Кто платит? (можно за другого — его долг спишется как подарок, баланс плательщика не изменится)`;
  const kb = new InlineKeyboard();
  members.forEach((m, i) => {
    kb.text(`${short(memberLabel(m), 14)}${m.user_id === draft.payer ? " ✅" : ""}`, `set:payer:${m.user_id}`);
    if (i % 3 === 2) kb.row();
  });
  kb.row().text("↩️ Меню", "menu");
  return { text, keyboard: kb };
}

async function renderSettleAmount(
  chatId: number,
  draft: SettleDraft,
  viewerId: number,
  rates: Record<string, number>
) {
  const currency = viewerCurrency(await getMember(chatId, viewerId));
  const { names } = await namesMap(chatId);
  const debt = Math.max(-((await getBalances(chatId))[draft.debtor] ?? 0), 0);
  const text =
    `💸 <b>Оплатить долг</b>\n\nДолг <b>${esc(names.get(draft.debtor) ?? draft.debtor)}</b>: <b>${fmtIn(debt, currency, rates)}</b>\n` +
    `Платит <b>${esc(names.get(draft.payer) ?? draft.payer)}</b>`;
  const kb = new InlineKeyboard()
    .text(`✅ Погасить полностью (${fmtIn(debt, currency, rates)})`, "set:full")
    .row()
    .text("✏️ Другая сумма…", "set:custom")
    .row()
    .text("↩️ Меню", "menu");
  return { text, keyboard: kb };
}

async function renderSettleConfirm(
  chatId: number,
  draft: SettleDraft,
  viewerId: number,
  rates: Record<string, number>
) {
  const currency = viewerCurrency(await getMember(chatId, viewerId));
  const { names } = await namesMap(chatId);
  const text =
    `💸 <b>Подтвердить оплату долга</b>\n\n${esc(names.get(draft.payer) ?? draft.payer)} закрывает долг ` +
    `${esc(names.get(draft.debtor) ?? draft.debtor)} на <b>${fmtIn(draft.amount_base ?? 0, currency, rates)}</b>\n\n` +
    `Долг спишется, кредиторам вернутся их суммы.`;
  const kb = new InlineKeyboard()
    .text("✅ Подтвердить", "set:confirm")
    .text("❌ Отмена", "set:cancel");
  return { text, keyboard: kb };
}

async function renderLinkWho(chatId: number) {
  const { members } = await namesMap(chatId);
  const lines = [
    "🔗 <b>Привязка плательщика</b>",
    "",
    "Траты привязанного человека автоматически платит другой участник — его доля уходит тому, кто за него платит.",
  ];
  const linked = members.filter((m) => m.link_payer);
  if (linked.length) {
    lines.push("", "Сейчас связано:");
    for (const m of linked) {
      const payer = members.find((x) => x.user_id === m.link_payer);
      if (payer) lines.push(`• ${esc(memberLabel(m))} платит через ${esc(memberLabel(payer))}`);
    }
  }
  lines.push("", "Кого привязать?");
  const kb = new InlineKeyboard();
  for (const m of members) {
    kb.text(short(memberLabel(m), 24), `lnk:who:${m.user_id}`).row();
  }
  kb.text("↩️ Меню", "menu");
  return { text: lines.join("\n"), keyboard: kb };
}

async function renderLinkPayer(chatId: number, whoId: number) {
  const { members, names } = await namesMap(chatId);
  const who = members.find((m) => m.user_id === whoId);
  const text = `🔗 <b>Привязка плательщика</b>\n\nЗа <b>${esc(names.get(whoId) ?? whoId)}</b> будет платить:`;
  const kb = new InlineKeyboard();
  for (const m of members) {
    if (m.user_id === whoId) continue;
    kb.text(short(memberLabel(m), 24), `lnk:payer:${whoId}:${m.user_id}`).row();
  }
  if (who?.link_payer) kb.text("✖️ Снять привязку", `lnk:off:${whoId}`).row();
  kb.text("↩️ К выбору участника", "link");
  return { text, keyboard: kb };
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
    else if (screen === "currency") rendered = renderCurrency(await getMember(chatId, viewerId));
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
      if (!String(e?.description || e).toLowerCase().includes("message is not modified")) throw e;
    }
  }

  async function editPrompt(ctx: Context, promptId: number | null, text: string, keyboard: InlineKeyboard) {
    const chatId = ctx.chat!.id;
    if (promptId) {
      try {
        await ctx.api.editMessageText(chatId, promptId, text, {
          parse_mode: "HTML",
          reply_markup: keyboard,
        });
        return;
      } catch {
        // fall back to a fresh message
      }
    }
    await ctx.reply(text, { parse_mode: "HTML", reply_markup: keyboard });
  }

  async function buildExpenseDraft(ctx: Context, text: string): Promise<{ draft: ExpenseDraft; rates: Record<string, number> }> {
    const chatId = ctx.chat!.id;
    const userId = ctx.from!.id;
    const member = await getMember(chatId, userId);
    if (!member) throw new Error("Ты не в банке. Сначала нажми «Вступить в общий банк» в /jewish");
    const parsed = parseExpenseText(text, member.currency || "USD");
    const rates = await getRates(true);
    const payer =
      member.link_payer && (await getMember(chatId, member.link_payer)) ? member.link_payer : userId;
    return {
      rates,
      draft: {
        title: parsed.title,
        amount_minor: parsed.minor,
        currency: parsed.currency,
        amount_base: toBaseCents(parsed.minor, parsed.currency, rates),
        payer,
        added_by: userId,
        ts: Date.now(),
      },
    };
  }

  async function startExpenseFromText(ctx: Context, text: string) {
    const chatId = ctx.chat!.id;
    const userId = ctx.from!.id;
    await ensureBank(chatId, ctx.chat!.title ?? null);
    let built: { draft: ExpenseDraft; rates: Record<string, number> };
    try {
      built = await buildExpenseDraft(ctx, text);
    } catch (e: any) {
      if (e instanceof RatesUnavailable) {
        await ctx.reply("⚠️ Курсы валют временно недоступны, попробуй чуть позже.");
      } else {
        await ctx.reply(`⚠️ ${e.message}\n\nПример: <code>/jewish Продукты 120 GEL</code>`, { parse_mode: "HTML" });
      }
      return;
    }
    await setDraft(chatId, userId, "expense", built.draft);
    const rendered = await renderExpenseConfirm(chatId, built.draft, userId, built.rates);
    await ctx.reply(rendered.text, { parse_mode: "HTML", reply_markup: rendered.keyboard });
  }

  async function startExpensePrompt(ctx: Context) {
    const chatId = ctx.chat!.id;
    const userId = ctx.from!.id;
    await ensureBank(chatId, ctx.chat!.title ?? null);
    if (!(await getMember(chatId, userId))) {
      await showPanel(ctx, "main");
      return;
    }
    const msg = await ctx.reply(
      "➕ <b>Новая трата</b>\n\nНапиши одной строкой товар и сумму с валютой, например:\n" +
        "<code>Продукты 120 GEL</code>\n<code>Такси — 45$</code>\n<code>Ужин 300 грн</code>\n\n" +
        "💡 Ответь <b>реплаем</b> на это сообщение.",
      { parse_mode: "HTML" }
    );
    await setDraft(chatId, userId, "await_text", {
      step: "expense",
      prompt_message_id: msg.message_id,
      settle: null,
      ts: Date.now(),
    } satisfies AwaitDraft);
  }

  // ---- text input for multi-step flows (replies to bot prompts) ----------
  bot.on("message:text", async (ctx) => {
    const text = ctx.message.text;
    if (text.startsWith("/")) return;
    const chatId = ctx.chat.id;
    const userId = ctx.from.id;
    const awaiting = await getDraft<AwaitDraft>(chatId, userId, "await_text");
    if (!awaiting) return;
    if (Date.now() - (awaiting.ts || 0) > DRAFT_TTL_MS) {
      await deleteDraft(chatId, userId, "await_text");
      return;
    }
    try {
      await ctx.api.deleteMessage(chatId, ctx.message.message_id);
    } catch {
      /* no permission — ignore */
    }
    const rates = await getRates(false).catch(() => ({ USD: 1 }));

    if (awaiting.step === "expense") {
      let built: { draft: ExpenseDraft; rates: Record<string, number> };
      try {
        built = await buildExpenseDraft(ctx, text);
      } catch (e: any) {
        if (e instanceof RatesUnavailable) {
          await ctx.reply("⚠️ Курсы валют временно недоступны, попробуй чуть позже.");
        } else {
          await ctx.reply(`⚠️ ${e.message}`, { parse_mode: "HTML" });
        }
        return; // keep awaiting for a retry
      }
      await deleteDraft(chatId, userId, "await_text");
      await setDraft(chatId, userId, "expense", built.draft);
      const rendered = await renderExpenseConfirm(chatId, built.draft, userId, built.rates);
      await editPrompt(ctx, awaiting.prompt_message_id, rendered.text, rendered.keyboard);
      return;
    }

    if (awaiting.step === "settle_amount" && awaiting.settle) {
      const member = await getMember(chatId, userId);
      let parsed: { minor: number; currency: string };
      try {
        parsed = parseSimpleAmount(text, member?.currency || "USD");
      } catch (e: any) {
        await ctx.reply(`⚠️ ${e.message}`);
        return;
      }
      let ratesReq: Record<string, number>;
      try {
        ratesReq = await getRates(true);
      } catch {
        await ctx.reply("⚠️ Курсы валют временно недоступны, попробуй чуть позже.");
        return;
      }
      const amountBase = toBaseCents(parsed.minor, parsed.currency, ratesReq);
      const debt = -((await getBalances(chatId))[awaiting.settle.debtor] ?? 0);
      if (debt <= 0) {
        await ctx.reply("У этого участника больше нет долга.");
        await deleteDraft(chatId, userId, "await_text");
        await deleteDraft(chatId, userId, "settle");
        return;
      }
      if (amountBase > debt) {
        await ctx.reply(
          `⚠️ Это больше долга (${fmtIn(debt, member?.currency || "USD", ratesReq)}). Напиши сумму меньше или нажми «Погасить полностью».`
        );
        return;
      }
      const settle: SettleDraft = { ...awaiting.settle, amount_base: amountBase, ts: Date.now() };
      await deleteDraft(chatId, userId, "await_text");
      await setDraft(chatId, userId, "settle", settle);
      const rendered = await renderSettleConfirm(chatId, settle, userId, ratesReq);
      await editPrompt(ctx, awaiting.prompt_message_id, rendered.text, rendered.keyboard);
      return;
    }
    void rates;
  });

  // ---- commands -------------------------------------------------------------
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
    await startExpensePrompt(ctx);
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

  // ---- callbacks -------------------------------------------------------------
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

    const answer = (text?: string, showAlert = false) =>
      ctx.answerCallbackQuery(text ? { text, show_alert: showAlert } : undefined);

    if (data === "menu") {
      const r = await renderMain(chatId, userId, rates);
      await editCurrent(ctx, r.text, r.keyboard);
      await answer();
      return;
    }

    if (data === "join") {
      try {
        const name = `${ctx.from.first_name || ""} ${ctx.from.last_name || ""}`.trim();
        await joinMember(chatId, userId, ctx.from.username ?? null, name || String(userId));
      } catch (e) {
        if (e instanceof BankFullError) {
          await answer(e.message, true);
          return;
        }
        throw e;
      }
      const r = await renderMain(chatId, userId, rates);
      await editCurrent(ctx, r.text, r.keyboard);
      await answer("✅ Ты в банке");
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
      else if (screen === "currency") rendered = renderCurrency(member);
      else if (screen === "instruction")
        rendered = { text: INSTRUCTION_TEXT, keyboard: new InlineKeyboard().text("↩️ Меню", "menu") };
      else rendered = await renderMain(chatId, userId, rates);
      await editCurrent(ctx, rendered.text, rendered.keyboard);
      await answer();
      return;
    }

    if (data.startsWith("cur:")) {
      if (!member) {
        await answer("Сначала вступи в банк.", true);
        return;
      }
      const code = data.slice(4);
      if (code in CURRENCIES) await setCurrency(chatId, userId, code);
      const r = renderCurrency(await getMember(chatId, userId));
      await editCurrent(ctx, r.text, r.keyboard);
      await answer(`Валюта: ${code}`);
      return;
    }

    if (data === "leave") {
      if (!member) {
        await answer("Ты не в банке.", true);
        return;
      }
      const kb = new InlineKeyboard()
        .text("🚪 Да, выйти", "leave:yes")
        .text("↩️ Отмена", "view:members");
      await editCurrent(ctx, "🚪 <b>Выйти из банка?</b>\n\nВыйти можно только при балансе 0.", kb);
      await answer();
      return;
    }

    if (data === "leave:yes") {
      if (!member) return;
      const bal = (await getBalances(chatId))[userId] ?? 0;
      if (bal !== 0) {
        await answer(
          `Выйти можно только при нулевом балансе. Твой баланс: ${fmtSignedIn(bal, viewerCurrency(member), rates)}`,
          true
        );
        return;
      }
      await removeMember(chatId, userId);
      const r = await renderMain(chatId, userId, rates);
      await editCurrent(ctx, r.text, r.keyboard);
      await answer("Ты вышел из банка");
      return;
    }

    if (!member) {
      await answer("Ты не участник банка. Нажми «Вступить в общий банк».", true);
      const r = await renderMain(chatId, userId, rates);
      await editCurrent(ctx, r.text, r.keyboard);
      return;
    }

    if (data === "add") {
      await answer();
      await startExpensePrompt(ctx);
      return;
    }

    if (data.startsWith("exp:")) {
      const draft = await getDraft<ExpenseDraft>(chatId, userId, "expense");
      if (!draft || Date.now() - (draft.ts || 0) > DRAFT_TTL_MS) {
        await answer("Трата устарела, добавь её заново.", true);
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
        await answer();
        return;
      }
      if (action === "cancel") {
        await deleteDraft(chatId, userId, "expense");
        const r = await renderMain(chatId, userId, rates);
        await editCurrent(ctx, r.text, r.keyboard);
        await answer("Отменено");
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
        await answer("✅ Добавлено");
        return;
      }
    }

    if (data === "settle") {
      const r = await renderSettleDebtors(chatId, userId, rates);
      await editCurrent(ctx, r.text, r.keyboard);
      await answer();
      return;
    }

    if (data.startsWith("set:")) {
      const rest = data.slice(4);
      if (rest.startsWith("debtor:")) {
        const debtor = parseInt(rest.split(":")[1], 10);
        const draft: SettleDraft = { debtor, payer: userId, ts: Date.now() };
        await setDraft(chatId, userId, "settle", draft);
        const r = await renderSettlePayers(chatId, draft);
        await editCurrent(ctx, r.text, r.keyboard);
        await answer();
        return;
      }
      const draft = await getDraft<SettleDraft>(chatId, userId, "settle");
      if (!draft || Date.now() - (draft.ts || 0) > DRAFT_TTL_MS) {
        await answer("Оплата устарела, начни заново.", true);
        return;
      }
      if (rest.startsWith("payer:")) {
        const updated: SettleDraft = { ...draft, payer: parseInt(rest.split(":")[1], 10), ts: Date.now() };
        await setDraft(chatId, userId, "settle", updated);
        const r = await renderSettleAmount(chatId, updated, userId, rates);
        await editCurrent(ctx, r.text, r.keyboard);
        await answer();
        return;
      }
      if (rest === "full") {
        const debt = -((await getBalances(chatId))[draft.debtor] ?? 0);
        if (debt <= 0) {
          await answer("Долга уже нет.", true);
          return;
        }
        const updated: SettleDraft = { ...draft, amount_base: debt, ts: Date.now() };
        await setDraft(chatId, userId, "settle", updated);
        const r = await renderSettleConfirm(chatId, updated, userId, rates);
        await editCurrent(ctx, r.text, r.keyboard);
        await answer();
        return;
      }
      if (rest === "custom") {
        const msg = await ctx.reply(
          "✏️ Напиши сумму одной строкой, например <code>45</code> или <code>45 $</code> " +
            "(ответь реплаем на это сообщение).",
          { parse_mode: "HTML" }
        );
        await setDraft(chatId, userId, "await_text", {
          step: "settle_amount",
          prompt_message_id: msg.message_id,
          settle: draft,
          ts: Date.now(),
        } satisfies AwaitDraft);
        await answer();
        return;
      }
      if (rest === "cancel") {
        await deleteDraft(chatId, userId, "settle");
        await deleteDraft(chatId, userId, "await_text");
        const r = await renderMain(chatId, userId, rates);
        await editCurrent(ctx, r.text, r.keyboard);
        await answer("Отменено");
        return;
      }
      if (rest === "confirm") {
        if (!draft.amount_base || !draft.debtor || !draft.payer) {
          await answer("Оплата устарела, начни заново.", true);
          return;
        }
        try {
          await addSettlement(chatId, draft.payer, draft.debtor, draft.amount_base);
        } catch (e: any) {
          await answer(e.message || "Не удалось закрыть долг.", true);
          return;
        }
        await deleteDraft(chatId, userId, "settle");
        const { names } = await namesMap(chatId);
        const currency = viewerCurrency(member);
        const newBal = (await getBalances(chatId))[draft.debtor] ?? 0;
        const text =
          `✅ <b>Долг закрыт</b>\n\n${esc(names.get(draft.payer) ?? draft.payer)} закрыл(а) долг ` +
          `${esc(names.get(draft.debtor) ?? draft.debtor)} на ${fmtIn(draft.amount_base, currency, rates)}.\n` +
          `Баланс ${esc(names.get(draft.debtor) ?? draft.debtor)}: ${fmtSignedIn(newBal, currency, rates)}`;
        const kb = new InlineKeyboard().text("↩️ Меню /jewish", "menu");
        await editCurrent(ctx, text, kb);
        await answer("✅ Долг закрыт");
        return;
      }
    }

    if (data === "link") {
      const r = await renderLinkWho(chatId);
      await editCurrent(ctx, r.text, r.keyboard);
      await answer();
      return;
    }

    if (data.startsWith("lnk:")) {
      const rest = data.slice(4);
      if (rest.startsWith("who:")) {
        const whoId = parseInt(rest.split(":")[1], 10);
        const r = await renderLinkPayer(chatId, whoId);
        await editCurrent(ctx, r.text, r.keyboard);
        await answer();
        return;
      }
      if (rest.startsWith("payer:")) {
        const [, whoS, payerS] = rest.split(":");
        const whoId = parseInt(whoS, 10);
        const payerId = parseInt(payerS, 10);
        const members = await listMembers(chatId);
        const ids = new Set(members.map((m) => m.user_id));
        if (ids.has(whoId) && ids.has(payerId) && whoId !== payerId) {
          await setLink(chatId, whoId, payerId);
          const r = await renderLinkWho(chatId);
          await editCurrent(ctx, r.text, r.keyboard);
          await answer("✅ Привязка сохранена");
          return;
        }
        await answer("Некорректный выбор.", true);
        return;
      }
      if (rest.startsWith("off:")) {
        const whoId = parseInt(rest.split(":")[1], 10);
        await setLink(chatId, whoId, null);
        const r = await renderLinkWho(chatId);
        await editCurrent(ctx, r.text, r.keyboard);
        await answer("Привязка снята");
        return;
      }
    }

    await answer();
  });

  return bot;
}
