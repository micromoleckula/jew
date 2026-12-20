import { NextResponse } from "next/server";
import {
  assertChatMatches,
  authenticate,
  createSessionToken,
  hashAccessCode,
  HttpError,
  verifyAccessCode,
} from "@/lib/auth";
import {
  addExpense,
  addSettlement,
  balances as getBalances,
  BankFullError,
  ensureBank,
  getAccessCodeHash,
  getBank,
  getMember,
  getRates,
  joinMember,
  listMembers,
  memberLabel,
  removeMember,
  setAccessCodeHash,
  setCurrency,
  setLink,
} from "@/lib/db";
import { CURRENCIES, parseToMinor, RatesUnavailable, toBaseCents } from "@/lib/money";

export const dynamic = "force-dynamic";

function requireMember(member: unknown) {
  if (!member) throw new HttpError(403, "Сначала вступи в банк");
}

async function memberOr403(chatId: number, userId: number) {
  const member = await getMember(chatId, userId);
  requireMember(member);
  return member!;
}

function amountToBase(body: any): Promise<number> {
  const currency = String(body.currency || "USD").toUpperCase();
  if (!(currency in CURRENCIES)) throw new HttpError(400, "Неподдерживаемая валюта");
  const minor = parseToMinor(String(body.amount ?? "").replace(/\s/g, ""));
  if (!Number.isFinite(minor) || minor <= 0) {
    throw new HttpError(400, "Сумма должна быть больше нуля");
  }
  return getRates(true)
    .then((rates) => toBaseCents(minor, currency, rates))
    .catch((e) => {
      if (e instanceof RatesUnavailable) throw new HttpError(503, "Курсы валют временно недоступны");
      throw e;
    });
}

