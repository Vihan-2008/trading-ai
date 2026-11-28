// Everyday screens, written for someone new to investing: Home, one page per market, Activity and Settings.
// The technical detail lives in advanced.js and is shown only behind "Advanced details".
import {
  h, s, api, tickEl, isNum, num, price, qty, pct, signedPct, dt, utc, dur, until, humanize, cash, plEl, upDown, dayTime, shortSym, keep,
  bookName, chip, empty, errorBox, table, panel, meter, kv, encPath, tone,
  MARKET_LABEL, MODE_PLAIN,
} from "./dom.js";
import { priceChart, equityChart } from "./charts.js";
import { store, go } from "./store.js";
import { mountCore } from "./core.js";
import { openEditSettings, openPause, openControl, openMoney, openTransfer, openRollback, replayResults, approveBar, dangerGroup } from "./forms.js";
import { openAddBook } from "./setup.js";
import { term, q } from "./glossary.js";
import {
  bookStatusChip, buildAttention, recentLines, activityLine, decisionLine, nextSteps, headlineNext, holdingNotes, positionNote, when,
  grokRunsText, hasShorts,
} from "./explain.js";

/** Cash the book can spend or take out: money from short sales is owed back, so it is left out. */
const freeCash = (b) => (b.shorts && b.shorts.short_value > 0 ? b.shorts.buying_power : b.cash);
const shortsOn = (b) => hasShorts(b) || !!(b.shorts && b.shorts.active);
import { grokSetup } from "./grokbot.js";
import { ordersTable, fillsTable, protectiveList, replayPanel, providerKeep } from "./advanced.js";
import { goalSection, goalSettings } from "./goal.js";
import { realTag } from "./live.js";
import { whyPanel, whyDays } from "./why.js";

const TF_MIN = { "15m": 15, "1h": 60, "4h": 240, "1d": 1440 };
const MARKETS = ["crypto", "us", "in"];
const MARKET_BLURB = { crypto: "Bitcoin, Ethereum and other coins. Open all day, every day.", us: "US shares and funds, priced in dollars.", in: "Indian shares on the NSE, priced in rupees." };
const openDecision = (id) => go(`#/decision/${id}`);

function pageHead(title, subtitle, ...extra) {
  return h("div", { class: "page-h" }, h("div", { class: "page-t" }, h("h1", null, title), subtitle ? h("p", { class: "subtitle" }, subtitle) : null),
    extra.length ? h("div", { class: "page-meta" }, extra) : null);
}

function section(title, opts, ...children) {
  opts = opts || {};
  return h("section", { class: ["card", opts.cls], id: opts.id || null, "aria-labelledby": opts.id ? opts.id + "-h" : null },
    h("header", { class: "card-h" }, h("h2", { id: opts.id ? opts.id + "-h" : null }, title), opts.meta ? h("div", { class: "card-meta" }, opts.meta) : null),
    children);
}

const ICON = {
  buy: "M10 16V4m0 0L5 9m5-5l5 5", sell: "M10 4v12m0 0l-5-5m5 5l5-5", wait: "M10 5v5l3 2M10 2.5a7.5 7.5 0 100 15 7.5 7.5 0 000-15z",
  note: "M5 10h10", cash: "M3 6h14v8H3zM10 8.5a1.5 1.5 0 100 3 1.5 1.5 0 000-3z", problem: "M10 3l8 14H2zM10 8v4m0 2.2v.3",
  action: "M10 2.5a7.5 7.5 0 100 15 7.5 7.5 0 000-15zM10 6v5m0 2.4v.3", info: "M10 2.5a7.5 7.5 0 100 15 7.5 7.5 0 000-15zM10 9v5m0-7.6v-.3",
  ok: "M4 10.5l4 4 8-9", control: "M7 4v12M13 4v12",
};
const icon = (name, cls) => s("svg", { viewBox: "0 0 20 20", class: ["ic", cls], "aria-hidden": "true" }, s("path", { d: ICON[name] || ICON.note }));

// ===================================================================== shared pieces
function conv(ov, v, cur) {
  const rc = ov.reporting_currency, fx = ov.fx;
  if (!isNum(v)) return null;
  if (cur === rc) return v;
  if (!fx) return null;
  return cur === "INR" && rc === "USD" ? v / fx.rate : v * fx.rate;
}

/** Sentences list: icon, what happened, which portfolio and when. Rows with a decision open its page. */
function feed(lines, emptyTitle, emptyText) {
  if (!lines.length) return empty(emptyTitle, emptyText);
  return h("ul", { class: "feed" }, lines.map((l) => {
    const body = [h("span", { class: "feed-x" }, l.text), h("span", { class: "feed-m" }, [l.book ? bookName(l.book) : "The app", " · ",
      h("time", { datetime: isNum(l.ts) ? new Date(l.ts * 1000).toISOString() : null, title: utc(l.ts) }, dayTime(l.ts))])];
    return h("li", { class: "feed-" + l.kind },
      h("span", { class: "feed-ic" }, icon(l.kind)),
      l.id ? h("a", { href: `#/decision/${l.id}`, class: "feed-body", "aria-label": `${l.text}. Open the full explanation.` }, body) : h("div", { class: "feed-body" }, body),
      l.kind === "buy" || l.kind === "sell" ? h("span", { class: "tag tag-paper", title: "Simulated. No real order was placed." }, "PAPER") : null);
  }));
}

function attentionCard(items) {
  const title = items.length ? `Needs your attention (${items.length})` : "Needs your attention";
  if (!items.length) {
    return section(title, { id: "tour-attention", cls: "attention ok" },
      h("p", { class: "all-good" }, icon("ok", "ic-ok"), h("span", null, h("strong", null, "Nothing needs you right now. "), "The app is running by itself; this list fills in when something needs a decision or a fix.")));
  }
  const word = { problem: "Problem", action: "To do", info: "Good to know" };
  return section(title, { id: "tour-attention", cls: "attention" },
    h("ul", { class: "att-list" }, items.map((a) => h("li", { class: "att att-" + a.level },
      h("span", { class: "att-ic" }, icon(a.level)),
      h("div", { class: "att-b" },
        h("p", { class: "att-t" }, h("span", { class: "att-kind" }, word[a.level] + ": "), a.title),
        a.text ? h("p", { class: "att-d" }, a.text) : null),
      a.link ? h("a", { href: a.link, class: "btn btn-sm att-go" }, a.linkText || "Open") : null))));
}

function nextList(items, emptyText) {
  if (!items.length) return empty("Nothing scheduled", emptyText || "");
  return h("ul", { class: "next" }, items.map((n) => h("li", { class: n.paused ? "is-paused" : "" },
    h("span", { class: "next-when", title: utc(n.at) }, dayTime(n.at)),
    h("span", { class: "next-what" }, n.book ? [h("strong", null, bookName(n.book)), ": "] : null, n.text,
      n.paused ? [" ", chip("paused", "warn")] : n.note ? h("span", { class: "muted" }, ` (${n.note})`) : null))));
}

