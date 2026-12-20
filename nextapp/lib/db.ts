// Neon Postgres data layer. Port of store.py semantics:
// - one bank per chat, max 5 members
// - expense split equally, linked member's share redirected to his payer
// - settlement = gift payment: debtor += amount, creditors -= allocations

import { neon } from "@neondatabase/serverless";
import { fetchRates, RatesUnavailable } from "./money";

let client: ReturnType<typeof neon> | null = null;

export function sql() {
  if (!client) {
    const url = process.env.DATABASE_URL;
    if (!url) throw new Error("DATABASE_URL не задан");
    client = neon(url);
  }
  return client;
}

// Tagged-template helper with a simple rows return type.
function q(strings: TemplateStringsArray, ...values: unknown[]): Promise<any[]> {
  return sql()(strings, ...values) as unknown as Promise<any[]>;
}

export interface Member {
  user_id: number;
  username: string | null;
  display_name: string;
  currency: string;
  link_payer: number | null;
}

export const MAX_MEMBERS = (() => {
  const n = parseInt(process.env.MAX_MEMBERS || "5", 10);
  return Number.isFinite(n) && n > 0 ? n : 5;
})();

const num = (v: unknown) => Number(v ?? 0);

function toMember(row: any): Member | null {
  if (!row) return null;
  return {
    user_id: num(row.user_id),
    username: row.username ?? null,
    display_name: row.display_name ?? "",
    currency: row.currency || "USD",
    link_payer: row.link_payer == null ? null : num(row.link_payer),
  };
}

export function memberLabel(m: Member): string {
  if (m.username) return "@" + m.username;
  return m.display_name || String(m.user_id);
}

// ---- banks -------------------------------------------------------------
export async function ensureBank(chatId: number, title?: string | null) {
  if (title) {
    await q`INSERT INTO banks(chat_id, title) VALUES (${chatId}, ${title})
      ON CONFLICT (chat_id) DO UPDATE SET title = EXCLUDED.title`;
  } else {
    await q`INSERT INTO banks(chat_id) VALUES (${chatId}) ON CONFLICT (chat_id) DO NOTHING`;
  }
}

export async function getBank(chatId: number) {
  const rows = await q`SELECT chat_id, title, panel_message_id, created_at
    FROM banks WHERE chat_id = ${chatId}`;
  return rows[0] ?? null;
}

export async function setPanelMessageId(chatId: number, messageId: number) {
  await q`UPDATE banks SET panel_message_id = ${messageId} WHERE chat_id = ${chatId}`;
}

export async function getAccessCodeHash(chatId: number): Promise<string | null> {
  const rows = await q`SELECT access_code_hash FROM banks WHERE chat_id = ${chatId}`;
  return rows[0]?.access_code_hash ?? null;
}

export async function setAccessCodeHash(chatId: number, hash: string) {
  await q`UPDATE banks SET access_code_hash = ${hash} WHERE chat_id = ${chatId}`;
}

// ---- members -----------------------------------------------------------
export async function listMembers(chatId: number): Promise<Member[]> {
  const rows = await q`SELECT * FROM members WHERE chat_id = ${chatId}
    ORDER BY joined_at, user_id`;
  return rows.map(toMember).filter(Boolean) as Member[];
}

export async function getMember(chatId: number, userId: number): Promise<Member | null> {
  const rows = await q`SELECT * FROM members WHERE chat_id = ${chatId} AND user_id = ${userId}`;
  return toMember(rows[0]);
}

export class BankFullError extends Error {}

export async function joinMember(
  chatId: number,
  userId: number,
  username: string | null,
  displayName: string
): Promise<{ member: Member; created: boolean }> {
  const existing = await getMember(chatId, userId);
  if (existing) {
    await q`UPDATE members SET username = ${username}, display_name = ${displayName}
      WHERE chat_id = ${chatId} AND user_id = ${userId}`;
    return { member: (await getMember(chatId, userId))!, created: false };
  }
  const count = (await listMembers(chatId)).length;
  if (count >= MAX_MEMBERS) {
    throw new BankFullError(`В банке уже ${MAX_MEMBERS} человек. Кто-то должен выйти.`);
  }
  await q`INSERT INTO members(chat_id, user_id, username, display_name, currency)
    VALUES (${chatId}, ${userId}, ${username}, ${displayName}, 'USD')`;
  return { member: (await getMember(chatId, userId))!, created: true };
}

export async function removeMember(chatId: number, userId: number) {
  await q`DELETE FROM members WHERE chat_id = ${chatId} AND user_id = ${userId}`;
  await q`UPDATE members SET link_payer = NULL WHERE chat_id = ${chatId} AND link_payer = ${userId}`;
}

export async function setCurrency(chatId: number, userId: number, code: string) {
  await q`UPDATE members SET currency = ${code} WHERE chat_id = ${chatId} AND user_id = ${userId}`;
}

export async function setLink(chatId: number, memberId: number, payerId: number | null) {
  await q`UPDATE members SET link_payer = ${payerId} WHERE chat_id = ${chatId} AND user_id = ${memberId}`;
}

