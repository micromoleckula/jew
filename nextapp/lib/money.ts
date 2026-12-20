// Money parsing/formatting/conversion. Port of money.py.
// Canonical money is USD cents locked at expense creation time.

export const CURRENCIES: Record<string, string> = {
  USD: "$",
  EUR: "\u20ac",
  GEL: "\u20be",
  UAH: "\u20b4",
};

const ALIASES: Record<string, string[]> = {
  USD: ["USD", "$", "\u0434\u043e\u043b\u043b"],
  EUR: ["EUR", "\u20ac", "\u0435\u0432\u0440\u043e"],
  GEL: ["GEL", "\u20be", "\u043b\u0430\u0440\u0438"],
  UAH: ["UAH", "\u20b4", "\u0433\u0440\u043d", "\u0433\u0440\u0438\u0432\u043d\u044c\u043d"],
};

const NUM_RE = /\d{1,3}(?:[ \u00a0]\d{3})+(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?/g;

export class RatesUnavailable extends Error {}

export async function fetchRates(): Promise<Record<string, number>> {
  let data: any;
  try {
    const res = await fetch("https://open.er-api.com/v6/latest/USD", {
      headers: { "User-Agent": "jewish-bot/1.0" },
      cache: "no-store",
    });
    data = await res.json();
  } catch (e) {
    throw new RatesUnavailable(String(e));
  }
  if (data?.result !== "success") throw new RatesUnavailable("rates api error");
  const out: Record<string, number> = {};
  for (const code of Object.keys(CURRENCIES)) {
    const v = Number(data.rates?.[code]);
    if (v > 0) out[code] = v;
  }
  if (Object.keys(out).length < Object.keys(CURRENCIES).length) {
    throw new RatesUnavailable("incomplete rates");
  }
  return out;
}

export function toBaseCents(minor: number, code: string, rates: Record<string, number>): number {
  const rate = rates[code];
  if (!rate) throw new RatesUnavailable(code);
  return Math.round(minor / rate);
}

export function fromBaseCents(cents: number, code: string, rates: Record<string, number>): number {
  const rate = rates[code];
  if (!rate) throw new RatesUnavailable(code);
  return Math.round(cents * rate);
}

export function parseToMinor(s: string): number {
  let text = s.replace(/[\s\u00a0]/g, "");
  if (text.includes(",") && text.includes(".")) {
    if (text.lastIndexOf(",") > text.lastIndexOf(".")) {
      text = text.replace(/\./g, "").replace(",", ".");
    } else {
      text = text.replace(/,/g, "");
    }
  } else if (text.includes(",")) {
    text = text.replace(",", ".");
  }
  const [wholeRaw, fracRaw = ""] = text.split(".");
  const whole = parseInt(wholeRaw || "0", 10);
  if (Number.isNaN(whole)) throw new Error("bad amount");
  let minor = whole * 100 + parseInt((fracRaw + "00").slice(0, 2) || "0", 10);
  if (fracRaw.length > 2 && fracRaw[2] >= "5") minor += 1;
  return minor;
}

type Span = [number, number];

function findAmount(text: string): { span: Span; value: string } | null {
  const matches = [...text.matchAll(NUM_RE)];
  const last = matches[matches.length - 1];
  if (!last || last.index === undefined) return null;
  return { span: [last.index, last.index + last[0].length], value: last[0] };
}

function findCurrency(
  text: string,
  amountSpan: Span | null
): { code: string; span: Span } | null {
  const lower = text.toLowerCase();
  const candidates: { code: string; span: Span }[] = [];
  for (const [code, aliases] of Object.entries(ALIASES)) {
    for (const alias of aliases) {
      const needle = alias.toLowerCase();
      let idx = lower.indexOf(needle);
      while (idx !== -1) {
        candidates.push({ code, span: [idx, idx + needle.length] });
        idx = lower.indexOf(needle, idx + 1);
      }
    }
  }
  if (!candidates.length) return null;
  const distance = (span: Span) => {
    if (!amountSpan) return 0;
    const [a, b] = span;
    const [x, y] = amountSpan;
    if (a <= y && x <= b) return 0;
    return Math.min(Math.abs(a - y), Math.abs(x - b));
  };
  candidates.sort((x, y) => distance(x.span) - distance(y.span));
  return candidates[0];
}

function stripSpans(text: string, spans: Span[]): string {
  const sorted = [...spans].sort((a, b) => a[0] - b[0]);
  let out = "";
  let last = 0;
  for (const [a, b] of sorted) {
    out += text.slice(last, a);
    last = Math.max(last, b);
  }
  out += text.slice(last);
  return out;
}

export function parseExpenseText(
  text: string,
  defaultCurrency = "USD"
): { title: string; minor: number; currency: string } {
  const trimmed = (text || "").trim();
  const amount = findAmount(trimmed);
  if (!amount) throw new Error("Не нашёл сумму. Пример: Продукты 120 GEL");
  const cur = findCurrency(trimmed, amount.span);
  const currency = cur
    ? cur.code
    : defaultCurrency in CURRENCIES
      ? defaultCurrency
      : "USD";
  const minor = parseToMinor(amount.value);
  if (minor <= 0) throw new Error("Сумма должна быть больше нуля");
  const spans: Span[] = [amount.span];
  if (cur) spans.push(cur.span);
  let title = stripSpans(trimmed, spans)
    .replace(/\s+/g, " ")
    .replace(/^[\s\u2014\u2013\-;:,.|()]+|[\s\u2014\u2013\-;:,.|()]+$/g, "");
  if (!title) throw new Error("Не нашёл название. Пример: Продукты 120 GEL");
  return { title, minor, currency };
}

export function parseSimpleAmount(
  text: string,
  defaultCurrency = "USD"
): { minor: number; currency: string } {
  const amount = findAmount((text || "").trim());
  if (!amount) throw new Error("Не нашёл сумму. Пример: 45 или 45 $");
  const cur = findCurrency(text, amount.span);
  const currency = cur
    ? cur.code
    : defaultCurrency in CURRENCIES
      ? defaultCurrency
      : "USD";
  const minor = parseToMinor(amount.value);
  if (minor <= 0) throw new Error("Сумма должна быть больше нуля");
  return { minor, currency };
}

export function formatMoney(minor: number, code: string): string {
  const symbol = CURRENCIES[code] || code;
  const sign = minor < 0 ? "-" : "";
  const v = Math.abs(Math.trunc(minor));
  const whole = String(Math.floor(v / 100)).replace(/\B(?=(\d{3})+(?!\d))/g, " ");
  return `${sign}${whole},${String(v % 100).padStart(2, "0")} ${symbol}`;
}

export function formatSigned(minor: number, code: string): string {
  return minor > 0 ? "+" + formatMoney(minor, code) : formatMoney(minor, code);
}