// ===================================================================== home
export const homeView = {
  title: "Home",
  load: async () => {
    const ov = store.overview;
    const ms = MARKETS.filter((m) => ov.books.some((b) => b.market === m));
    // the fund's brake state, so the Core shows the same amber ring here as on the Fund page
    const [details, fund, goal] = await Promise.all([Promise.all(ms.map((m) => api.get("markets/" + m).catch(() => null))),
      api.get("fund").catch(() => null), api.get("goal").catch(() => null)]);
    return { ov, fund, goal, markets: Object.fromEntries(ms.map((m, i) => [m, details[i]]).filter(([, d]) => d)) };
  },
  render({ ov, fund, goal, markets }) {
    const root = h("div", { class: "view" });
    const rc = ov.reporting_currency;
    const c = ov.combined;
    const x = store.extra || {};
    root.appendChild(pageHead("Home", "How your paper money is doing, what the app is doing, and whether it needs you."));

    // 1. Am I making or losing money?
    const today = [...ov.books, ...(ov.lab_books || [])].reduce((a, b) => (c.excluded_books || []).includes(b.id) ? a : a + (conv(ov, b.daily_pnl, b.currency) || 0), 0);
    const frac = c.net_contributed > 0 ? c.pnl / c.net_contributed : null;
    const heroEl = root.appendChild(h("section", { class: "hero", id: "tour-total", "aria-label": "Total value and profit or loss" },
      h("p", { class: "hero-l" }, h("span", { class: "tag tag-paper" }, "PAPER"), " ", c.partial ? "Simulated money (partial total)" : "Simulated money"),
      h("p", { class: "hero-v num" }, tickEl("home:total", c.equity, (v) => cash(v, rc))),
      h("p", { class: "hero-pl" }, plEl(c.pnl, rc, frac), h("span", { class: "muted" }, " since you started"), q("pnl")),
      h("p", { class: "hero-sub" }, `You put in ${cash(c.net_contributed, rc)}`, " · Today: ", plEl(today, rc, null, "pl-sm")),
      ov.books.some((b) => b.currency !== rc) ? h("p", { class: "hero-sub small" }, ov.fx ? `Rupee portfolios are converted for this total at ${num(ov.fx.rate, 2)} rupees per dollar (reference rate of ${ov.fx.date}).` : "No rupee exchange rate is stored yet, so rupee portfolios are left out of this total.") : null,
      h("p", { class: "hero-note", id: "tour-note" }, h("span", { class: "tag tag-paper" }, "PAPER"), " Practice money only. Nothing above is a real order or a real balance, and no profit is guaranteed."),
      realMoney(x.live)));
    const by = c.by_market || {};
    mountCore(heroEl, { pnlFrac: frac, markets: MARKETS.filter((k) => by[k]).map((k) => ({ key: k,
      share: c.equity > 0 ? by[k].equity / c.equity : null,
      riskMult: fund && fund.markets && fund.markets[k] ? fund.markets[k].risk_mult : 1 })) });

    // per market
    root.appendChild(h("div", { class: "mcards", id: "tour-markets" }, MARKETS.map((m) => marketCard(ov, m, markets[m]))));

    // 3. Does anything need me? (shown before the feed so a problem is never below the fold)
    const att = buildAttention({ ov, grok: x.grok, status: x.status, strategies: x.strategies, legacyStrategies: x.legacy, markets, live: x.live });
    root.appendChild(attentionCard(att));

    // the owner's monthly goal: a yardstick only
    const gs = goalSection(goal, section);
    if (gs) root.appendChild(gs);

    // 2. What is the app doing, and why?
    const lines = recentLines(ov.recent_decisions, ov.recent_fills, 8);
    root.appendChild(section("What the app did lately", { id: "tour-actions", meta: h("a", { href: "#/activity" }, "See everything") },
      feed(lines, "Nothing yet", firstActionText(ov)),
      lines.length ? h("p", { class: "help" }, "Tap a line to see the full reasoning behind it.") : null));

    const steps = ov.books.flatMap((b) => nextSteps(b, ov.markets[b.market]).filter((n) => !n.routine).map((n) => ({ ...n, book: b.id })))
      .sort((a, b) => a.at - b.at).slice(0, 6);
    root.appendChild(section("What happens next", { id: "next-plain" }, nextList(steps, "Nothing is planned until a portfolio is running."),
      keep("expect", "What to expect from a small amount",
        h("p", null, h("span", { class: "tag tag-replay" }, "REPLAY"),
          " A test on past prices, $20 for one week, after fees (Kraken 0.80% per trade): investing typically ended about $0.17 down (9 weeks in 10 landed between $2.16 down and $1.95 up), trading about $0.18 down, both together about $0.20 down."),
        h("p", null, "Fees matter most on small, short holdings; nothing here is a reliable way to earn. The app is for learning how decisions are made, with simulated money."))));
    return root;
  },
};

/** Real money, kept apart from the paper total. Phase 1 is a shadow test: no broker is connected and no real money moves. */
function realMoney(live) {
  const books = ((live && live.books) || []).filter((b) => b.stage && b.stage !== "off");
  const real = books.filter((b) => b.stage === "approve" || b.stage === "autonomous");
  const halted = books.filter((b) => b.halted_reason).length;
  const n = books.length, port = (k) => `${k} portfolio${k === 1 ? "" : "s"}`;
  let value, text;
  if (!n) {
    value = "Not in use";
    text = "No real money is connected. Every figure above is simulated.";
  } else if (!real.length) {
    value = "No real money in use";
    text = halted === n ? `Shadow test halted on ${port(n)}. Nothing is being recorded.`
      : halted ? `Shadow test on ${port(n)}, ${halted} halted. The app records what it would have ordered with real money, but places no orders.`
        : `Shadow test on ${port(n)}: the app records what it would have ordered with real money, but places no orders.`;
  } else {
    value = "Balance not reported yet";
    text = `Real-money balances appear here once the broker reports them.${halted ? ` ${halted} of ${port(n)} halted.` : ""}`;
  }
  return h("div", { class: "hero-real", role: "group", "aria-label": "Real money" },
    h("p", { class: "hero-real-l" }, realTag(false)),
    h("p", { class: "hero-real-v" }, value),
    h("p", { class: "hero-real-d" }, text, " ", h("a", { href: "#/live" }, "Real money page")));
}

function firstActionText(ov) {
  const first = ov.books.map((b) => ({ b, n: headlineNext(b, ov.markets[b.market]) })).filter((v) => v.n && !v.n.paused).sort((a, b) => a.n.at - b.n.at)[0];
  return first ? `No trades yet. The first step is ${dayTime(first.n.at)} for ${bookName(first.b.id)}: ${first.n.text.charAt(0).toLowerCase()}${first.n.text.slice(1)}, once prices arrive.`
    : "No trades yet. Purchases and decisions appear here as the app works.";
}

function marketCard(ov, m, detail) {
  const books = ov.books.filter((b) => b.market === m);
  const info = ov.markets[m] || {};
  if (!books.length) {
    return h("a", { href: `#/market/${m}`, class: "mcard mcard-empty" },
      h("span", { class: "mcard-n" }, MARKET_LABEL[m]),
      h("span", { class: "mcard-s" }, "Not set up yet"),
      h("span", { class: "mcard-d" }, MARKET_BLURB[m]),
      h("span", { class: "mcard-go" }, "Set it up ›"));
  }
  const cur = books[0].currency;
  const eq = books.reduce((a, b) => a + b.equity, 0);
  const pl = books.reduce((a, b) => a + b.pnl, 0);
  const put = books.reduce((a, b) => a + b.net_contributed, 0);
  const off = books.every((b) => b.status !== "active" || b.halted);
  const nxt = books.map((b) => headlineNext(b, info)).filter((n) => n && !n.paused).sort((a, b) => a.at - b.at)[0];
  const held = books.reduce((a, b) => a + b.positions.length, 0);
  const waiting = ((detail && detail.books) || []).flatMap((b) => b.orders || []).filter((o) => o.status === "pending" && o.side === "buy" && !o.reduce_only);
  return h("a", { href: `#/market/${m}`, class: "mcard" },
    h("span", { class: "mcard-n" }, MARKET_LABEL[m], books.some((b) => b.halted) ? chip("Stopped", "bad") : off ? chip("Paused", "warn") : null),
    h("span", { class: "mcard-v num" }, tickEl("mcard:" + m, eq, (v) => cash(v, cur))),
    h("span", { class: "mcard-pl" }, plEl(pl, cur, put > 0 ? pl / put : null)),
    h("span", { class: "mcard-d" }, `${held} holding${held === 1 ? "" : "s"}`,
      waiting.length ? ` · ${waiting.length} purchase${waiting.length === 1 ? "" : "s"} waiting to go through${m === "in" ? " at the next NSE closing price" : ""}`
        : nxt ? ` · next step ${dayTime(nxt.at)}` : ""),
    h("span", { class: "mcard-go" }, "Open ›"));
}

