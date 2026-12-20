// Telegram WebApp initData validation (HMAC-SHA256 against the bot token).

import crypto from "node:crypto";

export class HttpError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

export interface TgUser {
  id: number;
  first_name?: string;
  last_name?: string;
  username?: string;
  [k: string]: unknown;
}

export interface AuthedUser {
  user: TgUser;
  chat: { id: number; title?: string; [k: string]: unknown } | null;
}

const MAX_AGE_SEC = 24 * 3600;

export function validateInitData(initData: string, token: string): AuthedUser | null {
  if (!initData || !token) return null;
  const params = new URLSearchParams(initData);
  const receivedHash = params.get("hash");
  if (!receivedHash) return null;
  params.delete("hash");
  const entries = [...params.entries()].sort(([a], [b]) => (a < b ? -1 : 1));
  const dataCheck = entries.map(([k, v]) => `${k}=${v}`).join("\n");
  const secret = crypto.createHmac("sha256", "WebAppData").update(token).digest();
  const calculated = crypto.createHmac("sha256", secret).update(dataCheck).digest("hex");
  const a = Buffer.from(calculated);
  const b = Buffer.from(receivedHash);
  if (a.length !== b.length || !crypto.timingSafeEqual(a, b)) return null;
  try {
    const authDate = parseInt(params.get("auth_date") || "0", 10);
    if (Math.abs(Date.now() / 1000 - authDate) > MAX_AGE_SEC) return null;
    const user = JSON.parse(params.get("user") || "{}") as TgUser;
    if (!user.id) return null;
    let chat: AuthedUser["chat"] = null;
    const rawChat = params.get("chat");
    if (rawChat) {
      try {
        chat = JSON.parse(rawChat);
      } catch {
        chat = null;
      }
    }
    return { user, chat };
  } catch {
    return null;
  }
}

// ---- standalone browser login (access code + signed session cookie) -----
export function sessionSecret(): string {
  return process.env.AUTH_SECRET || process.env.BOT_TOKEN || "";
}

export function hashAccessCode(code: string): string {
  const salt = crypto.randomBytes(16).toString("hex");
  const hash = crypto.scryptSync(code, salt, 32).toString("hex");
  return `${salt}:${hash}`;
}

export function verifyAccessCode(code: string, stored: string): boolean {
  const [salt, hash] = (stored || "").split(":");
  if (!salt || !hash) return false;
  const calc = crypto.scryptSync(code, salt, 32);
  const buf = Buffer.from(hash, "hex");
  return calc.length === buf.length && crypto.timingSafeEqual(calc, buf);
}

const SESSION_MAX_AGE = 30 * 86400;

export function createSessionToken(userId: number, chatId: number): string {
  const secret = sessionSecret();
  if (!secret) throw new HttpError(503, "Не задан AUTH_SECRET (или BOT_TOKEN) для входа с браузера");
  const payload = Buffer.from(
    JSON.stringify({ uid: userId, chat: chatId, exp: Math.floor(Date.now() / 1000) + SESSION_MAX_AGE })
  ).toString("base64url");
  const sig = crypto.createHmac("sha256", secret).update(payload).digest("hex");
  return `${payload}.${sig}`;
}

export function parseSessionToken(token: string): { userId: number; chatId: number } | null {
  const secret = sessionSecret();
  if (!secret || !token) return null;
  const [payload, sig] = token.split(".");
  if (!payload || !sig) return null;
  const calc = crypto.createHmac("sha256", secret).update(payload).digest("hex");
  const a = Buffer.from(calc);
  const b = Buffer.from(sig);
  if (a.length !== b.length || !crypto.timingSafeEqual(a, b)) return null;
  try {
    const data = JSON.parse(Buffer.from(payload, "base64url").toString("utf8"));
    if (!data.uid || !data.chat || data.exp < Math.floor(Date.now() / 1000)) return null;
    return { userId: Number(data.uid), chatId: Number(data.chat) };
  } catch {
    return null;
  }
}

function cookieValue(req: Request, name: string): string {
  const header = req.headers.get("cookie") || "";
  for (const part of header.split(";")) {
    const [k, ...rest] = part.trim().split("=");
    if (k === name) return rest.join("=");
  }
  return "";
}

export function authenticate(req: Request): AuthedUser {
  const initData = req.headers.get("x-telegram-init-data") || "";
  const token = process.env.BOT_TOKEN || "";
  if (initData) {
    const parsed = validateInitData(initData, token);
    if (!parsed) throw new HttpError(401, "Неподписанный запрос Telegram");
    return parsed;
  }
  const session = parseSessionToken(cookieValue(req, "jewish_session"));
  if (session) {
    return {
      user: { id: session.userId },
      chat: { id: session.chatId },
    };
  }
  const devId = req.headers.get("x-dev-user-id") || "";
  const expectedDev = process.env.WEBAPP_DEV_USER_ID || "";
  if (expectedDev && devId && devId === expectedDev) {
    return { user: { id: parseInt(devId, 10), first_name: "Dev" }, chat: null };
  }
  throw new HttpError(401, "Открой это в Telegram или войди кодом группы в браузере");
}

export function assertChatMatches(auth: AuthedUser, chatId: number) {
  if (auth.chat?.id && Number(auth.chat.id) !== chatId) {
    throw new HttpError(403, "Чат не совпадает с запуском Web App");
  }
}
