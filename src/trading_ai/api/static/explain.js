// Plain-English sentences generated from the data: what the app did, what happens next, what needs the
// user, and what a holding means in money. Nothing here fetches; every function is a pure function of JSON.
import { h, chip, isNum, money, num, price, pct, signedPct, cash, humanize, bookName, shortSym, dur, MARKET_LABEL } from "./dom.js";

const TZ = { crypto: ["UTC", "UTC"], us: ["America/New_York", "New York time"], in: ["Asia/Kolkata", "India time"] };

/** "Monday 16 Nov, 11:00 UTC" in the market's own time zone. */
export function when(ts, market) {
  if (!isNum(ts)) return "—";
  const [tz, label] = TZ[market] || TZ.crypto;
  try {
    const d = new Date(ts * 1000);
    const day = new Intl.DateTimeFormat("en-GB", { timeZone: tz, weekday: "long", day: "numeric", month: "short" }).format(d);
    const t = new Intl.DateTimeFormat("en-GB", { timeZone: tz, hour: "2-digit", minute: "2-digit", hour12: false }).format(d);
    return `${day}, ${t} ${label}`;
  } catch {
    return new Date(ts * 1000).toUTCString();
  }
}

const list = (xs) => (xs.length <= 1 ? xs.join("") : `${xs.slice(0, -1).join(", ")} and ${xs[xs.length - 1]}`);
const short = shortSym;
const marketOf = (bookId) => String(bookId || "").split(":")[1];
const curOf = (bookId) => ({ crypto: "USD", us: "USD", in: "INR" })[marketOf(bookId)] || "";
const cap = (t) => (t ? t.charAt(0).toUpperCase() + t.slice(1) : t);
const stop = (t) => (/[.!?]$/.test(t) ? t : t + ".");

export function bookStatusChip(b) {
  if (b.halted) return chip("Stopped itself", "bad", b.halted);
  if (b.status === "active") return chip("Running", "ok");
  if (b.status === "paused") return chip("Paused", "warn", hasShorts(b) || (b.shorts && b.shorts.active)
    ? "No new trades; open trades still close by themselves." : "No new buys; automatic selling of open trades still works.");
  if (b.status === "disabled") return chip("Switched off", "muted");
  return chip(humanize(b.status), "muted");
}

// ------------------------------------------------------------------ Grok Bot run limits
/**
 * One shape for the two endpoints (overview.desk.grok_bot and grok-bot). A weekly cap of null means
 * "no weekly limit"; 0 is a real cap of zero runs.
 */
export function grokRuns(g) {
  if (!g) return null;
  const today = g.runs_today ?? g.reviews_today ?? 0;
  const week = g.runs_week ?? g.runs_this_week ?? 0;
  const maxDay = g.max_day !== undefined ? g.max_day : g.max_reviews_per_day;
  const maxWeek = g.max_week !== undefined ? g.max_week : g.max_runs_per_week;
  const hasDay = isNum(maxDay);
  const hasWeek = isNum(maxWeek);
  return { today, week, maxDay: hasDay ? maxDay : null, maxWeek: hasWeek ? maxWeek : null,
    dayFull: hasDay && today >= maxDay, weekFull: hasWeek && week >= maxWeek };
}

/** "3 of 24 runs used today" (+ the weekly cap only when one exists). */
export function grokRunsText(g) {
  const r = grokRuns(g);
  if (!r) return "";
  const day = r.maxDay === null ? `${r.today} run${r.today === 1 ? "" : "s"} used today`
    : r.maxDay === 0 ? "Daily cap: 0 (no runs allowed)" : `${r.today} of ${r.maxDay} runs used today`;
  const week = r.maxWeek === null ? "" : r.maxWeek === 0 ? " · weekly cap: 0 (no runs allowed)" : ` · ${r.week} of ${r.maxWeek} this week`;
  return day + week;
}

// ------------------------------------------------------------------ what the app did
const THING = { scheduled_purchase: "the scheduled purchase", rebalance: "the balance check", trade_entry: "a trade",
  trade_exit: "a sale", contribution: "the scheduled top-up", auto_select: "the automatic pick" };

// ------------------------------------------------------------------ paper short selling
/** A fill opens or closes a position; old fills have no effect recorded (a buy opened, a sell closed). */
export const fillEffect = (f) => f.effect || (f.side === "buy" ? "open" : "close");
export const isShortOpen = (f) => f.side === "sell" && f.effect === "open";
export const isBuyBack = (f) => f.side === "buy" && f.effect === "close";
export const isShortDec = (d) => d.direction === "short" || d.action === "enter_short" || !!(d.trigger && d.trigger.direction === "short");
export const hasShorts = (b) => !!b && !!b.shorts && (b.shorts.short_value > 0 || b.shorts.borrow_paid > 0);

/** The verb a fill gets in a sentence: bought, sold short, bought back, sold. */
const fillVerb = (f) => (isShortOpen(f) ? "sold short" : isBuyBack(f) ? "bought back" : f.side === "buy" ? "bought" : "sold");

function fillsPhrase(fills, cur) {
  const by = new Map();
  for (const f of fills) {
    const k = fillVerb(f) + "|" + f.symbol;
    by.set(k, (by.get(k) || 0) + (f.notional || 0));
  }
  const part = (verb) => {
    const xs = [...by].filter(([k]) => k.startsWith(verb + "|")).map(([k, v]) => `${cash(v, cur)} of ${short(k.slice(verb.length + 1))}`);
    return xs.length ? `${verb} ${list(xs)}` : null;
  };
  return ["bought", "sold short", "bought back", "sold"].map(part).filter(Boolean).join(" and ");
}

/**
 * One plain sentence for a decision, e.g. "Skipped buying ETH: price trend is down".
 * `fills` are the fills that belong to it (matched on decision_id) so investing purchases can name what was bought.
 */