// ===================================================================== market
const chartSym = {};
const names = {}; // market -> {symbol: name}
async function loadNames(market) {
  if (names[market]) return names[market];
  const rows = await api.get(`instruments?market=${market}&limit=200`).catch(() => null);
  if (rows) names[market] = Object.fromEntries(rows.filter((r) => r.name).map((r) => [r.symbol, r.name]));
  return names[market] || {};
}

export const marketView = {
  title: (p) => MARKET_LABEL[p.market] || "Market",
  load: async ({ market }) => {
    const [m, nm, sm] = await Promise.all([api.get("markets/" + market), loadNames(market),
      market === "us" ? api.get("smart-money?limit=40").catch(() => null) : null]);
    const tb = m.books.find((b) => b.mode === "trading");
    let chart = null, chartErr = null, strategies = null;
    if (tb && tb.config && (tb.config.symbols || []).length) {
      const syms = tb.config.symbols;
      if (!syms.includes(chartSym[market])) chartSym[market] = syms[0];
      try { chart = await api.get(`chart/${encPath(chartSym[market])}?interval=${TF_MIN[tb.config.timeframe] || 60}&bars=200`); }
      catch (e) { chartErr = e.errors; }
    }
    let why = null;
    if (tb) [strategies, why] = await Promise.all([api.get(`strategies?book=${encodeURIComponent(tb.id)}`).catch(() => null),
      api.get(`books/${encodeURIComponent(tb.id)}/why?days=${whyDays[market] || 14}`).catch(() => null)]);
    return { m, chart, chartErr, strategies, names: nm, sm, why };
  },
  render(data, { market }) {
    const { m } = data;
    const root = h("div", { class: "view" });
    const label = MARKET_LABEL[market];
    const openChip = market === "crypto" ? chip("Open 24/7", "ok") : m.session_open ? chip("Market open now", "ok")
      : chip(isNum(m.next_open) ? `Market closed · opens ${dayTime(m.next_open)}` : "Market closed", "muted");
    root.appendChild(pageHead(label, MARKET_BLURB[market], openChip));
    for (const b of dataBanners(m, market)) root.appendChild(b);

    if (!m.books.length) {
      root.appendChild(h("section", { class: "card card-cta" },
        h("h2", null, `${label} is not set up yet`),
        h("p", null, market === "in" ? "Add an Indian shares portfolio and the app picks what to buy, buys on a schedule and keeps the mix balanced. Indian shares are for long-term investing only here."
          : "Add a portfolio and the app picks what to buy, buys on a schedule and keeps the mix balanced. Everything is automatic unless you choose otherwise."),
        h("p", null, h("button", { type: "button", class: "btn btn-primary", onclick: () => openAddBook(`investing:${market}`) }, `Add ${label}…`)),
        h("p", { class: "help" }, "Paper money only. It gets its own money and results; your other portfolios are not affected.")));
      return root;
    }

    const cur = m.currency;
    const eq = m.books.reduce((a, b) => a + b.equity, 0);
    const pl = m.books.reduce((a, b) => a + b.pnl, 0);
    const put = m.books.reduce((a, b) => a + b.net_contributed, 0);
    const today = m.books.reduce((a, b) => a + (b.daily_pnl || 0), 0);
    const cashNow = m.books.reduce((a, b) => a + freeCash(b), 0);
    const anyShort = m.books.some((b) => b.shorts && b.shorts.short_value > 0);
    root.appendChild(h("section", { class: "hero hero-sm", id: "tour-total", "aria-label": `${label} value and profit or loss` },
      h("p", { class: "hero-l" }, `Your ${label} money is worth`),
      h("p", { class: "hero-v num" }, tickEl("market:" + label, eq, (v) => cash(v, cur))),
      h("p", { class: "hero-pl" }, plEl(pl, cur, put > 0 ? pl / put : null), h("span", { class: "muted" }, " since you started"), q("pnl")),
      h("p", { class: "hero-sub" }, `You put in ${cash(put, cur)} · ${anyShort ? "Cash free to use" : "Cash not invested"}: ${cash(cashNow, cur)} · Today: `, plEl(today, cur, null, "pl-sm"))));

    const single = m.books.length === 1;
    for (const b of m.books) root.appendChild(bookSection(b, data, market, single));

    if (market === "us" && data.sm) root.appendChild(smartMoneyCard(data.sm, data.names || {}));

    const fills = m.books.flatMap((b) => b.fills || []);
    const lines = recentLines(m.decisions, fills, 12);
    root.appendChild(section(`Recent ${label} activity`, { id: "mkt-dec", meta: h("a", { href: "#/activity" }, "See everything") },
      feed(lines, "No trades yet", noTradesText(m)),
      lines.length ? h("p", { class: "help" }, "Tap a line to see the full reasoning behind it.") : null));
    return root;
  },
};

// ===================================================================== smart-money tips (US)
const INST_KIND = { conviction: "long-term investor", insurer: "insurance company", investment_bank: "investment bank", bank: "bank" };
const OWNER = { SP: " (spouse)", JT: " (joint)", DC: " (child)" };

function isoDay(d) {
  if (!d) return "—";
  const t = new Date(String(d).slice(0, 10) + "T00:00:00Z");
  return Number.isNaN(t.getTime()) ? String(d) : t.toLocaleDateString(undefined, { day: "numeric", month: "short", year: "numeric", timeZone: "UTC" });
}

function tipChip(score) {
  const [text, kind] = score >= 0.5 ? ["Strong buying", "ok"] : score >= 0.25 ? ["Buying", "ok"] : score > 0 ? ["Some buying", "muted"]
    : score <= -0.5 ? ["Strong selling", "bad"] : score <= -0.25 ? ["Selling", "warn"] : ["Some selling", "muted"];
  return chip(text, kind, `tip score ${num(score, 2)} on a scale from −1 (everyone selling) to +1 (everyone buying)`);
}

function tradeText(t) {
  if (t.action === "buy" && t.asset_type === "OP") return t.option === "put" ? "bought put options (a bet it falls)" : t.option === "call" ? "bought call options (a bet it rises)" : "bought options";
  return ({ buy: "bought", sell: "sold", exchange: "exchanged" }[t.action] || humanize(t.action)) + (t.asset_type === "EF" ? " (fund)" : "");
}

function amountText(t) {
  if (!isNum(t.amount_max)) return `over ${cash(Math.max(0, t.amount_min - 1), "USD", 0)}`;
  if (t.amount_max === t.amount_min) return cash(t.amount_min, "USD", 0);
  return `${cash(t.amount_min, "USD", 0)} to ${cash(t.amount_max, "USD", 0)}`;
}