// ---- rates cache ---------------------------------------------------------
export async function getRatesCached(maxAgeSec = 12 * 3600): Promise<Record<string, number> | null> {
  const rows = await q`SELECT rates_json, fetched_at FROM rates_cache WHERE id = 1`;
  const row = rows[0];
  if (!row) return null;
  const age = Date.now() / 1000 - new Date(row.fetched_at).getTime() / 1000;
  if (age > maxAgeSec) return null;
  return JSON.parse(row.rates_json);
}

export async function getRatesAny(): Promise<Record<string, number> | null> {
  const rows = await q`SELECT rates_json FROM rates_cache WHERE id = 1`;
  return rows[0] ? JSON.parse(rows[0].rates_json) : null;
}

export async function getRates(required = false): Promise<Record<string, number>> {
  const fresh = await getRatesCached();
  if (fresh) return fresh;
  try {
    const rates = await fetchRates();
    await q`INSERT INTO rates_cache(id, rates_json, fetched_at) VALUES (1, ${JSON.stringify(rates)}, now())
      ON CONFLICT (id) DO UPDATE SET rates_json = EXCLUDED.rates_json, fetched_at = now()`;
    return rates;
  } catch {
    const any = await getRatesAny();
    if (any) return any;
    if (required) throw new RatesUnavailable("rates unavailable");
    return { USD: 1.0 };
  }
}

// ---- pure helpers (exported for tests) -----------------------------------
export function computeAllocations(
  balances: Record<number, number>,
  amount: number
): [number, number][] {
  const creditors = Object.entries(balances)
    .map(([uid, bal]) => [Number(uid), bal] as [number, number])
    .filter(([, bal]) => bal > 0)
    .sort((a, b) => b[1] - a[1]);
  const total = creditors.reduce((s, [, b]) => s + b, 0);
  if (total <= 0 || amount <= 0) return [];
  const capped = Math.min(amount, total);
  const allocs = creditors.map(([uid, bal]) => {
    const exact = capped * bal;
    const cents = Math.min(Math.floor(exact / total), bal);
    return { uid, cents, rem: exact % total };
  });
  let leftover = capped - allocs.reduce((s, a) => s + a.cents, 0);
  allocs.sort((a, b) => b.rem - a.rem);
  let i = 0;
  while (leftover > 0 && allocs.length) {
    allocs[i % allocs.length].cents += 1;
    leftover -= 1;
    i += 1;
  }
  return allocs.filter((a) => a.cents > 0).map((a) => [a.uid, a.cents]);
}

export function simplifyDebts(
  balances: Record<number, number>
): [number, number, number][] {
  const creditors = new Map(
    Object.entries(balances)
      .map(([k, v]) => [Number(k), v] as [number, number])
      .filter(([, v]) => v > 0)
  );
  const debtors = new Map(
    Object.entries(balances)
      .map(([k, v]) => [Number(k), -v] as [number, number])
      .filter(([, v]) => v > 0)
  );
  const transfers: [number, number, number][] = [];
  while (creditors.size && debtors.size) {
    const creditor = [...creditors.entries()].sort((a, b) => b[1] - a[1])[0];
    const debtor = [...debtors.entries()].sort((a, b) => b[1] - a[1])[0];
    const cents = Math.min(creditor[1], debtor[1]);
    if (cents <= 0) break;
    transfers.push([debtor[0], creditor[0], cents]);
    creditors.set(creditor[0], creditor[1] - cents);
    debtors.set(debtor[0], debtor[1] - cents);
    if (creditors.get(creditor[0])! <= 0) creditors.delete(creditor[0]);
    if (debtors.get(debtor[0])! <= 0) debtors.delete(debtor[0]);
  }
  return transfers;
}

// ---- expenses / balances -------------------------------------------------
export async function balances(chatId: number): Promise<Record<number, number>> {
  const result: Record<number, number> = {};
  for (const m of await listMembers(chatId)) result[m.user_id] = 0;
  const expenses = await q`SELECT id, kind, payer, debtor, amount_base
    FROM expenses WHERE chat_id = ${chatId}`;
  const settlementIds = new Set<number>();
  for (const row of expenses) {
    if (row.kind === "expense") {
      const payer = num(row.payer);
      result[payer] = (result[payer] ?? 0) + num(row.amount_base);
    } else if (row.kind === "settlement") {
      settlementIds.add(num(row.id));
      const debtor = num(row.debtor);
      result[debtor] = (result[debtor] ?? 0) + num(row.amount_base);
    }
  }
  if (settlementIds.size) {
    const allocs = await q`SELECT creditor, cents FROM settlement_allocations
      WHERE chat_id = ${chatId}`;
    for (const a of allocs) {
      const creditor = num(a.creditor);
      result[creditor] = (result[creditor] ?? 0) - num(a.cents);
    }
  }
  const shares = await q`SELECT debtor, SUM(cents)::bigint AS total FROM shares
    WHERE chat_id = ${chatId} GROUP BY debtor`;
  for (const s of shares) {
    const debtor = num(s.debtor);
    result[debtor] = (result[debtor] ?? 0) - num(s.total);
  }
  return result;
}