export function decisionLine(d, fills = []) {
  const cur = curOf(d.book_id);
  const sym = d.symbol ? short(d.symbol) : "";
  const why = (d.rationale || "").trim();
  const because = why ? `: ${why}` : "";
  const deg = (d.degraded || []).join("; ");
  if (d.kind === "auto_select") {
    return d.action === "update" ? `Updated the automatic picks from market data${because}` : "Re-checked the automatic picks and kept them";
  }
  const sh = d.kind === "trade_entry" && isShortDec(d);
  const entryVerb = sh ? `selling ${sym} short` : `buying ${sym}`;
  if (fills.length) {
    const allShort = fills.every(isShortOpen);
    const tag = { scheduled_purchase: " (scheduled purchase)", rebalance: " to rebalance",
      trade_entry: allShort ? ", expecting the price to fall" : fills.some(isShortOpen) ? "" : " for a short-term trade", trade_exit: "" }[d.kind] || "";
    return `${cap(fillsPhrase(fills, cur))}${tag}`;
  }
  if (d.status === "running") return `Waiting for the AI review before ${d.kind === "trade_entry" ? entryVerb : "going ahead with " + (THING[d.kind] || humanize(d.kind))}`;
  if (d.status === "deferred") return `Postponed ${sym ? entryVerb : THING[d.kind] || humanize(d.kind)}${deg ? `: ${deg}` : because}`;
  if (d.status === "skipped" || d.action === "skip") {
    if (sh) return `Skipped selling ${sym} short${because}`;
    return `Skipped ${d.kind === "trade_exit" ? "selling" : "buying"}${sym ? " " + sym : ""}${because}`;
  }
  if (d.action === "hold") return d.kind === "rebalance" ? `Checked the mix and changed nothing${because}` : `Held and changed nothing${because}`;
  if (d.status === "failed" || d.status === "error") return `Could not finish ${THING[d.kind] || humanize(d.kind)}${because}`;
  if (d.status === "executed") {
    if (d.kind === "trade_entry") return sh ? `Sold ${sym} short, expecting the price to fall${because}` : `Bought ${sym} for a short-term trade${because}`;
    if (d.kind === "trade_exit") return `Sold ${sym}${because}`;
    if (d.kind === "scheduled_purchase") return "Placed the scheduled purchase orders";
    if (d.kind === "rebalance") return "Rebalanced the mix back toward its targets";
  }
  if (d.kind === "trade_entry") return `Decided to ${sh ? `sell ${sym} short` : `buy ${sym}`}; the order is waiting for a price${because}`;
  if (d.kind === "trade_exit") return `Decided to sell ${sym}${because}`;
  if (d.kind === "scheduled_purchase") return `Scheduled purchase decided; orders are waiting for a price${because}`;
  if (d.kind === "contribution") return "Added the scheduled top-up";
  return `${cap(humanize(d.kind))}${sym ? " " + sym : ""}: ${humanize(d.action || d.status)}`;
}

export function fillLine(f) {
  const cur = curOf(f.book_id);
  return `${cap(fillVerb(f))} ${cash(f.notional, cur)} of ${short(f.symbol)} at ${price(f.price)}` +
    (fillEffect(f) === "close" && isNum(f.realized) && Math.abs(f.realized) >= 0.005 ? ` (${f.realized > 0 ? "profit" : "loss"} ${cash(Math.abs(f.realized), cur)})` : "");
}

/** Merge recent decisions and fills into one newest-first list of sentences. Fills of a listed decision fold into it. */
export function recentLines(decisions, fills, max = 8) {
  const byDec = new Map();
  for (const f of fills || []) if (f.decision_id) byDec.set(f.decision_id, [...(byDec.get(f.decision_id) || []), f]);
  const seen = new Set();
  const out = [];
  for (const d of decisions || []) {
    seen.add(d.id);
    const fs = byDec.get(d.id) || [];
    out.push({ ts: d.decided_at || d.created_at, book: d.book_id, text: decisionLine(d, fs), id: d.id,
      kind: fs.length ? (fs.some((f) => f.side === "sell") && !fs.some((f) => f.side === "buy") ? "sell" : "buy")
        : d.status === "deferred" || d.status === "running" ? "wait" : "note" });
  }
  for (const f of fills || []) {
    if (f.decision_id && seen.has(f.decision_id)) continue;
    out.push({ ts: f.ts, book: f.book_id, text: fillLine(f), id: f.decision_id, kind: f.side === "sell" ? "sell" : "buy" });
  }
  return out.sort((a, b) => (b.ts || 0) - (a.ts || 0)).slice(0, max);
}

const CONTROL = { pause: "Paused", resume: "Resumed", disable: "Switched off", enable: "Switched on", reset_halt: "Cleared the automatic stop", assign_legacy: "Moved in the earlier portfolio" };

/** One sentence for a row of GET activity. */
export function activityLine(i) {
  const cur = curOf(i.book_id);
  if (i.type === "decision" && i.brief) return decisionLine(i.brief, i.fills || []);
  if (i.type === "fill") {
    const f = i.fill;
    if (f && (isShortOpen(f) || isBuyBack(f))) {
      const pl = isBuyBack(f) && isNum(f.realized) && Math.abs(f.realized) >= 0.005
        ? ` (${f.realized > 0 ? "profit" : "loss"} ${cash(Math.abs(f.realized), cur)})` : "";
      return `${cap(fillVerb(f))} ${num(Math.abs(f.qty), 6)} ${short(f.symbol)} at ${price(f.price)}${pl}`;
    }
    const m = /^paper (buy|sell) ([\d.eE+-]+) (\S+) @ ([\d,.]+)/.exec(i.text || "");
    return m ? `${m[1] === "buy" ? "Bought" : "Sold"} ${m[2]} ${short(m[3])} at ${m[4]}` : cap(i.text || "");
  }
  if (i.type === "control") {
    const m = /^(\w+)( \+ close positions)?: (\w+)/.exec(i.text || "");
    if (!m) return cap(i.text || "");
    return `${CONTROL[m[1]] || cap(humanize(m[1]))}${m[2] ? " and sold everything" : ""}${m[3] === "applied" ? "" : ` (${humanize(m[3])})`}`;
  }
  if (i.type === "cash") {
    const m = /^([a-z ]+) (-?[\d,.]+): (\w+)/.exec(i.text || "");
    if (!m) return cap(i.text || "");
    const amt = Math.abs(Number(m[2].replace(/,/g, "")));
    const tail = m[3] === "applied" ? "" : ` (${humanize(m[3])})`;
    if (/transfer/.test(m[1])) return `Moved ${cash(amt, cur)} ${/out/.test(m[1]) ? "out to" : "in from"} another portfolio${tail}`;
    const verb = /out/.test(m[1]) ? "Took out" : /contribution|capital|initial|setup/.test(m[1]) ? "Added" : cap(m[1]);
    return `${verb} ${cash(amt, cur)} of paper money${tail}`;
  }
  if (i.type === "incident") return `Problem in the ${serviceName((i.text || "").split(":")[0])}: ${i.detail || humanize((i.text || "").split(": ")[1] || "")}`;
  return cap(i.text || "");
}