function feedLine(label, f, help) {
  if (!f) return h("li", null, h("strong", null, label + ": "), "not started yet");
  const kind = { ok: "ok", degraded: "warn", unavailable: "warn", disabled: "muted", starting: "info", working: "info", waiting: "info" }[f.status] || "";
  return h("li", null, h("strong", null, label + ": "), chip(humanize(f.status), kind), f.reason ? h("span", { class: "muted" }, " " + f.reason) : null,
    help ? h("p", { class: "help" }, help) : null);
}

function smartMoneyCard(sm, names) {
  const feeds = sm.feeds || {};
  const secMissing = feeds.sec && feeds.sec.status === "unavailable";
  const tips = (sm.tips || []).filter((t) => t.used).slice(0, 12);
  const signalsOk = feeds.signals && feeds.signals.status === "ok";
  const weight = isNum(sm.pick_weight) ? Math.round(sm.pick_weight * 100) : 30;
  const who = (list) => (list || []).slice(0, 3).join(", ") + ((list || []).length > 3 ? ` +${list.length - 3} more` : "");
  const tipRows = tips.map((t) => {
    const pol = (t.detail && t.detail.politicians) || null, inst = (t.detail && t.detail.institutions) || null;
    return [
      h("span", { title: names[t.symbol] || null }, h("strong", null, shortSym(t.symbol)), t.in_portfolio ? [" ", chip("in your portfolio", "info")] : null),
      tipChip(t.score),
      pol ? h("span", { title: [pol.buyers && pol.buyers.length ? "Buying: " + pol.buyers.join(", ") : "", pol.sellers && pol.sellers.length ? "Selling: " + pol.sellers.join(", ") : ""].filter(Boolean).join(". ") || null },
        `${t.pol_buyers} buying · ${t.pol_sellers} selling`) : h("span", { class: "muted" }, "—"),
      inst ? h("span", null, inst.added && inst.added.length ? "Adding: " + who(inst.added) : "", inst.added && inst.added.length && inst.cut && inst.cut.length ? " · " : "",
        inst.cut && inst.cut.length ? "Cutting: " + who(inst.cut) : "") : h("span", { class: "muted" }, "—"),
      isoDay(t.as_of),
    ];
  });
  const trades = (sm.trades || []).slice(0, 25);
  const nReports = Object.values(sm.reports || {}).reduce((a, b) => a + b, 0);
  return section("Tips: what politicians and big investors are buying", { id: "mkt-smart", meta: sm.enabled ? chip("On", "ok") : chip("Off", "muted") },
    h("p", null, "The app reads two kinds of public reports: the stock trades US House members must report, and the shares big banks, insurance companies "
      + `and long-term investors like Berkshire Hathaway hold each quarter. Stocks they clearly buy get up to ${weight}% more weight when the app picks what to buy, `
      + "and the AI reviewer sees the same facts."),
    h("p", { class: "help" }, "These reports are weeks old when they come out (politicians have up to 45 days to report a trade; the quarterly holdings arrive up to 45 days after "
      + "the quarter ends). So a tip is a hint, never a reason to buy on its own, and the safety limits still decide every purchase. "
      + "A tip only counts when at least two politicians or big investors are on the same side (long-term investors like Berkshire count double, banks half); "
      + "one person's single trade is ignored."),
    h("ul", { class: "plain-list" },
      feedLine("Politicians' trade reports", feeds.house, nReports ? `${nReports} reports checked so far. Scanned paper reports cannot be read and are skipped.` : null),
      feedLine("Big investors' quarterly holdings", secMissing ? { ...feeds.sec, reason: "" } : feeds.sec, secMissing
        ? "One-time step: the SEC asks apps that read its data to give a contact. On your computer run deploy\\set-secrets.ps1 and enter your name and email when asked (it stays on your server)."
        : null),
      feedLine("Tips worked out from them", feeds.signals, null)),
    tipRows.length
      ? table([{ label: "Stock" }, { label: "Tip" }, { label: "Politicians" }, { label: "Big investors" }, { label: "Latest report" }], tipRows,
        { caption: "Stocks with a smart-money tip, strongest first", rowHeader: true })
      : signalsOk
        ? empty("No clear tips right now", "No stock has at least two politicians or big investors on the same side at the moment.")
        : empty("No tips yet", "The app is still reading the reports. The first pass takes about half an hour; after that it checks for new reports every few hours."),
    trades.length ? keep("sm-trades", `Latest politicians' trades (${trades.length})`,
      table([{ label: "Who" }, { label: "Stock" }, { label: "What" }, { label: "Amount" }, { label: "Traded" }, { label: "Reported" }],
        trades.map((t) => [t.member + (OWNER[t.owner] || ""), shortSym(t.symbol), tradeText(t), amountText(t), isoDay(t.traded_on), isoDay(t.disclosed_on)]),
        { caption: "Latest stock trades reported by US House members" }),
      h("p", { class: "help" }, "Amounts are the ranges the reports give, not exact figures. “Reported” is when the trade became public; that is the date the app goes by.")) : null,
    keep("sm-inst", `Big investors the app follows (${(sm.institutions || []).length})`,
      table([{ label: "Name" }, { label: "Type" }, { label: "Counts for", num: true }, { label: "Latest quarter" }, { label: "Filed" }],
        (sm.institutions || []).map((i) => [i.name, INST_KIND[i.kind] || humanize(i.kind), `${num(i.weight, 1)}×`, i.period ? isoDay(i.period) : (secMissing ? "waiting for your SEC contact" : "not read yet"), i.filed_on ? isoDay(i.filed_on) : "—"]),
        { caption: "Institutions whose quarterly holdings the app compares" }),
      h("p", { class: "help" }, "Long-term investors count most: their changes are real decisions. Banks hold shares mostly for their clients, so their changes count less.")));
}

function noTradesText(m) {
  const first = m.books.map((b) => ({ b, n: headlineNext(b, m) })).filter((v) => v.n && !v.n.paused).sort((a, b) => a.n.at - b.n.at)[0];
  return first ? `The first step runs ${dayTime(first.n.at)}${m.market === "crypto" ? "" : ` (${when(first.n.at, m.market)})`} once prices arrive: ${first.n.text.charAt(0).toLowerCase()}${first.n.text.slice(1)}.`
    : "Nothing is planned while every portfolio here is paused.";
}

function dataBanners(m, market) {
  const out = [];
  const ds = m.data || {};
  const label = MARKET_LABEL[market];
  const info = ds.info || {};
  const alert = (kind, strong, text) => h("div", { class: `alert alert-${kind}`, role: "status" }, h("strong", null, strong + " "), text);
  if (ds.status === "not running") {
    out.push(alert("warn", "Prices are not updating.", "The price feed for this market is not running, so nothing is bought or sold here and values use the last price seen. Start the app's background engine with “trading-ai run”."));
  } else if (market !== "crypto" && info.status === "unavailable") {
    out.push(/TIINGO/i.test(info.reason || "")
      ? alert("warn", "US stocks have no price data.", "US stocks need a free data key from tiingo.com: run deploy\\set-secrets.ps1 on your computer and paste it at step 6. Until then US portfolios cannot trade; nothing is bought at an old price.")
      : alert("warn", `${label} have no price data.`, `${info.reason || "The data source is not available."} Until it works this portfolio cannot trade.`));
  } else if (market !== "crypto" && info.status === "disabled") {
    out.push(alert("warn", `${label} are switched off.`, "The data feed for this market is disabled in the app's configuration."));
  } else if (ds.status === "degraded" || ds.status === "error") {
    out.push(alert("warn", "The price feed reports a problem.", `${(ds.info && (ds.info.error || ds.info.reason)) || "Some prices could not be fetched."} New orders wait for fresh prices; nothing goes through at an old price.`));
  } else if (isNum(ds.age_s) && ds.age_s > 300) {
    out.push(alert("warn", "Prices are not updating.", `The price feed last reported ${dur(ds.age_s)} ago. New orders wait for fresh prices; nothing fills at an old price.`));
  }
  if (market === "in") out.push(h("p", { class: "alert alert-info" }, "Indian share prices update once a day after the market closes (about 7 pm India time), and orders are filled at that closing price. Short-term trading is not offered for India."));
  else if (market === "us" && !m.session_open && m.books.length) out.push(h("p", { class: "alert alert-info" }, `The US market is closed. Purchases wait and go through when it opens${isNum(m.next_open) ? ` (${when(m.next_open, market)})` : ""}.`));
  return out;
}

