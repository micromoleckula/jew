import { NextResponse } from "next/server";
import { assertChatMatches, authenticate, HttpError } from "@/lib/auth";
import {
  balances as getBalances,
  ensureBank,
  getBank,
  getMember,
  getRates,
  history,
  listMembers,
  MAX_MEMBERS,
  memberLabel,
  simplifyDebts,
  totalExpensesBase,
} from "@/lib/db";

export const dynamic = "force-dynamic";

export async function GET(req: Request) {
  try {
    const auth = authenticate(req);
    const chatId = parseInt(new URL(req.url).searchParams.get("chat_id") || "", 10);
    if (!Number.isFinite(chatId)) throw new HttpError(400, "Не указан chat_id");
    assertChatMatches(auth, chatId);

    await ensureBank(chatId, auth.chat?.title ?? null);
    const bank = await getBank(chatId);
    const members = await listMembers(chatId);
    const userId = auth.user.id;
    const member = await getMember(chatId, userId);
    const rates = await getRates(false);

    const base: Record<string, unknown> = {
      chat_id: chatId,
      bank_title: bank?.title || "Общий банк",
      member_count: members.length,
      max_members: MAX_MEMBERS,
      rates,
      is_member: member !== null,
    };
    if (!member) {
      return NextResponse.json({ ...base, viewer: { id: userId } });
    }

    const bals = await getBalances(chatId);
    const names = new Map(members.map((m) => [m.user_id, memberLabel(m)]));
    const memberRows = members.map((m) => ({
      id: m.user_id,
      name: names.get(m.user_id),
      balance_base: bals[m.user_id] ?? 0,
      link_payer: m.link_payer,
    }));
    const hist = await history(chatId, 20, 0);
    const transfers = simplifyDebts(bals).map(([d, c, v]) => ({
      from_id: d,
      from_name: names.get(d) ?? String(d),
      to_id: c,
      to_name: names.get(c) ?? String(c),
      amount_base: v,
    }));

    return NextResponse.json({
      ...base,
      viewer: {
        id: userId,
        currency: member.currency || "USD",
        link_payer: member.link_payer,
      },
      members: memberRows,
      total_base: await totalExpensesBase(chatId),
      transfers,
      history: hist.map((r: any) => ({
        id: r.id,
        kind: r.kind,
        title: r.title,
        payer_id: r.payer,
        payer_name: names.get(r.payer) ?? String(r.payer),
        debtor_id: r.debtor,
        debtor_name: r.debtor ? (names.get(r.debtor) ?? String(r.debtor)) : "",
        amount_minor: r.amount_minor,
        currency: r.currency,
        amount_base: r.amount_base,
        created_at: r.created_at,
      })),
    });
  } catch (e) {
    if (e instanceof HttpError) {
      return NextResponse.json({ error: e.message }, { status: e.status });
    }
    return NextResponse.json({ error: String(e) }, { status: 500 });
  }
}