// ------------------------------------------------------------------ what happens next
/** [{at, text, paused}] for one book, in plain words. */
export function nextSteps(b, marketInfo) {
  const c = b.config || {};
  const cur = b.currency;
  const out = [];
  const off = b.status !== "active" || !!b.halted;
  for (const a of b.next_actions || []) {
    let text;
    if (a.kind === "scheduled purchase") {
      const assets = (c.assets || []).map((x) => short(x.symbol));
      text = assets.length ? `${(b.positions || []).length ? "Buy more" : "First purchase: buy"} ${list(assets.slice(0, 4))}${assets.length > 4 ? " and others" : ""}${(b.positions || []).length ? " with spare cash" : ""}`
        : "First purchase, once the app has picked what to buy";
    } else if (a.kind.startsWith("contribution")) {
      text = `Add ${cash(c.contribution && c.contribution.amount, cur)} of new paper money`;
    } else if (a.kind.startsWith("rebalance")) {
      text = "Check the mix is still on target (changes nothing unless it has drifted)";
    } else if (a.kind.startsWith("scan")) {
      const syms = (c.symbols || []).map(short);
      text = syms.length ? `Look for a trade in ${list(syms.slice(0, 4))}${syms.length > 4 ? " and others" : ""}` : "Look for a trade, once the app has picked what to watch";
    } else text = cap(a.kind);
    out.push({ at: a.at, text, paused: off || !!a.suspended, routine: a.kind.startsWith("rebalance") });
  }
  out.sort((x, y) => x.at - y.at);
  if (marketInfo && b.market !== "crypto" && marketInfo.session_open === false && isNum(marketInfo.next_open)) {
    for (const s of out) if (!s.paused && s.at < marketInfo.next_open && !s.routine) s.note = "waits for the market to open";
  }
  return out;
}

/** The headline plan for a book: the first step that actually does something. */
export function headlineNext(b, marketInfo) {
  const steps = nextSteps(b, marketInfo);
  return steps.find((s) => !s.routine) || steps[0] || null;
}

// ---------------------------------------------------------------- scheduled purchases: why these amounts
const PURCHASE_TRIES = 4; // the first try plus 3 retries (desk/scheduler.py MAX_PURCHASE_RETRIES)
const CADENCE_WORD = { daily: "daily", weekly: "weekly", biweekly: "two-weekly", monthly: "monthly" };

/** Why a purchase ran now: {kind: initial|scheduled|retry|unknown, cadence, tryNo, base}. */
export function purchaseOccasion(d) {
  const tr = d.trigger || {};
  const period = String(tr.period || "");
  const m = /^(.*):retry(\d+)$/.exec(period);
  const base = m ? m[1] : period;
  const cadence = tr.cadence || (/^\d{4}-W\d{2}$/.test(base) ? "weekly" : /^\d{4}-B\d{2}$/.test(base) ? "biweekly"
    : /^\d{4}-\d{2}-\d{2}$/.test(base) ? "daily" : /^\d{4}-\d{2}$/.test(base) ? "monthly" : null);
  if (m) return { kind: "retry", tryNo: Number(m[2]) + 1, initial: base === "initial", cadence };
  if (base === "initial") return { kind: "initial", tryNo: 1 };
  if (cadence) return { kind: "scheduled", cadence, tryNo: 1 };
  return { kind: "unknown", tryNo: 1 };
}

function occasionSentence(o) {
  if (o.kind === "initial") return "This was the first purchase: this portfolio is set to invest its starting money right away.";
  if (o.kind === "retry") {
    const what = o.initial ? "first" : `${CADENCE_WORD[o.cadence] || ""} scheduled`.trim();
    const earlier = o.tryNo > 2 ? `the earlier ${o.tryNo - 1} tries` : "the earlier try";
    return `This was try ${o.tryNo} at the ${what} purchase: ${earlier} bought nothing.`;
  }
  if (o.kind === "scheduled") return `This was the ${CADENCE_WORD[o.cadence] || o.cadence} scheduled purchase.`;
  return "This was a scheduled purchase.";
}

/** The money and the per-asset split behind an investing purchase, from the stored plan. Nothing is estimated:
 * figures that cannot be recovered exactly are left out (money: null). */