function holdingsList(b, nm) {
  const cur = b.currency;
  if (!b.positions.length) return null;
  const targets = new Set(((b.config && b.config.assets) || []).map((a) => a.symbol));
  return h("ul", { class: "holdings" }, b.positions.slice().sort((x, y) => Math.abs(y.value) - Math.abs(x.value)).map((p) => {
    const extra = b.mode === "investing" && targets.size && !targets.has(p.symbol);
    const note = b.mode === "trading" ? positionNote(p, cur) : "";
    const sh = p.side === "short" || p.qty < 0;
    return h("li", null,
      h("div", { class: "hold-main" },
        h("span", { class: "hold-n" }, shortSym(p.symbol), extra ? [" ", chip("Researched pick", "info"), q("satellite")] : null,
          sh ? [" ", chip("Sold short", "info"), q("short_selling")] : null,
          p.stale ? [" ", h("span", { class: "tag tag-stale", title: isNum(p.mark_ts) ? `last price ${utc(p.mark_ts)}` : "no price yet" }, "old price")] : null),
        nm[p.symbol] ? h("span", { class: "hold-d" }, nm[p.symbol]) : null,
        h("span", { class: "hold-d num" }, sh ? `${qty(Math.abs(p.qty))} sold short · sold at ${price(p.avg_cost)} · now ${price(p.mark)}`
          : `${qty(p.qty)} held · bought at ${price(p.avg_cost)} · now ${price(p.mark)}`),
        note ? h("span", { class: "hold-d" }, note) : null),
      h("div", { class: "hold-val" },
        h("span", { class: "hold-v num" }, cash(Math.abs(p.value), cur)),
        sh ? h("span", { class: "hold-d" }, "to buy back") : null,
        plEl(p.unrealized, cur, p.unrealized_pct, "pl-sm")),
      p.entry_decision_id ? h("a", { class: "hold-why", href: `#/decision/${p.entry_decision_id}` }, sh ? "Why it was sold short" : "Why it was bought") : null);
  }));
}

function emptyHoldings(b, m) {
  const c = b.config || {};
  const n = headlineNext(b, m);
  const waiting = (c.kind === "investing" && c.allocation === "auto" && !(c.assets || []).length) || (c.kind === "trading" && c.symbols_mode === "auto" && !(c.symbols || []).length);
  if (b.status !== "active" || b.halted) return empty("Nothing held", "This portfolio is not running, so nothing will be bought until you resume it.");
  if (waiting) return empty("Nothing bought yet", "The app is waiting for market prices so it can pick what to buy automatically. You do not need to do anything.");
  if (b.mode === "trading") {
    const last = b.last_decision || b.last_check;
    return h("div", { class: "empty" }, h("p", { class: "empty-title" }, "No open trades"),
      h("p", null, `That is normal. The app skips most chances because fees would eat the profit, and only ${shortsOn(b) ? "trades" : "buys"} when the possible gain is several times the cost.`),
      last ? h("p", null, "Last thing it looked at: ", h("a", { href: `#/decision/${last.id}` }, decisionLine(last)), ` (${dayTime(last.decided_at || last.created_at)}).`) : null,
      n ? h("p", null, `Next look: ${dayTime(n.at)}.`) : null,
      h("p", null, h("a", { href: "#why-trading", onclick: (e) => { e.preventDefault(); const el = document.getElementById("why-trading");
        if (el) { el.scrollIntoView({ behavior: "smooth", block: "start" }); el.setAttribute("tabindex", "-1"); el.focus({ preventScroll: true }); } } }, "Why no trades?")));
  }
  return empty("Nothing bought yet", n ? `The first purchase runs ${dayTime(n.at)}${b.market === "crypto" ? "" : ` (${when(n.at, b.market)})`} once prices arrive.` : "The first purchase runs at the next scheduled time.");
}

/** A tested settings change that passed and waits for the user's yes: shown on the page, not buried in Advanced. */
function pendingApproval(b, strategies) {
  const sv = (strategies || []).find((x) => x.status === "pending_approval" && x.book_id === b.id);
  if (!sv) return null;
  return h("div", { class: "alert alert-info", id: "approve-" + sv.id },
    h("p", null, h("strong", null, "A tested settings change is waiting for your approval. "),
      `Test #${sv.id} did better than the current settings on past prices it was not tuned on. Approving only changes this portfolio's settings; it never places an order. Past results do not predict future returns.`),
    keep("cand-open-" + sv.id, "Show the test results", replayResults(sv)),
    approveBar(sv));
}

/** Orders that were decided but have not gone through yet (for example waiting for the market's closing price). */
function pendingNote(b) {
  const pend = (b.orders || []).filter((o) => o.status === "pending");
  if (!pend.length) return null;
  let why = pend.map((o) => o.reason).filter(Boolean)[0];
  const nse = why && /official close of the (\d{4}-\d{2}-\d{2}) session/.exec(why);
  if (nse) {
    const day = new Date(nse[1] + "T12:00:00Z").toLocaleDateString("en-GB", { weekday: "long", day: "numeric", month: "short", timeZone: "UTC" });
    why = `Indian shares are bought at NSE's official closing price. These buy at the ${day} close, which NSE publishes that evening (usually after 7 pm India time)`;
  }
  return h("p", { class: "alert alert-info" }, h("strong", null, `${pend.length} order${pend.length > 1 ? "s are" : " is"} waiting to go through: `),
    pend.map((o) => `${o.purpose === "entry_short" ? "sell short" : o.side === "buy" && o.reduce_only && b.mode === "trading" ? "buy back" : o.side} ${shortSym(o.symbol)}${isNum(o.notional) ? ` (${cash(o.notional, b.currency)})` : ""}`).join(", "),
    why ? `. Reason: ${why}.` : ".", " They go through by themselves when a usable price arrives.");
}

function autoBadge(b) {
  const c = b.config || {};
  const auto = c.kind === "investing" ? c.allocation === "auto" : c.symbols_mode === "auto";
  return chip(auto ? "Automatic picks" : "Your own picks", auto ? "accent" : "muted",
    auto ? "The app chooses what to buy from market data and re-checks its choice regularly." : "You chose what this portfolio buys. Switch to Automatic in its settings.");
}

