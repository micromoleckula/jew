"use client";

import { useCallback, useEffect, useRef, useState } from "react";

declare global {
  interface Window {
    Telegram?: any;
  }
}

interface MemberRow {
  id: number;
  name: string;
  balance_base: number;
  link_payer: number | null;
}
interface HistRow {
  id: number;
  kind: string;
  title: string | null;
  payer_id: number | null;
  payer_name: string;
  debtor_id: number | null;
  debtor_name: string;
  amount_minor: number | null;
  currency: string | null;
  amount_base: number | null;
  created_at: number;
}
interface BankState {
  chat_id: number;
  bank_title: string;
  member_count: number;
  max_members: number;
  rates: Record<string, number>;
  is_member: boolean;
  viewer: { id: number; currency?: string; link_payer?: number | null };
  members?: MemberRow[];
  total_base?: number;
  transfers?: { from_id: number; from_name: string; to_id: number; to_name: string; amount_base: number }[];
  history?: HistRow[];
}
interface UiState {
  expCurrency: string;
  expPayer: number | null;
  settleDebtor: number | null;
  settlePayer: number | null;
  settleMode: "full" | "custom";
  settleCurrency: string;
  linkWho: number | null;
  linkPayer: string;
}

const SYMBOLS: Record<string, string> = { USD: "$", EUR: "\u20ac", GEL: "\u20be", UAH: "\u20b4" };
const CODES = ["USD", "EUR", "GEL", "UAH"];

function fmtMinor(minor: number, code: string): string {
  const sign = minor < 0 ? "-" : "";
  const v = Math.abs(Math.round(minor));
  const whole = String(Math.floor(v / 100)).replace(/\B(?=(\d{3})+(?!\d))/g, " ");
  return `${sign}${whole},${String(v % 100).padStart(2, "0")} ${SYMBOLS[code] || code}`;
}