export function purchaseFacts(d) {
  const pl = d.plan || {};
  const drift = pl.drift || {};
  const tr = d.trigger || {};
  const b = pl.budget || null;
  const expl = (pl.explanation || []).map(String);
  let m = null;
  if (b && isNum(b.equity) && isNum(b.cash)) {
    const reserve = b.reserve || 0, avail = b.deployable || 0;
    m = { equity: b.equity, cash: b.cash, reservePct: b.reserve_pct || 0, reserve, avail, feeKnown: isNum(b.fee_rate),
          fee: Math.max(0, b.cash - reserve - avail) };
  } else {
    const rows = Object.values(drift).filter((r) => isNum(r.equity_target) && r.equity_target > 0 && isNum(r.gap_value));
    const eqs = rows.map((r) => (r.gap_value + (r.value || 0)) / r.equity_target);
    if (eqs.length && Math.max(...eqs) - Math.min(...eqs) <= 0.01) {
      const equity = eqs[0];
      const r0 = rows.find((r) => isNum(r.target) && r.target > 0);
      const reservePct = r0 ? Math.max(0, 1 - r0.equity_target / r0.target) : 0;
      const held = Object.values(drift).reduce((a, r) => a + (r.value || 0), 0);
      const cashBefore = equity - held, reserve = reservePct * equity;
      const feeKnown = isNum(tr.fee_rate);
      const avail = Math.max(0, feeKnown ? (cashBefore - reserve) / (1 + tr.fee_rate) : cashBefore - reserve);
      m = { equity, cash: cashBefore, reservePct, reserve, avail, feeKnown, fee: feeKnown ? Math.max(0, cashBefore - reserve - avail) : 0 };
    }
  }
  const method = b && b.method ? b.method : expl.some((x) => /in proportion to their shortfall/.test(x)) ? "shortfall"
    : expl.some((x) => /all shortfalls filled/.test(x)) ? "fill_then_weights" : null;
  const skipped = b && b.skipped ? { ...b.skipped } : {};
  if (!b) for (const x of expl) { const r = /^(.+?): ([\d,.]+) is below the minimum trade, skipped$/.exec(x); if (r) skipped[r[1]] = Number(r[2].replace(/,/g, "")); }
  const legs = (pl.legs || []).filter((l) => l.side === "buy");
  const orders = (d.orders || []).filter((o) => o.side === "buy" && o.purpose !== "opportunity_buy");
  const orderIds = new Set(orders.map((o) => o.id));
  const fills = (d.fills || []).filter((f) => f.side === "buy" && orderIds.has(f.order_id));
  const syms = [...new Set([...Object.keys(drift), ...legs.map((l) => l.symbol), ...orders.map((o) => o.symbol)])];
  const sum = (xs, k) => xs.reduce((a, x) => a + (x[k] || 0), 0);
  const rows = syms.map((sym) => {
    const r = drift[sym] || {};
    const myLegs = legs.filter((l) => l.symbol === sym);
    const myOrders = orders.filter((o) => o.symbol === sym);
    const myFills = fills.filter((f) => f.symbol === sym);
    const planned = b && b.alloc && isNum(b.alloc[sym]) ? b.alloc[sym] : sum(myLegs, "notional");
    return {
      sym, target: isNum(r.target) ? r.target : 0, inMix: isNum(r.target) && r.target > 0,
      targetValue: m && isNum(r.equity_target) ? r.equity_target * m.equity : null,
      held: r.value || 0, below: isNum(r.gap_value) ? Math.max(0, r.gap_value) : null, above: isNum(r.gap_value) ? Math.max(0, -r.gap_value) : 0,
      planned, nLegs: myLegs.length, skipped: skipped[sym] || 0,
      ordered: sum(myOrders, "notional"), orders: myOrders, bought: sum(myFills, "notional"), fee: sum(myFills, "fee"),
    };
  }).sort((a, b2) => (b2.planned - a.planned) || (Number(b2.inMix) - Number(a.inMix)) || a.sym.localeCompare(b2.sym));
  const nothingHeld = Object.values(drift).every((r) => !(r.value > 0));
  const reviewed = (d.steps || []).some((s) => s.used_llm || s.provider === "grok_bot");
  return { money: m, method, skipped, rows, nothingHeld, reviewed, allocation: b ? b.allocation || null : null,
           minTrade: isNum(tr.min_trade) ? tr.min_trade : (b && b.min_trade), occasion: purchaseOccasion(d),
           totals: { planned: rows.reduce((a, r) => a + r.planned, 0), skipped: rows.reduce((a, r) => a + r.skipped, 0),
                     bought: rows.reduce((a, r) => a + r.bought, 0), held: rows.reduce((a, r) => a + r.held, 0),
                     below: rows.reduce((a, r) => a + (r.below || 0), 0), fee: rows.reduce((a, r) => a + r.fee, 0) },
           orders, fills };
}

/** The rule clause: why these amounts (S3 of the design). */
export function purchaseRuleSentence(f, cur) {
  const m = f.money;
  if (!m || !f.method) return "It split the spare cash to move each asset toward its target share.";
  let money = `After keeping ${cash(m.reserve, cur)} (${pct(m.reservePct, 0)}) as your safety cushion`;
  if (m.reservePct <= 0) money = "After";
  if (m.fee >= 0.005) money += `${m.reservePct > 0 ? " and" : ""} ${cash(m.fee, cur)} for fees`;
  money = m.reservePct <= 0 && m.fee < 0.005 ? `It had ${cash(m.avail, cur)} to invest` : `${money}, it had ${cash(m.avail, cur)} to invest`;
  if (f.nothingHeld) return `${money}, and because nothing was held yet, split it by each asset's target share.`;
  if (f.method === "shortfall") {
    const none = f.rows.filter((r) => r.inMix && r.below !== null && r.below <= 0.005).map((r) => short(r.sym));
    return `${money}, which was not enough to bring every asset up to its target, so each asset got cash in proportion to how far below target it was${none.length ? `; ${list(none)} ${none.length > 1 ? "were" : "was"} already at or above target and got none` : ""}.`;
  }
  return `${money}, which was enough to bring every asset up to its target (${cash(f.totals.below, cur)} in total); the remaining ${cash(Math.max(0, m.avail - f.totals.below), cur)} was split by target share.`;
}