function bookActions(b) {
  const btn = (label, fn, cls = "") => h("button", { type: "button", class: "btn " + cls, onclick: fn }, label);
  return h("div", { class: "controls", role: "group", "aria-label": `Actions for ${bookName(b.id)}` },
    b.halted ? btn("Clear the stop…", () => openControl(b, "reset_halt"), "btn-primary") : null,
    b.status === "active" ? btn("Pause…", () => openPause(b)) : null,
    b.status === "paused" ? btn("Resume…", () => openControl(b, "resume"), "btn-primary") : null,
    b.status === "disabled" ? btn("Switch on…", () => openControl(b, "enable"), "btn-primary") : null,
    btn("Add money…", () => openMoney(b, "add")),
    btn("Change settings…", () => openEditSettings(b.id)),
    keep("more-" + b.id, "More options",
      h("div", { class: "controls" },
        btn("Take money out…", () => openMoney(b, "remove")),
        btn("Move money to another portfolio…", () => openTransfer(b)),
        (b.config_version || 0) > 1 ? btn("Undo the last settings change…", () => openRollback(b)) : null)),
    dangerGroup(b));
}

function bookSection(b, data, market, single) {
  const cur = b.currency;
  const m = data.m;
  const steps = nextSteps(b, m);
  const list = holdingsList(b, data.names || {});
  const invNotes = b.mode === "investing" && b.positions.length ? holdingNotes(b) : [];
  return h("section", { class: "card book", "aria-labelledby": "bk-" + b.mode },
    h("header", { class: "card-h" }, h("h2", { id: "bk-" + b.mode }, MODE_PLAIN[b.mode]), bookStatusChip(b), autoBadge(b)),
    h("p", { class: "book-what" }, b.mode === "investing" ? "Buys a steady mix on a schedule and holds it."
      : b.shorts && b.shorts.active ? "Looks for brief chances in either direction: buys expecting a rise or sells short expecting a fall, always with a stop-loss, and closes within days."
        : "Looks for short chances, buys with a stop-loss, and sells within days."),
    b.halted ? h("div", { class: "alert alert-bad", role: "status" }, h("strong", null, "This portfolio stopped itself. "), shortsOn(b)
      ? `${b.halted}. It opens nothing new until you clear the stop; open trades still close by themselves.`
      : `${b.halted}. It buys nothing new until you clear the stop; automatic selling still works.`) : null,
    single ? null : h("dl", { class: "stats" },
      h("div", null, h("dt", null, "Worth now"), h("dd", { class: "num" }, cash(b.equity, cur))),
      h("div", null, h("dt", null, "Profit or loss"), h("dd", null, plEl(b.pnl, cur, b.pnl_pct, "pl-sm"))),
      h("div", null, h("dt", null, b.shorts && b.shorts.short_value > 0 ? term("Cash free to use", "buying_power") : "Cash not invested"), h("dd", { class: "num" }, cash(freeCash(b), cur))),
      h("div", null, h("dt", null, "You put in"), h("dd", { class: "num" }, cash(b.net_contributed, cur)))),
    pendingApproval(b, data.strategies),
    h("h3", null, b.mode === "trading" ? "Open trades" : "What it holds"),
    list || emptyHoldings(b, m),
    pendingNote(b),
    b.mode === "trading" ? whyPanel(data.why, b, market) : null,
    invNotes.length ? h("ul", { class: "notes" }, invNotes.map((t) => h("li", null, t))) : null,
    h("h3", null, "What happens next"),
    nextList(steps, "Nothing is scheduled."),
    b.mode === "trading" && b.positions.length && b.config ? h("p", { class: "help" }, `Open trades also close by themselves after ${num(b.config.exits && b.config.exits.max_hold_hours, 0)} hours at most.`) : null,
    h("h3", { class: "sr-only" }, "Actions"),
    bookActions(b),
    keep("adv-" + b.id, "Advanced details", b.mode === "investing" ? investingAdvanced(b) : tradingAdvanced(b, data, market)));
}

function numbersBlock(b) {
  const cur = b.currency;
  return kv([
    [term("Total value", "equity"), h("span", { class: "num" }, cash(b.equity, cur))],
    [term(shortsOn(b) ? "Profit locked in by closing trades" : "Profit locked in by selling", "realized"), h("span", { class: "num" }, upDown(b.realized, cur))],
    [term("Profit on what you still hold", "unrealized"), h("span", { class: "num" }, upDown(b.unrealized, cur))],
    [term("Fees paid", "fee"), h("span", { class: "num" }, cash(b.fees_paid, cur))],
    [term("Return ignoring deposits", "twr"), h("span", { class: "num" }, signedPct(b.twr))],
    ["Settings version", String(b.config_version ?? "—")],
  ]);
}

function investingAdvanced(b) {
  const c = b.config || {};
  const cur = b.currency;
  const drift = b.drift || {};
  const thr = (c.rebalance && c.rebalance.drift_threshold) || 0.05;
  const syms = [...new Set([...(c.assets || []).map((a) => a.symbol), ...Object.keys(drift)])];
  const reserve = c.cash_reserve_pct || 0;
  const cashW = b.equity > 0 ? b.cash / b.equity : 0;
  return h("div", { class: "stack" },
    panel("Target mix", { meta: h("span", { class: "muted" }, c.allocation === "auto" ? `picked automatically, re-checked every ${(c.auto || {}).refresh === "quarterly" ? "quarter" : "month"}` : "chosen by you") },
      syms.length ? table([{ label: "Investment" }, { label: "Share now", num: true }, { label: "Target share", num: true }, { label: term("Difference", "drift"), num: true }],
        syms.map((sym) => {
          const d = drift[sym] || {};
          const over = isNum(d.drift) && Math.abs(d.drift) > thr;
          return [h("span", { class: "mono strong" }, shortSym(sym)), pct(isNum(d.current) ? d.current : 0, 1), pct(d.target, 1),
            h("span", { class: over ? "warn-t" : "" }, signedPct(d.drift, 1), over ? " (rebalance due)" : "")];
        }), { caption: "Target mix" }) : empty("Not picked yet", "The app picks the mix as soon as market prices arrive."),
      h("p", { class: "help" }, `A rebalance happens when an investment is more than ${num(thr * 100, 1, 0)} points away from its target share.`)),
    panel(term("Cash cushion", "cash_reserve"), null,
      meter(cashW, Math.max(reserve, cashW, 0.0001) * 1.25, { label: "Cash share of the portfolio", warnAt: 2, text: `${pct(cashW, 1)} cash · cushion ${pct(reserve, 1)}` })),
    panel("The numbers", null, numbersBlock(b)),
    panel("Value over time", null, equityChart(b.equity_series, cur)),
    panel("Orders", { meta: h("span", { class: "muted" }, "newest first, with the safety checks each one passed") }, ordersTable(b.orders || [], cur)),
    panel("Every simulated purchase and sale", null, fillsTable(b.fills || [], cur)));
}

function tradingNumbers(b, c, cur) {
  const sh = b.shorts || {};
  const gross = b.positions.reduce((a, p) => a + Math.abs(p.value), 0);
  const owed = sh.short_value > 0;
  const rows = [[term("Loss if every stop-loss is hit", "open_risk"), h("span", { class: "num" }, cash(b.open_risk, cur))],
    ["Money in open trades", h("span", { class: "num" }, `${pct(b.equity > 0 ? gross / b.equity : 0, 1)} of at most ${pct(c.max_exposure_pct, 0)}` +
      (owed && b.equity > 0 ? `; short sales ${pct(sh.short_value / b.equity, 1)} of at most ${pct(sh.max_short_exposure_pct || 0, 0)}` : ""))]];
  if (owed) {
    rows.push([term("Owed back on short sales", "short_owed"), h("span", { class: "num" }, cash(sh.short_value, cur))]);
    rows.push([term("Cash free to use", "buying_power"), h("span", { class: "num" }, cash(sh.buying_power, cur))]);
  }
  if (sh.borrow_paid > 0) rows.push([term("Borrowing cost paid", "borrow_cost"), h("span", null, h("span", { class: "num" }, cash(sh.borrow_paid, cur)),
    isNum(sh.borrow_bps_per_year) ? h("span", { class: "muted" }, ` (${num(sh.borrow_bps_per_year / 100, 1)}% a year)`) : null)]);
  return rows;
}