export async function addExpense(
  chatId: number,
  payer: number,
  addedBy: number,
  title: string,
  amountMinor: number,
  currency: string,
  amountBase: number
): Promise<number> {
  const members = await listMembers(chatId);
  if (!members.length) throw new Error("no members");
  const memberIds = new Set(members.map((m) => m.user_id));
  const n = members.length;
  const baseShare = Math.floor(amountBase / n);
  const remainder = amountBase - baseShare * n;
  const shares = new Map<number, number>();
  members.forEach((m, i) => {
    let effective = m.user_id;
    if (m.link_payer && m.link_payer !== m.user_id && memberIds.has(m.link_payer)) {
      effective = m.link_payer;
    }
    const cents = baseShare + (i < remainder ? 1 : 0);
    shares.set(effective, (shares.get(effective) ?? 0) + cents);
  });
  const inserted = await q`INSERT INTO expenses(chat_id, kind, title, payer, added_by,
      amount_minor, currency, amount_base)
    VALUES (${chatId}, 'expense', ${title}, ${payer}, ${addedBy}, ${amountMinor}, ${currency}, ${amountBase})
    RETURNING id`;
  const expenseId = num(inserted[0].id);
  for (const [debtor, cents] of shares) {
    if (cents) {
      await q`INSERT INTO shares(expense_id, chat_id, debtor, cents)
        VALUES (${expenseId}, ${chatId}, ${debtor}, ${cents})`;
    }
  }
  return expenseId;
}

export async function addSettlement(
  chatId: number,
  payer: number,
  debtor: number,
  amountBase: number
): Promise<number> {
  const current = await balances(chatId);
  const debt = -(current[debtor] ?? 0);
  if (debt <= 0) throw new Error("У этого участника нет долга");
  const amount = Math.min(Math.trunc(amountBase), debt);
  const allocations = computeAllocations(current, amount);
  const inserted = await q`INSERT INTO expenses(chat_id, kind, title, payer, debtor,
      amount_minor, currency, amount_base)
    VALUES (${chatId}, 'settlement', 'Закрытие долга', ${payer}, ${debtor}, ${amount}, 'USD', ${amount})
    RETURNING id`;
  const expenseId = num(inserted[0].id);
  for (const [creditor, cents] of allocations) {
    await q`INSERT INTO settlement_allocations(expense_id, chat_id, creditor, cents)
      VALUES (${expenseId}, ${chatId}, ${creditor}, ${cents})`;
  }
  return expenseId;
}

export async function totalExpensesBase(chatId: number): Promise<number> {
  const rows = await q`SELECT COALESCE(SUM(amount_base), 0)::bigint AS t FROM expenses
    WHERE chat_id = ${chatId} AND kind = 'expense'`;
  return num(rows[0]?.t);
}

export async function history(chatId: number, limit = 8, offset = 0) {
  const rows = await q`SELECT * FROM expenses WHERE chat_id = ${chatId}
    ORDER BY id DESC LIMIT ${limit} OFFSET ${offset}`;
  return rows.map((r: any) => ({
    ...r,
    id: num(r.id),
    payer: r.payer == null ? null : num(r.payer),
    debtor: r.debtor == null ? null : num(r.debtor),
    amount_minor: r.amount_minor == null ? null : num(r.amount_minor),
    amount_base: r.amount_base == null ? null : num(r.amount_base),
    created_at: Math.floor(new Date(r.created_at).getTime() / 1000),
  }));
}

export async function historyCount(chatId: number): Promise<number> {
  const rows = await q`SELECT COUNT(*)::bigint AS c FROM expenses WHERE chat_id = ${chatId}`;
  return num(rows[0]?.c);
}

// ---- bot drafts (serverless-safe FSM) --------------------------------------
export async function setDraft(chatId: number, userId: number, kind: string, payload: unknown) {
  await q`INSERT INTO bot_drafts(chat_id, user_id, kind, payload)
    VALUES (${chatId}, ${userId}, ${kind}, ${JSON.stringify(payload)}::jsonb)
    ON CONFLICT (chat_id, user_id, kind) DO UPDATE SET payload = EXCLUDED.payload, created_at = now()`;
}

export async function getDraft<T = any>(chatId: number, userId: number, kind: string): Promise<T | null> {
  const rows = await q`SELECT payload FROM bot_drafts
    WHERE chat_id = ${chatId} AND user_id = ${userId} AND kind = ${kind}`;
  const row = rows[0];
  if (!row) return null;
  return (typeof row.payload === "string" ? JSON.parse(row.payload) : row.payload) as T;
}

export async function deleteDraft(chatId: number, userId: number, kind: string) {
  await q`DELETE FROM bot_drafts WHERE chat_id = ${chatId} AND user_id = ${userId} AND kind = ${kind}`;
}