function purchaseSummary(d, cur, fills) {
  const f = purchaseFacts(d);
  const parts = [];
  const occ = occasionSentence(f.occasion);
  const n = f.orders.length;
  const stillOpen = f.orders.filter((o) => o.status === "pending" || o.status === "claimed");
  if (fills.length) {
    const assets = new Set(fills.map((x) => x.symbol)).size;
    parts.push(assets > 3 ? `The app bought ${assets} assets for ${cash(fills.reduce((a, x) => a + (x.notional || 0), 0), cur)} in total (paper).`
      : `The app ${fillsPhrase(fills, cur)} (paper).`);
    parts.push(occ, purchaseRuleSentence(f, cur));
    const filledOrders = new Set(f.fills.map((x) => x.order_id));
    if (n && filledOrders.size < n) parts.push(`${filledOrders.size} of ${n} paper buy orders were filled (${cash(f.totals.bought, cur)}); the table shows the rest.`);
  } else if (n) {
    const total = f.orders.reduce((a, o) => a + (o.notional || 0), 0);
    if (stillOpen.length === n) {
      parts.push(`The app placed ${n} paper buy order${n > 1 ? "s" : ""} worth ${cash(total, cur)}; ${n > 1 ? "they are" : "it is"} waiting to be filled.`, occ, purchaseRuleSentence(f, cur));
    } else if (f.orders.every((o) => o.status === "expired" || stillOpen.includes(o))) {
      parts.push(`The app placed ${n} paper buy order${n > 1 ? "s" : ""}, but none was filled before ${n > 1 ? "they" : "it"} ran out of time, so nothing was bought.`, occ);
      parts.push(f.occasion.tryNo >= PURCHASE_TRIES ? "This was the last try; the cash waits for the next scheduled purchase." : "It tries again about a day later.");
    } else if (f.orders.every((o) => o.status === "rejected" || o.status === "cancelled")) {
      const reasons = [...new Set(f.orders.map((o) => o.reason).filter(Boolean))];
      parts.push(`The app placed ${n} paper buy order${n > 1 ? "s" : ""} but none could be bought (${reasons[0] || "refused"}${reasons.length > 1 ? ", and others" : ""}). It does not retry these; the cash waits for the next scheduled purchase.`, occ);
    } else {
      parts.push(`The app placed ${n} paper buy orders; none has been filled yet. The table shows each one.`, occ);
    }
  } else if (d.action === "hold" || d.status === "decided") {
    const m = f.money;
    const minT = isNum(f.minTrade) ? cash(f.minTrade, cur) : null;
    if (m && m.reservePct > 0 && m.cash <= m.reserve) {
      parts.push(`The app bought nothing: the cash (${cash(m.cash, cur)}) was ${m.cash < m.reserve ? "below" : "not above"} your ${pct(m.reservePct, 0)} safety cushion (${cash(m.reserve, cur)}).`);
    } else if (m && minT && m.avail < f.minTrade) {
      parts.push(`The app bought nothing: only ${cash(m.avail, cur)} of cash was above your ${pct(m.reservePct, 0)} safety cushion, less than the smallest allowed purchase (${minT}).`);
    } else if (m && Object.keys(f.skipped).length) {
      parts.push(`The app bought nothing: it had ${cash(m.avail, cur)} to invest, but each asset's share was below the smallest allowed purchase${minT ? ` (${minT})` : ""}, so the cash stays.`);
    } else {
      parts.push(stop(`The app bought nothing: ${d.rationale || (d.final && d.final.rationale) || "there was no spare cash to invest"}`));
    }
    parts.push(occ);
  } else return null;
  for (const [sym, amt] of Object.entries(f.skipped)) {
    if (amt > 0) parts.push(`${short(sym)}'s share (${cash(amt, cur)}) was below the smallest allowed purchase${isNum(f.minTrade) ? ` (${cash(f.minTrade, cur)})` : ""}, so it stays in cash.`);
  }
  const advice = ((d.final && d.final.guards && d.final.guards.investing_advice) || []).filter((t) => !String(t).startsWith("accepted_opportunities:"));
  if (advice.length) parts.push("Grok Bot's advice changed the split within fixed limits; the table shows the rule's amounts and what was ordered.");
  return parts;
}

/** One plain sentence (or two) at the top of the decision page. */
export function decisionSummary(d) {
  if (d.kind === "auto_select") {
    const pl = d.plan || {};
    const w = pl.weights || {};
    const mix = Object.keys(w).length ? Object.entries(w).map(([s, x]) => `${short(s)} ${pct(x, 1)}`).join(", ") : (pl.symbols || []).map(short).join(", ");
    const out = (pl.phase_out || []).length ? ` Sold at the next rebalance because they dropped out: ${pl.phase_out.map(short).join(", ")}.` : "";
    return d.action === "update"
      ? `The app updated this portfolio's automatic picks from market data (no AI, no cost): ${mix}.${out} Purchases now aim at this mix.`
      : `The app re-checked the automatic picks and kept them (${mix}): the market had not moved enough to justify trading.`;
  }
  const cur = curOf(d.book_id);
  const fills = d.fills || [];
  const steps = d.steps || [];
  const sh = d.kind === "trade_entry" && isShortDec(d);
  const setup = d.trigger && d.trigger.setup;
  const entryWhy = sh
    ? (setup ? `the app spotted a ${humanize(setup)} pattern pointing down and judged it worth the fees and the borrowing cost` : "the app spotted a falling pattern worth the fees and the borrowing cost")
    : (setup ? `the app spotted a ${humanize(setup)} pattern and judged it worth the costs` : "the app spotted a pattern worth the costs");
  const backs = fills.filter(isBuyBack);
  const why = { scheduled_purchase: "it was the scheduled purchase", rebalance: "the mix had moved away from its targets", trade_entry: entryWhy,
    trade_exit: backs.length ? "a condition for closing the trade was reached" : "a selling condition was reached", contribution: "a scheduled top-up was due" }[d.kind] || humanize(d.kind);
  const parts = [];
  const purchase = d.kind === "scheduled_purchase" && (d.plan || d.orders?.length || fills.length) ? purchaseSummary(d, cur, fills) : null;
  if (purchase) {
    parts.push(...purchase);
  } else if (fills.length) {
    const res = backs.reduce((a, f) => a + (isNum(f.realized) ? f.realized : 0), 0);
    const opens = fills.filter(isShortOpen);
    if (sh && opens.length && backs.length) {
      parts.push(`The app ${fillsPhrase(opens, cur)} (paper) because ${why}, and later bought it back for ${cash(backs.reduce((a, f) => a + (f.notional || 0), 0), cur)}.`);
    } else {
      parts.push(`The app ${fillsPhrase(fills, cur)} (paper) because ${why}.`);
      if (opens.length) parts.push("A short sale gains if the price falls and loses if it rises; a stop-loss buys it back automatically.");
    }
    if (backs.length && Math.abs(res) >= 0.005) parts.push(`That closed the short sale with a ${res > 0 ? "profit" : "loss"} of ${cash(Math.abs(res), cur)} after fees.`);
  } else if ((d.orders || []).length) {
    const o = d.orders[0];
    const what = o.purpose === "entry_short" ? `a paper order to sell ${short(o.symbol)} short`
      : o.side === "buy" && o.reduce_only ? `a paper order to buy back ${short(o.symbol)}` : `a paper ${o.side} order for ${short(o.symbol)}`;
    parts.push(`The app created ${what} because ${why}; the order is ${humanize(o.status)}${o.reason ? ` (${o.reason})` : ""}.`);
  } else if (d.status === "running") parts.push(`The app is waiting for the Grok Bot review before acting because ${why}.`);
  else if (d.status === "deferred") parts.push(`This decision was postponed and will be retried${(d.degraded || []).length ? `: ${d.degraded.join("; ")}` : ""}.`);
  else if (d.action === "hold") parts.push(stop(`The app changed nothing: ${d.rationale || "no action was needed"}`));
  else if (d.status === "skipped" || d.action === "skip") parts.push(`${stop(`The app looked at this and skipped it: ${d.rationale || "it did not clear the cost or safety bar"}`)} Skipping is normal.`);
  else parts.push(`Outcome: ${humanize(d.action || d.status)}. ${d.rationale || ""}`);
  const usedAI = steps.some((s) => s.used_llm);
  const deg = d.degraded || [];
  // Word-bounded: "unavailable" contains the letters "ai", which must not count as an AI outage.
  const aiDown = deg.some((x) => /\bdesk lead\b|\bbudget\b|\bmodel\b/i.test(x)) || steps.some((s) => /^deterministic/i.test(s.fallback || ""));
  const rulesMode = steps.length && steps.every((s) => s.status === "rules" || s.status === "skipped");
  const botOff = steps.some((s) => /webhook not connected/i.test(s.fallback || ""));
  if (rulesMode) parts.push("No AI was used; the app's rules decided, as you set it up.");
  else if (!steps.length || !usedAI) parts.push(botOff ? "No AI was used: Grok Bot was not connected yet, so the rule ran exactly as set up." : "No AI was used; the rule ran exactly as set up.");
  else if (aiDown) parts.push("Part of the AI review was unavailable, so the rule ran as set up for that part.");
  // One Grok Bot news review covers every asset it was asked about, so a missing per-asset slot is not a gap.
  const news = steps.filter((s) => s.role === "news");
  const newsGaps = deg.filter((x) => /news unavailable/i.test(x));
  if (newsGaps.length && !news.some((s) => s.status === "ok")) parts.push("No news could be checked for this decision.");
  else if (newsGaps.length && !news.some((s) => s.status === "ok" && s.provider === "grok_bot")) {
    parts.push(`News could not be checked for ${newsGaps.map((x) => short(x.replace(/^news unavailable for /i, ""))).join(", ")}.`);
  }
  if (deg.some((x) => /forecast unavailable/i.test(x))) parts.push("No current price forecast existed (forecasts are for reference only and never decide).");
  const sm = d.final && d.final.size_multiplier;
  if (isNum(sm) && sm < 1 && fills.length) parts.push(`The AI reviewer reduced the size to ${pct(sm, 0)} of the plan.`);
  const other = deg.filter((x) => !/ai|budget|model|desk/i.test(x));
  if (other.length) parts.push(`Note: ${other.join("; ")}.`);
  return parts.join(" ");
}