export async function POST(req: Request) {
  try {
    const body = await req.json().catch(() => null);
    if (!body || typeof body !== "object") throw new HttpError(400, "Некорректный JSON");
    const chatId = parseInt(String(body.chat_id ?? ""), 10);
    if (!Number.isFinite(chatId)) throw new HttpError(400, "Не указан chat_id");
    const action = String(body.action || "");

    // ---- standalone browser login (no Telegram auth; the access code is
    // the credential, then we issue a signed session cookie) -------------
    if (action === "access_info" || action === "web_login" || action === "logout") {
      const secure =
        req.headers.get("x-forwarded-proto") === "https" || new URL(req.url).protocol === "https:";
      const cookieBase = `jewish_session=`;
      const cookieAttrs = `HttpOnly; Path=/; SameSite=Lax${secure ? "; Secure" : ""}`;
      if (action === "logout") {
        const res = NextResponse.json({ ok: true });
        res.headers.set("Set-Cookie", `${cookieBase}; ${cookieAttrs}; Max-Age=0`);
        return res;
      }
      const stored = await getAccessCodeHash(chatId);
      if (!stored) {
        throw new HttpError(
          400,
          "Код доступа для этого банка не задан. Его ставит любой участник в Telegram WebView: Балансы → Код доступа"
        );
      }
      if (!verifyAccessCode(String(body.code || ""), stored)) {
        throw new HttpError(400, "Неверный код доступа");
      }
      if (action === "access_info") {
        const bank = await getBank(chatId);
        const members = await listMembers(chatId);
        return NextResponse.json({
          ok: true,
          bank_title: bank?.title || "Общий банк",
          members: members.map((m) => ({ id: m.user_id, name: memberLabel(m) })),
        });
      }
      // web_login
      let userId: number;
      if (body.join) {
        const name = String(body.name || "").trim().slice(0, 60);
        if (!name) throw new HttpError(400, "Укажи своё имя");
        userId = -(100000000 + Math.floor(Math.random() * 899999999));
        let tries = 0;
        while ((await getMember(chatId, userId)) && tries++ < 5) {
          userId = -(100000000 + Math.floor(Math.random() * 899999999));
        }
        try {
          await joinMember(chatId, userId, null, name);
        } catch (e) {
          if (e instanceof BankFullError) throw new HttpError(400, e.message);
          throw e;
        }
      } else {
        userId = parseInt(String(body.user_id ?? ""), 10);
        if (!Number.isFinite(userId) || !(await getMember(chatId, userId))) {
          throw new HttpError(400, "Выбери себя в списке участников");
        }
      }
      const token = createSessionToken(userId, chatId);
      const res = NextResponse.json({ ok: true, user_id: userId });
      res.headers.set("Set-Cookie", `${cookieBase}${token}; ${cookieAttrs}; Max-Age=${30 * 86400}`);
      return res;
    }

    const auth = authenticate(req);
    assertChatMatches(auth, chatId);
    const userId = auth.user.id;

    if (action === "join") {
      const name = `${auth.user.first_name || ""} ${auth.user.last_name || ""}`.trim();
      await ensureBank(chatId, body.chat_title ?? auth.chat?.title ?? null);
      try {
        await joinMember(chatId, userId, auth.user.username ?? null, name || String(userId));
      } catch (e) {
        if (e instanceof BankFullError) throw new HttpError(400, e.message);
        throw e;
      }
      return NextResponse.json({ ok: true });
    }

    await memberOr403(chatId, userId);

    if (action === "set_code") {
      const code = String(body.code || "").trim();
      if (!/^\d{4,8}$/.test(code)) {
        throw new HttpError(400, "Код доступа — от 4 до 8 цифр");
      }
      await setAccessCodeHash(chatId, hashAccessCode(code));
      return NextResponse.json({ ok: true });
    }

    if (action === "expense") {
      const title = String(body.title || "").trim().slice(0, 120);
      if (!title) throw new HttpError(400, "Укажи название траты");
      const currency = String(body.currency || "USD").toUpperCase();
      if (!(currency in CURRENCIES)) throw new HttpError(400, "Неподдерживаемая валюта");
      const minor = parseToMinor(String(body.amount ?? "").replace(/\s/g, ""));
      if (!Number.isFinite(minor) || minor <= 0) {
        throw new HttpError(400, "Сумма должна быть больше нуля");
      }
      const payerId = body.payer_id == null ? userId : parseInt(String(body.payer_id), 10);
      if (!Number.isFinite(payerId) || !(await getMember(chatId, payerId))) {
        throw new HttpError(400, "Плательщик должен быть участником банка");
      }
      let amountBase: number;
      try {
        amountBase = toBaseCents(minor, currency, await getRates(true));
      } catch (e) {
        if (e instanceof RatesUnavailable) throw new HttpError(503, "Курсы валют временно недоступны");
        throw e;
      }
      const expenseId = await addExpense(chatId, payerId, userId, title, minor, currency, amountBase);
      return NextResponse.json({ ok: true, expense_id: expenseId });
    }

    if (action === "settle") {
      const debtorId = parseInt(String(body.debtor_id ?? ""), 10);
      const payerId = parseInt(String(body.payer_id ?? ""), 10);
      if (!Number.isFinite(debtorId) || !Number.isFinite(payerId)) {
        throw new HttpError(400, "Выбери, чей долг и кто платит");
      }
      if (!(await getMember(chatId, debtorId)) || !(await getMember(chatId, payerId))) {
        throw new HttpError(400, "Участник не найден в банке");
      }
      const debt = -((await getBalances(chatId))[debtorId] ?? 0);
      if (debt <= 0) throw new HttpError(400, "У этого участника нет долга");
      let amountBase: number;
      if (body.full) {
        amountBase = debt;
      } else {
        amountBase = await amountToBase(body);
        if (amountBase > debt) throw new HttpError(400, "Сумма больше долга");
      }
      await addSettlement(chatId, payerId, debtorId, amountBase);
      return NextResponse.json({ ok: true });
    }

    if (action === "link") {
      const whoId = parseInt(String(body.who_id ?? ""), 10);
      if (!Number.isFinite(whoId) || !(await getMember(chatId, whoId))) {
        throw new HttpError(400, "Участник не найден в банке");
      }
      let payerId: number | null = null;
      if (body.payer_id != null) {
        payerId = parseInt(String(body.payer_id), 10);
        if (!Number.isFinite(payerId) || payerId === whoId || !(await getMember(chatId, payerId))) {
          throw new HttpError(400, "Плательщик должен быть другим участником банка");
        }
      }
      await setLink(chatId, whoId, payerId);
      return NextResponse.json({ ok: true });
    }

    if (action === "currency") {
      const code = String(body.code || "").toUpperCase();
      if (!(code in CURRENCIES)) throw new HttpError(400, "Неподдерживаемая валюта");
      await setCurrency(chatId, userId, code);
      return NextResponse.json({ ok: true });
    }

    if (action === "leave") {
      if (((await getBalances(chatId))[userId] ?? 0) !== 0) {
        throw new HttpError(400, "Выйти можно только при нулевом балансе");
      }
      await removeMember(chatId, userId);
      return NextResponse.json({ ok: true });
    }

    throw new HttpError(404, "Неизвестное действие");
  } catch (e) {
    if (e instanceof HttpError) {
      return NextResponse.json({ error: e.message }, { status: e.status });
    }
    return NextResponse.json({ error: String(e) }, { status: 500 });
  }
}