export default function Page() {
  const [S, setS] = useState<BankState | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [tab, setTab] = useState<"home" | "balances" | "debts" | "history">("home");
  const [chatId, setChatId] = useState<number | null>(null);
  const [expTitle, setExpTitle] = useState("");
  const [expAmount, setExpAmount] = useState("");
  const [settleAmount, setSettleAmount] = useState("");
  const [busy, setBusy] = useState(false);
  const [toastMsg, setToastMsg] = useState("");
  // standalone browser login (no Telegram)
  const [showLogin, setShowLogin] = useState(false);
  const [loginChatId, setLoginChatId] = useState("");
  const [loginCode, setLoginCode] = useState("");
  const [loginMembers, setLoginMembers] = useState<{ id: number; name: string }[] | null>(null);
  const [loginPick, setLoginPick] = useState<string>("");
  const [loginName, setLoginName] = useState("");
  const [loginError, setLoginError] = useState("");
  const [accessCodeInput, setAccessCodeInput] = useState("");
  const toastTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const [ui, setUi] = useState<UiState>({
    expCurrency: "USD",
    expPayer: null,
    settleDebtor: null,
    settlePayer: null,
    settleMode: "full",
    settleCurrency: "USD",
    linkWho: null,
    linkPayer: "",
  });

  const tg = typeof window !== "undefined" ? window.Telegram?.WebApp : undefined;

  const toast = useCallback((msg: string, ok = true) => {
    setToastMsg(msg);
    try {
      if (tg?.HapticFeedback) tg.HapticFeedback.notificationOccurred(ok ? "success" : "error");
    } catch {
      /* ignore */
    }
    if (toastTimer.current) clearTimeout(toastTimer.current);
    toastTimer.current = setTimeout(() => setToastMsg(""), 2600);
  }, [tg]);

  const api = useCallback(
    async (path: string, method = "GET", body?: Record<string, unknown>) => {
      const headers: Record<string, string> = { "Content-Type": "application/json" };
      const initData = (typeof window !== "undefined" && window.Telegram?.WebApp?.initData) || "";
      if (initData) headers["X-Telegram-Init-Data"] = initData;
      const devUser = new URLSearchParams(window.location.search).get("dev_user") || "";
      if (devUser) headers["X-Dev-User-Id"] = devUser;
      const res = await fetch(path, {
        method,
        headers,
        body: body ? JSON.stringify(body) : undefined,
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.error || `Ошибка ${res.status}`);
      return data;
    },
    []
  );

  const load = useCallback(async () => {
    const tgNow = typeof window !== "undefined" ? window.Telegram?.WebApp : undefined;
    const params = new URLSearchParams(window.location.search);
    const cid =
      parseInt(params.get("chat_id") || "", 10) ||
      tgNow?.initDataUnsafe?.chat?.id ||
      null;
    if (!cid) {
      if (!tgNow?.initData) {
        setShowLogin(true);
        setLoginChatId(params.get("chat_id") || "");
        return null;
      }
      throw new Error("Открой WebView из панели /jewish в групповом чате");
    }
    setChatId(cid);
    setLoginChatId(String(cid));
    setShowLogin(false);
    const state = (await api(`/api/state?chat_id=${cid}`)) as BankState;
    setS(state);
    if (state.is_member && state.viewer.currency) {
      setUi((prev) => {
        const next = { ...prev };
        if (next.expPayer === null) {
          next.expPayer = state.viewer.link_payer || state.viewer.id;
          next.settlePayer = state.viewer.id;
          next.expCurrency = state.viewer.currency!;
          next.settleCurrency = state.viewer.currency!;
        }
        const debtors = (state.members || []).filter((m) => m.balance_base < 0);
        if (!next.settleDebtor || !debtors.some((d) => d.id === next.settleDebtor)) {
          next.settleDebtor = debtors.length ? debtors[0].id : null;
        }
        next.linkWho = next.linkWho ?? state.viewer.id;
        return next;
      });
    }
    return state;
  }, [api]);

  useEffect(() => {
    if (tg) {
      try {
        tg.ready();
        tg.expand();
        tg.setHeaderColor?.("bg_color");
        tg.setBackgroundColor?.("bg_color");
        tg.disableVerticalSwipes?.();
        tg.requestFullscreen?.();
      } catch {
        /* older clients */
      }
    }
    load()
      .catch((e) => {
        if (!window.Telegram?.WebApp?.initData) {
          setShowLogin(true);
        } else {
          setError(e?.message || String(e));
        }
      })
      .finally(() => setLoading(false));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const cur = () => S?.viewer.currency || "USD";
  const fmtBase = (cents: number, code?: string) => {
    let c = code || cur();
    let rate = S?.rates?.[c];
    if (!rate) {
      c = "USD";
      rate = 1;
    }
    return fmtMinor(Math.round(cents * rate), c);
  };
  const fmtSigned = (cents: number, code?: string) =>
    (cents > 0 ? "+" : "") + fmtBase(cents, code);
  const memberName = (id: number | null | undefined) => {
    const m = (S?.members || []).find((x) => x.id === id);
    return m ? m.name : String(id ?? "");
  };
  const myBalance = () => (S?.members || []).find((m) => m.id === S?.viewer.id)?.balance_base ?? 0;

  function parseAmount(v: string): string | null {
    const t = v.trim().replace(/\s/g, "").replace(",", ".");
    if (!/^\d+(\.\d{1,2})?$/.test(t)) return null;
    return parseFloat(t) > 0 ? t : null;
  }

  async function guard(fn: () => Promise<void>, okMsg?: string) {
    setBusy(true);
    try {
      await fn();
      if (okMsg) toast(okMsg);
      await load();
    } catch (e: any) {
      toast(e?.message || String(e), false);
    } finally {
      setBusy(false);
    }
  }

  if (loading && !S) return <div className="center hint">Загружаю банк…</div>;
  if (error && !S) {
    return (
      <div className="card">
        ⚠️ {error}
        <div className="hint" style={{ marginTop: 8 }}>
          Открой именно кнопкой «🌐 Открыть WebView» на панели /jewish внутри Telegram.
        </div>
      </div>
    );
  }
  if (showLogin && !S) {
    const loginChatNum = parseInt(loginChatId, 10);
    const doAccessInfo = async () => {
      setLoginError("");
      if (!Number.isFinite(loginChatNum)) {
        setLoginError("Введи ID группы (отрицательное число из ссылки на чат)");
        return;
      }
      setBusy(true);
      try {
        const data = await api("/api/action", "POST", {
          action: "access_info",
          chat_id: loginChatNum,
          code: loginCode,
        });
        setLoginMembers(data.members || []);
        setLoginPick(data.members?.length ? String(data.members[0].id) : "new");
      } catch (e: any) {
        setLoginError(e?.message || String(e));
        setLoginMembers(null);
      } finally {
        setBusy(false);
      }
    };
    const doLogin = async () => {
      setLoginError("");
      if (loginPick === "new" && !loginName.trim()) {
        setLoginError("Укажи своё имя");
        return;
      }
      setBusy(true);
      try {
        await api("/api/action", "POST", {
          action: "web_login",
          chat_id: loginChatNum,
          code: loginCode,
          join: loginPick === "new",
          user_id: loginPick === "new" ? undefined : parseInt(loginPick, 10),
          name: loginPick === "new" ? loginName.trim() : undefined,
        });
        setShowLogin(false);
        setLoginMembers(null);
        await load();
      } catch (e: any) {
        setLoginError(e?.message || String(e));
      } finally {
        setBusy(false);
      }
    };
    return (
      <div className="card">
        <h1>💎 /jewish — вход с браузера</h1>
        <p className="hint">
          Работает и без Telegram: введи ID группы и код доступа (его задаёт любой участник в
          Telegram WebView: Балансы → Код доступа), затем выбери себя или вступи с именем.
        </p>
        <label className="field">
          ID группы
          <input
            type="text"
            value={loginChatId}
            onChange={(e) => setLoginChatId(e.target.value)}
            placeholder="-1001234567890"
            inputMode="text"
          />
        </label>
        <label className="field">
          Код доступа
          <input
            type="password"
            value={loginCode}
            onChange={(e) => setLoginCode(e.target.value)}
            placeholder="4–8 цифр"
            inputMode="numeric"
          />
        </label>
        {loginError && (
          <div className="hint neg" style={{ marginTop: 8 }}>
            ⚠️ {loginError}
          </div>
        )}
        <button className="primary" disabled={busy} onClick={doAccessInfo}>
          Продолжить
        </button>
        {loginMembers && (
          <>
            <label className="field">Кто ты?</label>
            <select value={loginPick} onChange={(e) => setLoginPick(e.target.value)}>
              {loginMembers.map((m) => (
                <option key={m.id} value={m.id}>
                  {m.name}
                </option>
              ))}
              <option value="new">Новый участник</option>
            </select>
            {loginPick === "new" && (
              <input
                type="text"
                value={loginName}
                onChange={(e) => setLoginName(e.target.value)}
                placeholder="Твоё имя"
                maxLength={60}
              />
            )}
            <button className="primary" disabled={busy} onClick={doLogin}>
              Войти
            </button>
          </>
        )}
      </div>
    );
  }

  if (!S) return null;

  if (!S.is_member) {
    return (
      <div className="card center">
        <h1>💎 /jewish — общий банк</h1>
        <p className="hint">
          «{S.bank_title}»: участников {S.member_count}/{S.max_members}. Вступи, чтобы делить траты.
        </p>
        <button
          className="primary"
          disabled={busy}
          onClick={() =>
            guard(async () => {
              const chatTitle = tg?.initDataUnsafe?.chat?.title;
              await api("/api/action", "POST", {
                action: "join",
                chat_id: chatId,
                chat_title: chatTitle,
              });
            }, "✅ Ты в банке")
          }
        >
          ✅ Вступить в общий банк
        </button>
      </div>
    );
  }

  const members = S.members || [];
  const bal = myBalance();
  const debtors = members.filter((m) => m.balance_base < 0);
  const whoId = ui.linkWho ?? S.viewer.id;
  const who = members.find((m) => m.id === whoId);
  const links = members.filter((m) => m.link_payer);
  const sorted = [...members].sort((a, b) => b.balance_base - a.balance_base);
  const settleDebtorRow = members.find((m) => m.id === ui.settleDebtor);

  const chipRow = (
    items: { id: string | number; label: string }[],
    active: string | number | null,
    onPick: (id: string) => void
  ) => (
    <div className="chips">
      {items.map((it) => (
        <button
          key={String(it.id)}
          type="button"
          className={`chip${String(it.id) === String(active) ? " active" : ""}`}
          onClick={() => onPick(String(it.id))}
        >
          {it.label}
        </button>
      ))}
    </div>
  );

  return (
    <main>
      <h1>{S.bank_title}</h1>
      <div className="hint">
        👥 {S.member_count}/{S.max_members} участников
      </div>

      <div className="card">
        <div className="hint">Твой баланс</div>
        <div className={`balance-big ${bal > 0 ? "pos" : bal < 0 ? "neg" : ""}`}>{fmtSigned(bal)}</div>
        <div className="hint">
          {bal > 0
            ? "Тебе должны — ты в плюсе 🙂"
            : bal < 0
              ? "Ты должен банку — погаси во вкладке «Долги»"
              : "Всё в ноль 🎉"}
        </div>
      </div>

      {!!S.transfers?.length && (
        <div className="card">
          <h2>↔️ Кто кому переводит</h2>
          {S.transfers.map((t, i) => (
            <div className="listrow" key={i}>
              <span>
                {t.from_name} → {t.to_name}
              </span>
              <span className="amt">{fmtBase(t.amount_base)}</span>
            </div>
          ))}
        </div>
      )}

      <nav className="tabs">
        {(
          [
            ["home", "➕ Траты"],
            ["balances", "💰 Балансы"],
            ["debts", "💸 Долги"],
            ["history", "🧾 История"],
          ] as const
        ).map(([key, label]) => (
          <button
            key={key}
            className={`tabbtn${tab === key ? " active" : ""}`}
            onClick={() => setTab(key)}
          >
            {label}
          </button>
        ))}
      </nav>

      {tab === "home" && (
        <section>
          <div className="card">
            <h2>➕ Новая трата</h2>
            <label className="field">
              Товар
              <input
                type="text"
                value={expTitle}
                onChange={(e) => setExpTitle(e.target.value)}
                placeholder="Продукты"
                maxLength={120}
              />
            </label>
            <label className="field">Сумма</label>
            <input
              type="text"
              value={expAmount}
              onChange={(e) => setExpAmount(e.target.value)}
              placeholder="120,00"
              inputMode="decimal"
            />
            {chipRow(
              CODES.map((c) => ({ id: c, label: `${c} ${SYMBOLS[c]}` })),
              ui.expCurrency,
              (id) => setUi((p) => ({ ...p, expCurrency: id }))
            )}
            <label className="field">Кто платил</label>
            {chipRow(
              members.map((m) => ({ id: m.id, label: m.name })),
              ui.expPayer,
              (id) => setUi((p) => ({ ...p, expPayer: parseInt(id, 10) }))
            )}
            <div className="hint" style={{ marginTop: 8 }}>
              Сумма поделится поровну на {S.member_count} участн. Курс зафиксируется при добавлении.
            </div>
            <button
              className="primary"
              disabled={busy}
              onClick={() => {
                const amount = parseAmount(expAmount);
                if (!expTitle.trim()) return toast("Укажи товар", false);
                if (!amount) return toast("Укажи сумму, например 120,00", false);
                guard(async () => {
                  await api("/api/action", "POST", {
                    action: "expense",
                    chat_id: chatId,
                    title: expTitle.trim(),
                    amount,
                    currency: ui.expCurrency,
                    payer_id: ui.expPayer ?? S.viewer.id,
                  });
                  setExpTitle("");
                  setExpAmount("");
                }, "✅ Трата добавлена");
              }}
            >
              ➕ Добавить трату
            </button>
          </div>
        </section>
      )}

      {tab === "balances" && (
        <section>
          <div className="card">
            <h2>🌍 Показывать в</h2>
            {chipRow(
              CODES.map((c) => ({ id: c, label: `${c} ${SYMBOLS[c]}` })),
              cur(),
              (id) =>
                guard(async () => {
                  await api("/api/action", "POST", { action: "currency", chat_id: chatId, code: id });
                  setUi((p) => ({ ...p, expCurrency: id, settleCurrency: id }));
                })
            )}
            <div className="hint" style={{ marginTop: 6 }}>
              Суммы у каждого свои — каждый выбирает валюту для себя.
            </div>
          </div>
          <div className="card">
            <h2>🔐 Код доступа для браузера</h2>
            <div className="hint">
              Сайт работает и без Telegram: по ссылке с ID группы + этот код друзья входят в
              обычном браузере (выбрать себя или вступить с именем). Telegram останется просто
              одним из способов входа.
            </div>
            <input
              type="password"
              value={accessCodeInput}
              onChange={(e) => setAccessCodeInput(e.target.value)}
              placeholder="Новый код (4–8 цифр)"
              inputMode="numeric"
            />
            <button
              className="primary"
              disabled={busy}
              onClick={() => {
                if (!/^\d{4,8}$/.test(accessCodeInput.trim())) {
                  return toast("Код — от 4 до 8 цифр", false);
                }
                guard(async () => {
                  await api("/api/action", "POST", {
                    action: "set_code",
                    chat_id: chatId,
                    code: accessCodeInput.trim(),
                  });
                  setAccessCodeInput("");
                }, "🔐 Код доступа задан");
              }}
            >
              Задать код
            </button>
            {!tg?.initData && (
              <button
                className="danger-outline"
                disabled={busy}
                onClick={async () => {
                  await api("/api/action", "POST", { action: "logout", chat_id: chatId }).catch(() => {});
                  window.location.reload();
                }}
              >
                Выйти (сбросить вход в браузере)
              </button>
            )}
          </div>
          <div className="card">
            <h2>💰 Балансы</h2>
            {sorted.map((m) => {
              const note = m.balance_base > 0 ? "ему должны" : m.balance_base < 0 ? "должен" : "в ноль";
              return (
                <div className="listrow" key={m.id}>
                  <span>
                    {m.name}
                    {m.id === S.viewer.id ? " ← ты" : ""}
                    <div className="hint">{note}</div>
                    {m.link_payer != null && (
                      <div className="hint">🔗 платит {memberName(m.link_payer)}</div>
                    )}
                  </span>
                  <span
                    className={`amt ${m.balance_base > 0 ? "pos" : m.balance_base < 0 ? "neg" : ""}`}
                  >
                    {fmtSigned(m.balance_base)}
                  </span>
                </div>
              );
            })}
          </div>
          <div className="card">
            <h2>👥 Участники</h2>
            {members.map((m) => (
              <div className="listrow" key={m.id}>
                <span>
                  {m.name}
                  {m.link_payer != null ? ` · 🔗 платит ${memberName(m.link_payer)}` : ""}
                </span>
                <span className="amt">{fmtSigned(m.balance_base)}</span>
              </div>
            ))}
            {bal === 0 && (
              <button
                className="danger-outline"
                disabled={busy}
                onClick={() => {
                  const ask = (cb: (ok: boolean) => void) => {
                    if (tg?.showConfirm) tg.showConfirm("Выйти из банка?", (ok: boolean) => cb(!!ok));
                    else cb(window.confirm("Выйти из банка?"));
                  };
                  ask((ok) => {
                    if (!ok) return;
                    guard(async () => {
                      await api("/api/action", "POST", { action: "leave", chat_id: chatId });
                    });
                  });
                }}
              >
                🚪 Покинуть банк
              </button>
            )}
          </div>
        </section>
      )}

      {tab === "debts" && (
        <section>
          <div className="card">
            <h2>💸 Оплатить долг</h2>
            <label className="field">Чей долг закрываем</label>
            {debtors.length ? (
              chipRow(
                debtors.map((m) => ({ id: m.id, label: `${m.name} — ${fmtBase(-m.balance_base)}` })),
                ui.settleDebtor,
                (id) => setUi((p) => ({ ...p, settleDebtor: parseInt(id, 10) }))
              )
            ) : (
              <div className="hint">Долгов нет 🎉</div>
            )}
            <label className="field">
              Кто платит (можно за другого — это подарок, его баланс не изменится)
            </label>
            {chipRow(
              members.map((m) => ({ id: m.id, label: m.name })),
              ui.settlePayer,
              (id) => setUi((p) => ({ ...p, settlePayer: parseInt(id, 10) }))
            )}
            <label className="field">Сумма</label>
            <div className="chips">
              <button
                type="button"
                className={`chip${ui.settleMode === "full" ? " active" : ""}`}
                onClick={() => setUi((p) => ({ ...p, settleMode: "full" }))}
              >
                Погасить полностью
              </button>
              <button
                type="button"
                className={`chip${ui.settleMode === "custom" ? " active" : ""}`}
                onClick={() => setUi((p) => ({ ...p, settleMode: "custom" }))}
              >
                Частично
              </button>
            </div>
            {ui.settleMode === "custom" && (
              <div className="row">
                <input
                  type="text"
                  value={settleAmount}
                  onChange={(e) => setSettleAmount(e.target.value)}
                  placeholder="45,00"
                  inputMode="decimal"
                />
                <select
                  value={ui.settleCurrency}
                  onChange={(e) => setUi((p) => ({ ...p, settleCurrency: e.target.value }))}
                >
                  {CODES.map((c) => (
                    <option key={c} value={c}>
                      {c}
                    </option>
                  ))}
                </select>
              </div>
            )}
            <div className="hint" style={{ marginTop: 8 }}>
              {settleDebtorRow
                ? `Долг ${settleDebtorRow.name}: ${fmtBase(-settleDebtorRow.balance_base)}`
                : "Выбери, чей долг закрывать."}
            </div>
            <button
              className="primary"
              disabled={busy || !ui.settleDebtor}
              onClick={() => {
                if (!ui.settleDebtor) return toast("Выбери, чей долг закрывать", false);
                const body: Record<string, unknown> = {
                  action: "settle",
                  chat_id: chatId,
                  debtor_id: ui.settleDebtor,
                  payer_id: ui.settlePayer ?? S.viewer.id,
                  full: ui.settleMode === "full",
                };
                if (ui.settleMode !== "full") {
                  const amount = parseAmount(settleAmount);
                  if (!amount) return toast("Укажи сумму", false);
                  body.amount = amount;
                  body.currency = ui.settleCurrency;
                }
                guard(async () => {
                  await api("/api/action", "POST", body);
                  setSettleAmount("");
                }, "✅ Долг закрыт");
              }}
            >
              💸 Закрыть долг
            </button>
          </div>

          <div className="card">
            <h2>🔗 Привязка плательщика</h2>
            <div className="hint">
              Доли выбранного участника автоматически платит другой («платит за двоих»).
            </div>
            <label className="field">Кого привязать</label>
            <select
              value={whoId}
              onChange={(e) => {
                const id = parseInt(e.target.value, 10);
                const w = members.find((m) => m.id === id);
                setUi((p) => ({ ...p, linkWho: id, linkPayer: w?.link_payer ? String(w.link_payer) : "" }));
              }}
            >
              {members.map((m) => (
                <option key={m.id} value={m.id}>
                  {m.name}
                </option>
              ))}
            </select>
            <label className="field">За него платит</label>
            <select
              value={ui.linkPayer}
              onChange={(e) => setUi((p) => ({ ...p, linkPayer: e.target.value }))}
            >
              <option value="">Выбери плательщика…</option>
              {members
                .filter((m) => m.id !== whoId)
                .map((m) => (
                  <option key={m.id} value={m.id}>
                    {m.name}
                  </option>
                ))}
            </select>
            <div className="row" style={{ marginTop: 12 }}>
              <button
                className="primary"
                style={{ marginTop: 0 }}
                disabled={busy}
                onClick={() => {
                  if (!ui.linkPayer) return toast("Выбери, кто будет платить", false);
                  guard(async () => {
                    await api("/api/action", "POST", {
                      action: "link",
                      chat_id: chatId,
                      who_id: whoId,
                      payer_id: parseInt(ui.linkPayer, 10),
                    });
                  }, "🔗 Привязка сохранена");
                }}
              >
                🔗 Привязать
              </button>
              {who?.link_payer != null && (
                <button
                  className="ghost"
                  disabled={busy}
                  onClick={() =>
                    guard(async () => {
                      await api("/api/action", "POST", {
                        action: "link",
                        chat_id: chatId,
                        who_id: whoId,
                        payer_id: null,
                      });
                      setUi((p) => ({ ...p, linkPayer: "" }));
                    }, "Привязка снята")
                  }
                >
                  ✖️ Снять
                </button>
              )}
            </div>
            <div style={{ marginTop: 10 }}>
              {links.length ? (
                links.map((m) => (
                  <div className="hint" key={m.id}>
                    🔗 {m.name} платит через {memberName(m.link_payer)}
                  </div>
                ))
              ) : (
                <div className="hint">Привязок пока нет</div>
              )}
            </div>
          </div>
        </section>
      )}

      {tab === "history" && (
        <section>
          <div className="card">
            <h2>🧾 История</h2>
            {S.history?.length ? (
              S.history.map((r) => {
                const when = new Date(r.created_at * 1000).toLocaleString("ru-RU", {
                  day: "2-digit",
                  month: "2-digit",
                  hour: "2-digit",
                  minute: "2-digit",
                });
                if (r.kind === "settlement") {
                  return (
                    <div className="hist-item" key={r.id}>
                      💸 <b>{r.payer_name}</b> закрыл(а) долг <b>{r.debtor_name}</b>:{" "}
                      {r.amount_base != null ? fmtBase(r.amount_base) : ""}
                      <div className="meta">{when}</div>
                    </div>
                  );
                }
                const approx =
                  r.currency && r.currency !== cur() && r.amount_base != null
                    ? ` ≈ ${fmtBase(r.amount_base)}`
                    : "";
                return (
                  <div className="hist-item" key={r.id}>
                    🛒 {r.title} —{" "}
                    <b>
                      {r.amount_minor != null ? fmtMinor(r.amount_minor, r.currency || "USD") : ""}
                    </b>
                    {approx}
                    <div className="meta">
                      платил(а) {r.payer_name} · {when}
                    </div>
                  </div>
                );
              })
            ) : (
              <div className="hint">Пока пусто</div>
            )}
          </div>
        </section>
      )}

      <div id="toast" className={toastMsg ? "show" : ""}>
        {toastMsg}
      </div>
    </main>
  );
}