/** What an older-engine strategy candidate is and how it really did in its test (GET /api/strategies row). */
export function legacyStrategyText(sv) {
  const t = sv.tested || {};
  const parts = ["A variation of the older trading engine's strategy, which trades only the pre-upgrade paper account; your portfolios never use it."];
  if (isNum(t.return) && isNum(t.current_return)) {
    parts.push(`In its test it returned ${signedPct(t.return, 1)}; the strategy it would replace returned ${signedPct(t.current_return, 1)}.`);
    if (t.return < 0) parts.push(t.return > t.current_return ? "It lost money and qualified only by losing less." : "It lost money.");
  } else parts.push("No test result is stored for it.");
  return parts.join(" ");
}

/** "BTC is 4 points below its 60% target, so the next purchase will favour it" */
export function holdingNotes(b) {
  const drift = b.drift || {};
  const cur = b.currency;
  const thr = (b.config && b.config.rebalance && b.config.rebalance.drift_threshold) || 0.05;
  const out = [];
  for (const [sym, d] of Object.entries(drift)) {
    const gapPts = (d.target - d.current) * 100;
    if (!isNum(gapPts)) continue;
    if (gapPts > 0.5) out.push(`${short(sym)} is ${num(gapPts, 1)} points below its ${pct(d.target, 0)} target share, so the next purchase will favour it.`);
    else if (gapPts < -0.5) out.push(`${short(sym)} is ${num(-gapPts, 1)} points above its ${pct(d.target, 0)} target share, so new cash goes to the others first${Math.abs(d.drift) > thr ? "; it is far enough off that a rebalance may sell a little" : ""}.`);
  }
  if (!out.length && Object.keys(drift).length) out.push("Your holdings match the target mix (within half a point).");
  const reserve = (b.config && b.config.cash_reserve_pct) || 0;
  const waiting = b.cash - reserve * b.equity;
  if (b.equity > 0 && waiting > 0.005 * b.equity) out.push(`${cash(waiting, cur)} of cash above your ${pct(reserve, 0)} safety cushion is not invested yet; the next scheduled purchase invests it.`);
  return out;
}

/** "Sells automatically if the price falls to 64,198 (you would lose about $7 more) or rises to 66,724." */
export function positionNote(p, cur) {
  const bits = [];
  if (p.side === "short" || p.qty < 0) {
    if (isNum(p.stop)) bits.push(`rises to ${price(p.stop)} (stop-loss${isNum(p.open_risk) ? `: about ${cash(p.open_risk, cur)} more lost from here` : ""})`);
    if (isNum(p.target)) bits.push(`falls to ${price(p.target)} (take-profit: about ${cash(p.qty * (p.target - p.avg_cost), cur)} gained)`);
    return bits.length ? `Buys back automatically if the price ${bits.join(" or ")}.` : "";
  }
  if (isNum(p.stop)) bits.push(`falls to ${price(p.stop)} (stop-loss${isNum(p.open_risk) ? `: about ${cash(p.open_risk, cur)} more lost from here` : ""})`);
  if (isNum(p.target)) bits.push(`rises to ${price(p.target)} (take-profit: about ${cash(p.qty * (p.target - p.avg_cost), cur)} gained)`);
  return bits.length ? `Sells automatically if the price ${bits.join(" or ")}.` : "";
}

// ------------------------------------------------------------------ needs your attention
const SERVICE = { marketdata: "crypto price feed", stocks: "stock price feed", risk: "order engine", orchestrator: "decision engine",
  supervisor: "supervisor", forecast: "price forecaster", api: "web page server" };
export const serviceName = (n) => SERVICE[n] || `${n} service`;


/**
 * The "Needs your attention" checklist. Pure function of what the API returned:
 *   ov        GET /api/v2/overview (required)
 *   grok      GET /api/v2/grok-bot (or null)
 *   status    GET /api/status (or null): flags.kill_switch / flags.trading_paused
 *   strategies GET /api/v2/strategies (or null): tested settings waiting for approval
 *   legacyStrategies GET /api/strategies (or null): older strategies approved from the command line
 *   markets   {market: GET /api/v2/markets/{m}} (optional): orders waiting for a price
 * Returns [{level: "problem"|"action"|"info", title, text, link, linkText}], most urgent first.
 */