function tradingAdvanced(b, data, market) {
  const c = b.config || {};
  const cur = b.currency;
  const symSel = h("select", { id: "chart-sym", "aria-label": "Chart symbol", onchange: (e) => { chartSym[market] = e.target.value; store.refresh(); } },
    (c.symbols || []).map((sym) => h("option", { value: sym, selected: sym === chartSym[market] }, shortSym(sym))));
  const chartBody = data.chartErr ? errorBox(data.chartErr, () => store.refresh())
    : data.chart ? priceChart(data.chart, { onOpen: openDecision, height: 300 }) : empty("No chart yet", "The app has not picked what to watch yet.");
  const used = isNum(b.daily_pnl_pct) && b.day_start_equity > 0 ? Math.max(0, -b.daily_pnl_pct) : 0;
  const lim = b.daily_loss_limit;
  return h("div", { class: "stack" },
    panel("Price chart", { actions: h("label", { class: "inline-label" }, "Show ", symSel) }, chartBody),
    panel(term("Daily loss limit", "daily_loss"), null,
      meter(used, lim, { label: "Daily loss used", text: `${pct(used, 2)} of ${pct(lim, 2)} used today` }),
      h("p", { class: "help" }, shortsOn(b) ? "When the limit is reached, the app opens no new trades until tomorrow (UTC). Open trades still close by themselves."
        : "When the limit is reached, the app stops buying until tomorrow (UTC). Selling continues.")),
    panel("The numbers", null, numbersBlock(b),
      kv(tradingNumbers(b, c, cur))),
    panel(shortsOn(b) ? "Automatic closing rules in place" : "Automatic selling rules in place", null, protectiveList(b.protective || [], cur)),
    panel("Value over time", null, equityChart(b.equity_series, cur)),
    panel("Orders", { meta: h("span", { class: "muted" }, "newest first, with the safety checks each one passed") }, ordersTable(b.orders || [], cur)),
    panel("Every simulated purchase and sale", null, fillsTable(b.fills || [], cur)),
    replayPanel(b, data.strategies));
}

// ===================================================================== activity
const actFilter = { type: "", market: "" };
const TYPE_TABS = [["", "Everything"], ["trade", "Buys and sells"], ["decision", "Decisions"], ["money", "Money and controls"], ["problem", "Problems"]];
const typeOf = (i) => (i.type === "fill" ? "trade" : i.type === "decision" ? "decision" : i.type === "incident" ? "problem" : "money");

export const activityView = {
  title: "Activity",
  load: async () => {
    const [items, decs] = await Promise.all([api.get("activity?limit=200"), api.get("decisions?limit=200").catch(() => [])]);
    return { items, decs };
  },
  render({ items, decs }) {
    const root = h("div", { class: "view" });
    const byId = new Map(decs.map((d) => [d.id, d]));
    root.appendChild(pageHead("Activity", "Everything the app did, newest first, in plain words."));
    const rerender = () => store.refresh();
    root.appendChild(h("div", { class: "filters", role: "group", "aria-label": "Filters" },
      h("div", { class: "pills", role: "group", "aria-label": "Kind of activity" }, TYPE_TABS.map(([v, label]) =>
        h("button", { type: "button", class: "pill", "aria-pressed": String(actFilter.type === v), dataset: { k: "af-" + v }, onclick: () => { actFilter.type = v; rerender(); } }, label))),
      h("label", null, "Market ", h("select", { dataset: { k: "af-market" }, onchange: (e) => { actFilter.market = e.target.value; rerender(); } },
        h("option", { value: "" }, "All markets"), MARKETS.map((m) => h("option", { value: m, selected: actFilter.market === m }, MARKET_LABEL[m]))))));
    const rows = items.filter((i) => (!actFilter.type || typeOf(i) === actFilter.type) && (!actFilter.market || String(i.book_id || "").endsWith(":" + actFilter.market)));
    if (!rows.length) {
      root.appendChild(section("Nothing here yet", null, empty(items.length ? "Nothing matches these filters" : "No activity yet",
        items.length ? "Choose “Everything” to see all activity." : "Purchases, decisions and anything you change will be listed here as they happen.")));
      return root;
    }
    // A decision line already says what was bought or sold, so its fills are listed only under "Buys and sells".
    const fillsOf = new Map();
    for (const i of items) {
      if (i.type !== "fill" || !i.decision_id) continue;
      const mm = i.fill ? null : /^paper (buy|sell) ([\d.eE+-]+) (\S+) @ ([\d,.]+)/.exec(i.text || "");
      const f = i.fill ? { ...i.fill, book_id: i.book_id }
        : mm ? { side: mm[1], symbol: mm[3], notional: Number(mm[2]) * Number(mm[4].replace(/,/g, "")), book_id: i.book_id } : null;
      if (f) fillsOf.set(i.decision_id, [...(fillsOf.get(i.decision_id) || []), f]);
    }
    const listed = new Set(rows.filter((i) => i.type === "decision").map((i) => i.decision_id));
    const groups = new Map();
    for (const i of rows) {
      if (i.type === "fill" && actFilter.type !== "trade" && listed.has(i.decision_id)) continue;
      const d = new Date((i.ts || 0) * 1000);
      const key = `${d.getFullYear()}-${d.getMonth()}-${d.getDate()}`;
      if (!groups.has(key)) groups.set(key, { label: dayTime(i.ts).replace(/,? \d\d:\d\d$/, ""), list: [] });
      const brief = i.type === "decision" ? byId.get(i.decision_id) : null;
      const dfills = brief ? fillsOf.get(i.decision_id) || [] : [];
      const kind = i.type === "fill" ? ((i.fill ? i.fill.side === "sell" : /^paper sell/.test(i.text || "")) ? "sell" : "buy") : dfills.length ? (dfills.every((f) => f.side === "sell") ? "sell" : "buy") : i.type === "incident" ? "problem" : i.type === "cash" ? "cash" : i.type === "control" ? "control"
        : brief && (brief.status === "deferred" || brief.status === "running") ? "wait" : "note";
      groups.get(key).list.push({ ts: i.ts, book: i.book_id, id: i.decision_id, kind, text: activityLine({ ...i, brief, fills: dfills }) });
    }
    for (const g of groups.values()) root.appendChild(section(g.label, null, feed(g.list, "", "")));
    return root;
  },
};

// ===================================================================== settings
let grokNode = null;
window.addEventListener("hashchange", () => { grokNode = null; });

const CADENCE = { none: "never", daily: "every day", weekly: "every week", biweekly: "every two weeks", monthly: "every month" };
const WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];

function configPlain(b) {
  const c = b.config;
  if (!c) return ["Settings are still being applied."];
  if (c.kind === "investing") {
    const mix = (c.assets || []).map((a) => `${shortSym(a.symbol)} ${num(a.weight * 100, 0)}%`).join(", ");
    const pu = c.purchase || {};
    return [
      c.allocation === "auto" ? `Automatic: the app picks what to buy${mix ? ` (now ${mix})` : " as soon as prices arrive"}.` : `Your own picks: ${mix || "none yet"}.`,
      `Buys ${CADENCE[pu.cadence] || pu.cadence}${pu.cadence === "weekly" || pu.cadence === "biweekly" ? ` on ${WEEKDAYS[pu.weekday]}` : ""}; keeps ${pct(c.cash_reserve_pct, 0)} as cash.`,
    ];
  }
  const every = { "15m": "every 15 minutes", "1h": "every hour", "4h": "every 4 hours", "1d": "once a day" }[c.timeframe] || c.timeframe;
  const syms = (c.symbols || []).map(shortSym).join(", ");
  return [
    c.symbols_mode === "auto" ? `Automatic: the app picks what to watch${syms ? ` (now ${syms})` : " as soon as prices arrive"}.` : `Your own picks: ${syms || "none yet"}.`,
    `Looks for a trade ${every}; one losing trade costs at most about ${pct(c.risk_per_trade_pct, 2)} of the portfolio.`,
    ...(b.shorts && b.shorts.active ? ["Can also sell short when a price is falling (paper only)."] : []),
  ];
}