export function buildAttention({ ov, grok = null, status = null, strategies = null, legacyStrategies = null, markets = null, live = null }) {
  const items = [];
  const add = (level, title, text, link, linkText) => items.push({ level, title, text, link: link || null, linkText: linkText || null });
  if (!ov) return items;
  const books = ov.books || [];
  const has = (m) => books.some((b) => b.market === m);
  const services = ov.services || {};
  const names = Object.keys(services);
  const flags = (status && status.flags) || {};

  // ---- emergency stops
  const flagOn = (k) => flags[k] && flags[k].active;
  if (flagOn("kill_switch")) add("problem", "The emergency stop is on", `${stop(flags.kill_switch.reason || "A safety check tripped it")} Nothing new is bought in any portfolio; selling still works. Reset it from the command line with “trading-ai kill-switch reset” once you understand why.`, "#/system", "See details");
  if (flagOn("trading_paused")) add("problem", "All buying is paused", `${stop(flags.trading_paused.reason || "Paused for the whole app")} Selling still works.`, "#/system", "See details");

  // ---- real money (Settings > Advanced > Real money). Only when a live book exists; never mixed into paper figures.
  const liveBooks = ((live && live.books) || []).filter((b) => b.stage !== "off");
  if (liveBooks.length && live.executor && !live.executor.running) add("problem", "Real-money executor is not running", "Shadow orders are not being recorded. Start it on the server.", "#/live", "See details");
  const liveHalted = liveBooks.find((b) => b.halted_reason);
  if (liveHalted) add("info", "Real-money trading is halted", liveHalted.halted_reason, "#/live", "See details");

  // ---- background engine
  const engineOff = ov.setup_done && !names.length;
  if (engineOff) {
    add("problem", "The background engine is not running", "Nothing is priced, bought or sold until it runs. Start it on the computer that hosts the app with “trading-ai run”.", "#/system", "System status");
  } else {
    for (const [n, s] of Object.entries(services)) {
      if (n === "api" || n === "stocks") continue;
      if (s.status === "degraded" || s.status === "error") add("problem", `The ${serviceName(n)} reports a problem`, stop(cap((s.info && (s.info.error || s.info.reason)) || "It is running but something is failing; see System status for the details")), "#/system", "System status");
    }
  }

  // ---- a price feed that never reported while the rest of the engine runs
  if (!engineOff && ov.setup_done) {
    if (has("crypto") && !services.marketdata) add("problem", "The crypto price feed is not running", "Crypto prices are not updating, so nothing is bought or sold there and values use the last price seen. Start all of the app's services with “trading-ai run”.", "#/market/crypto", "Open Crypto");
    if ((has("us") || has("in")) && !services.stocks) add("problem", "The stock price feed is not running", "Share prices are not updating, so stock portfolios cannot trade and values use the last price seen. Start all of the app's services with “trading-ai run”.", has("us") ? "#/market/us" : "#/market/in", "Open");
  }

  // ---- stock data (the `stocks` heartbeat reports one status per market)
  const stocks = services.stocks && services.stocks.info;
  for (const m of ["us", "in"]) {
    const st = stocks && stocks[m];
    if (!st || !st.status) continue;
    const label = m === "us" ? "US stocks" : "Indian stocks";
    const lvl = has(m) ? "action" : "info";
    if (st.status === "unavailable" && /TIINGO/i.test(st.reason || "")) {
      add(lvl, "US stocks have no price data", "US stocks need a free data key from tiingo.com. Create one, then on your computer run deploy\\set-secrets.ps1 and paste it at step 6 (US stocks price data). Until then US portfolios cannot trade.", "#/market/us", "Open US stocks");
    } else if (st.status === "unavailable") {
      add(lvl, `${label} have no price data`, `${stop(cap(st.reason || "The data source is not available"))} Until it works, ${label} portfolios cannot trade.`, `#/market/${m}`, `Open ${label}`);
    } else if (st.status === "disabled") {
      if (has(m)) add("info", `${label} are switched off`, `The ${label} data feed is disabled in the app's configuration, so this portfolio cannot trade.`, `#/market/${m}`, `Open ${label}`);
    } else if (st.status === "degraded" && has(m)) {
      add("info", `${label} prices are patchy`, stop(cap(st.reason || "Some prices could not be fetched; the app keeps retrying")), `#/market/${m}`, `Open ${label}`);
    }
  }

  // ---- AI reviewer
  const desk = ov.desk || {};
  const models = desk.models || {};
  if (desk.provider === "grok_bot") {
    const connected = grok ? grok.webhook_connected : models.status !== "not_connected";
    if (!connected) add("action", "Grok Bot is not connected", "Your AI reviewer is set to Grok Bot, but the one-time connection is not finished. Until then investing follows the app's rules and new short-term trades wait. Stop-losses always work.", "#/settings/grok", "Connect Grok Bot");
    const r = grokRuns(desk.grok_bot);
    if (connected && r && (r.maxDay === 0 || r.maxWeek === 0)) add("action", "Grok Bot is not allowed any runs", `Its ${r.maxDay === 0 ? "daily" : "weekly"} cap is set to 0 (no runs allowed), so no decision gets an AI review and new trades wait. Raise the cap in the app's configuration, or pick another reviewer.`, "#/settings/reviewer", "Choose reviewer");
    else if (connected && r && r.dayFull && r.maxDay > 0) add("info", "Grok Bot has used today's runs", `${r.today} of ${r.maxDay} runs used today. New trades wait until tomorrow (UTC); stop-losses keep working.`, "#/settings/grok", "Grok Bot");
    else if (connected && r && r.weekFull && r.maxWeek > 0) add("info", "Grok Bot has used this week's runs", `${r.week} of ${r.maxWeek} runs used this week. New trades wait; stop-losses keep working.`, "#/settings/grok", "Grok Bot");
  } else if (desk.provider === "xai_api") {
    if (models.status === "unverified") add("action", "The AI reviewer has no key", "The paid xAI option is selected but XAI_API_KEY is not set, so the app's rules decide alone. Add the key, or pick another reviewer.", "#/settings/reviewer", "Choose reviewer");
    else if (models.status === "missing_models" || models.status === "error") add("problem", "The AI reviewer cannot be reached", stop(cap(models.reason || `Models not available to this key: ${(models.missing || []).join(", ")}`)), "#/desk", "AI details");
    if (desk.budget && desk.budget.exhausted) add("info", "Today's AI budget is used up", "New AI-reviewed purchases wait until the budget resets; selling keeps working.", "#/desk", "AI details");
  }

  // ---- portfolios
  for (const b of books) {
    const name = bookName(b.id);
    const link = `#/market/${b.market}`;
    const c = b.config || {};
    if (b.halted) add("problem", `${cap(name)} stopped itself`, `${stop(cap(b.halted))} ${hasShorts(b) || (b.shorts && b.shorts.active)
      ? "It opens nothing new until you clear the stop on its page; open trades still close by themselves."
      : "It buys nothing new until you clear the stop on its page; automatic selling still works."}`, link, `Open ${MARKET_LABEL[b.market]}`);
    else if (b.status === "paused") add("info", `${cap(name)} is paused`, "Nothing new is bought until you resume it.", link, "Resume");
    else if (b.status === "disabled") add("info", `${cap(name)} is switched off`, "It takes no decisions until you switch it on again.", link, "Switch on");
    const waitingInv = c.kind === "investing" && c.allocation === "auto" && !(c.assets || []).length;
    const waitingTr = c.kind === "trading" && c.symbols_mode === "auto" && !(c.symbols || []).length;
    if (waitingInv || waitingTr) add("info", `${cap(name)} is waiting to pick ${waitingInv ? "its investments" : "what to trade"}`, "It is set to Automatic and picks as soon as market prices arrive. Nothing is bought before that, and you do not need to do anything.", link, `Open ${MARKET_LABEL[b.market]}`);
  }

  // ---- orders waiting for a price
  for (const [m, md] of Object.entries(markets || {})) {
    for (const b of (md && md.books) || []) {
      const pend = (b.orders || []).filter((o) => o.status === "pending");
      if (!pend.length) continue;
      const why = pend.map((o) => o.reason).filter(Boolean)[0];
      add("info", `${pend.length} order${pend.length > 1 ? "s" : ""} in ${bookName(b.id)} ${pend.length > 1 ? "are" : "is"} waiting for a price`,
        `${list([...new Set(pend.map((o) => short(o.symbol)))].slice(0, 5))}${why ? `: ${why}` : ""}. Orders fill by themselves when a fresh price arrives and expire if none does.`, `#/market/${m}`, `Open ${MARKET_LABEL[m]}`);
    }
  }

  // ---- settings changes waiting for approval
  for (const sv of strategies || []) {
    if (sv.status !== "pending_approval") continue;
    const m = marketOf(sv.book_id);
    add("action", "A tested settings change is waiting for your approval", `Test #${sv.id} for ${bookName(sv.book_id)} did better than the current settings on past data. Approving only changes settings; it never places an order.`, `#/market/${m}`, "Review and approve");
  }
  for (const sv of legacyStrategies || []) {
    if (sv.status !== "pending_approval" || sv.strategy_name === "trading_book") continue;
    add("action", `Older-engine strategy #${sv.id} is waiting for your decision`, legacyStrategyText(sv), "#/system", "Review");
  }

  // ---- what the server reported that is not covered above (price gaps, old prices, postponed decisions, errors)
  for (const a of ov.attention || []) {
    const t = String(a.text || "");
    if (/ halted: /.test(t) || /^AI budget exhausted/.test(t)) continue;
    const sil = /^service (\S+) silent for (\d+) s/.exec(t);
    if (sil) { add("problem", `The ${serviceName(sil[1])} stopped reporting`, `Last heard from ${dur(Number(sil[2]))} ago. Restart the app's services (“trading-ai run”) if it does not come back by itself.`, "#/system", "System status"); continue; }
    if (/^(kill switch|trading paused):/.test(t)) { if (!status) add("problem", cap(t.split(":")[0]) + " is on", stop(cap(t.split(":").slice(1).join(":").trim() || "No new buys")), "#/system", "See details"); continue; }
    const link = a.link === "#/desk" ? "#/desk" : a.link;
    let m;
    if ((m = /^(\w+:\w+): (\d+) position\(s\) valued with stale prices/.exec(t))) { if (engineOff) continue; add("info", `${cap(bookName(m[1]))} is using old prices`, `${m[2]} holding${m[2] === "1" ? " is" : "s are"} valued at the last price the app saw. Values update when fresh prices arrive.`, link, "Open"); }
    else if (/pre-upgrade portfolio/.test(t)) add("action", "Your earlier portfolio needs a home", "The paper portfolio from before the upgrade is waiting to be moved into a crypto portfolio. Nothing is sold.", "#/setup", "Assign it");
    else if (a.corporate_action_id) add("action", `${short(t.split(": unexplained")[0])} had an unexplained price jump`, "New buys of it are blocked until you confirm it was not a share split or dividend.", "#/system", "Review it");
    else if (/other symbols have unreviewed price gaps/.test(t)) add("info", "Price jumps in things you do not own", stop(cap(t)), "#/system", "Review");
    else if ((m = /^Decision #(\d+) deferred: (.*)$/.exec(t))) add("info", "A decision was postponed", `${stop(cap(m[2]))} The app retries by itself.`, `#/decision/${m[1]}`, "See why");
    else if (a.level === "error" || a.level === "critical") add("problem", `Error in the ${serviceName(t.split(":")[0])}`, stop(t.split(":").slice(1).join(":").trim() || t), "#/system", "System status");
    else add(a.level === "warning" ? "info" : a.level === "action" ? "action" : "info", stop(cap(t)).slice(0, -1), "", link, "Open");
  }
  if (ov.combined && ov.combined.reconciles === false) {
    const off = Object.entries(ov.combined.identity_gaps || {}).filter(([, g]) => isNum(g) && Math.abs(g) >= 1e-4).map(([id]) => bookName(id));
    add("problem", "The bookkeeping does not add up", `Cash plus what was paid for holdings should equal money put in plus profit locked in${off.length ? `, but it does not for ${list(off)}` : ""}. The numbers shown may be wrong; check System status and the app's log before trusting them.`, "#/system", "System status");
  }
  if (ov.combined && ov.combined.partial) add("info", "The total leaves out a portfolio", `${(ov.combined.excluded_books || []).map(bookName).join(", ")} cannot be converted to ${ov.reporting_currency} yet (${ov.combined.excluded_reason || "no exchange rate"}), so it is shown only on its own page.`, null, null);

  const rank = { problem: 0, action: 1, info: 2 };
  return items.sort((a, b) => rank[a.level] - rank[b.level]);
}

/** True when something is wrong or waiting on the user (plain "for your information" items do not count). */
export const needsUser = (items) => items.some((i) => i.level !== "info");

export { money };