export const settingsView = {
  title: "Settings",
  load: async () => ({ ov: store.overview, limits: store.limits, goal: await api.get("goal").catch(() => null) }),
  render({ ov, limits, goal }, params) {
    const x = store.extra || {};
    const grok = x.grok, prov = x.provider;
    const provider = (prov && prov.provider) || (ov.desk && ov.desk.provider);
    if (!grokNode) grokNode = grokSetup(grok, () => { grokNode = null; store.refresh(); });
    const root = h("div", { class: "view view-narrow" });
    root.appendChild(pageHead("Settings", "Everything works automatically out of the box. Change something only if you want to."));

    root.appendChild(section("Your portfolios", { id: "set-books", meta: h("button", { type: "button", class: "btn btn-sm", onclick: () => openAddBook() }, "Add a portfolio…") },
      h("p", { class: "help" }, "Each portfolio has its own paper money and its own rules. “Automatic” lets the app choose what to buy; “Choose my own” is inside Change settings."),
      ov.books.length ? h("ul", { class: "set-books" }, ov.books.map((b) => h("li", null,
        h("div", { class: "set-b" },
          h("p", { class: "set-n" }, h("strong", null, bookName(b.id).replace(/^./, (ch) => ch.toUpperCase())), " ", bookStatusChip(b), " ", autoBadge(b)),
          configPlain(b).map((t) => h("p", { class: "set-d" }, t))),
        h("div", { class: "controls" },
          h("button", { type: "button", class: "btn", onclick: () => openEditSettings(b.id) }, "Change settings…"),
          h("a", { class: "btn btn-ghost", href: `#/market/${b.market}` }, "Open")))))
        : empty("No portfolios yet", "Finish the setup to create your first one.")));

    root.appendChild(goalSettings(goal, section));

    root.appendChild(section("Who double-checks decisions", { id: "set-reviewer" },
      h("p", { class: "help" }, "The app's own rules always find chances, size orders and set stop-losses. An AI reviewer can read the news first and make a purchase smaller or later, never bigger."),
      providerKeep("settings", prov)));

    const r = ov.desk && ov.desk.grok_bot;
    root.appendChild(section("Grok Bot connection", { id: "set-grok", meta: provider === "grok_bot" ? (grok && grok.webhook_connected ? chip("Connected ✓", "ok") : chip("Not connected yet", "warn")) : chip("Not in use", "muted") },
      provider === "grok_bot"
        ? [h("p", { class: "help" }, "A one-time, three-step connection lets your Grok Bot review decisions using your Grok plan. ", r ? grokRunsText(r) + "." : ""),
          grok && grok.webhook_connected ? keep("grok-steps", "Show the connection steps again", grokNode) : grokNode]
        : [h("p", { class: "help" }, "You are not using Grok Bot as the reviewer, so there is nothing to connect. Choose it above to use it."),
          keep("grok-steps", "Show the connection steps anyway", grokNode)]));

    root.appendChild(section("Appearance", { id: "set-look" }, themePicker()));

    const hard = limits && limits.hard;
    root.appendChild(section("Advanced", { id: "set-advanced" },
      h("p", { class: "help" }, "Technical pages. You never need these for everyday use."),
      h("ul", { class: "links" },
        h("li", null, h("a", { href: "#/system" }, "System status"), h("span", { class: "muted" }, " — is the background engine running, recent errors, price jumps to review")),
        h("li", null, h("a", { href: "#/desk" }, "AI reviewer details"), h("span", { class: "muted" }, " — each AI role, what it costs and its limits")),
        h("li", null, h("a", { href: "#/live" }, "Real money"), h("span", { class: "muted" }, " — shadow test of real-money trading: what would have been ordered, limits, stop button"))),
      keep("hard-limits", "Safety limits that can never be exceeded",
        h("p", { class: "note" }, "Shown for reference. They can only be changed by editing config/risk_limits.yaml and config/market_limits.yaml by hand and restarting. Portfolio settings can only be stricter than these."),
        hard ? limitsTable(hard) : empty("Not available", "The limits could not be loaded."),
        limits ? h("p", { class: "small muted mono nowrap", title: `SHA-256 of config/risk_limits.yaml as loaded: ${limits.hash}` }, `fingerprint ${String(limits.hash).slice(0, 12)}…`) : null),
      keep("shortcuts", "Keyboard shortcuts",
        h("p", null, "Press ", h("kbd", null, "g"), " then: ", h("kbd", null, "h"), " Home, ", h("kbd", null, "c"), " Crypto, ", h("kbd", null, "u"), " US, ", h("kbd", null, "i"), " India, ",
          h("kbd", null, "a"), " Activity, ", h("kbd", null, "s"), " Settings. ", h("kbd", null, "Esc"), " closes a window."))));

    const target = { grok: "set-grok", reviewer: "set-reviewer", advanced: "set-advanced" }[params && params.sub];
    if (target) root.dataset.scrollTo = target;
    return root;
  },
};

function limitsTable(hard) {
  const rows = [];
  const walk = (o, p) => {
    for (const [k, v] of Object.entries(o)) {
      const path = p ? `${p} › ${humanize(k)}` : humanize(k);
      if (v && typeof v === "object" && !Array.isArray(v)) walk(v, path);
      else rows.push([path, Array.isArray(v) ? v.join(", ") : typeof v === "number" && /pct/.test(k) ? pct(v, 2) : typeof v === "boolean" ? (v ? "yes" : "no") : typeof v === "number" ? num(v, 2, 0) : String(v)]);
    }
  };
  walk(hard || {}, "");
  return table([{ label: "Limit" }, { label: "Value", num: true }], rows, { caption: "Safety limits" });
}

export function themePicker() {
  let cur = "dark";
  try { cur = localStorage.getItem("theme") || "dark"; } catch { /* storage blocked */ }
  return h("fieldset", { class: "choices choices-inline" }, h("legend", null, "Colours"),
    ["dark", "light", "system"].map((t) => h("label", { class: "choice choice-sm", for: "th-" + t },
      h("input", { id: "th-" + t, type: "radio", name: "theme", value: t, checked: cur === t, onchange: () => setTheme(t) }),
      h("span", { class: "choice-t" }, t === "system" ? "Match my device" : t === "dark" ? "Dark" : "Light"))));
}

export function setTheme(t) {
  try { localStorage.setItem("theme", t); } catch { /* storage blocked */ }
  document.documentElement.setAttribute("data-theme", t);
  const meta = document.querySelector('meta[name="theme-color"]');
  const light = t === "light" || (t === "system" && matchMedia("(prefers-color-scheme: light)").matches);
  if (meta) meta.setAttribute("content", light ? "#eef2f7" : "#070b12");
  const btn = document.getElementById("theme-btn");
  if (btn) btn.setAttribute("aria-label", `Colours: ${t}. Switch between light and dark`);
}

