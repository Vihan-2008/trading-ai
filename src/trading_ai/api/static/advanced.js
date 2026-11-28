// Technical screens kept for people who want the detail: the decision page, the AI reviewer page and
// System status, plus the detailed tables the market pages show under "Advanced details".
import {
  h, api, clear, isNum, num, price, qty, money, signed, pct, signedPct, tone, dt, utc, dur, ago, until, timeEl, humanize,
  bookName, chip, statusChip, paperBadge, empty, errorBox, table, linkRow, panel, meter, kv, extLink, encPath, keep,
  MARKET_LABEL, CURRENCY, shortSym,
} from "./dom.js";
import { priceChart } from "./charts.js";
import { store, openModal, closeModal, toast } from "./store.js";
import { openReplay, replayResults, approveBar } from "./forms.js";
import { assignPanel, legacyTable } from "./setup.js";
import { term, q } from "./glossary.js";
import { decisionSummary, grokRunsText, serviceName, legacyStrategyText, fillEffect, isShortOpen, isBuyBack, purchaseFacts } from "./explain.js";
import { loadGrok, grokStatus, loadProvider, providerPicker, RULES_NOTE } from "./grokbot.js";

const decLink = (id) => (id ? h("a", { href: `#/decision/${id}`, "aria-label": `Open decision ${id}` }, `#${id}`) : h("span", { class: "muted" }, "—"));
const pnl = (v, cur, d = 2) => h("span", { class: ["num", tone(v)] }, signed(v, d) + (cur ? " " + cur : ""));
const pnlPct = (v) => h("span", { class: ["num", tone(v)] }, signedPct(v));
const sideEl = (side) => h("span", { class: ["side", side === "buy" ? "up" : side === "sell" ? "down" : ""] }, side === "buy" ? "▲ buy" : side === "sell" ? "▼ sell" : humanize(side));

function pageHead(title, subtitle, ...extra) {
  return h("div", { class: "page-h" }, h("div", { class: "page-t" }, h("h1", null, title), subtitle ? h("p", { class: "subtitle" }, subtitle) : null),
    extra.length ? h("div", { class: "page-meta" }, extra) : null);
}

const crumbs = (...parts) => h("nav", { class: "crumbs", "aria-label": "Breadcrumb" }, parts.flatMap((p, i) => [i ? " › " : null, p]));
const advCrumbs = (here) => crumbs(h("a", { href: "#/settings" }, "Settings"), h("a", { href: "#/settings/advanced" }, "Advanced"), here);
const PNL_NOTE = "after fees; money you added is not counted as profit";

function degradedBanner(list, prefix = "Degraded") {
  if (!list || !list.length) return null;
  return h("div", { class: "alert alert-warn", role: "status" }, h("strong", null, prefix + ": "), list.join("; "));
}
const openCand = new Set();
export function replayPanel(b, list) {
  const btn = h("button", { type: "button", class: "btn btn-sm", onclick: () => openReplay(b) }, "Test a change (replay)…");
  let body;
  if (list === null) body = errorBox(["Strategy candidates could not be loaded."], () => store.refresh());
  else if (!list || !list.length) body = empty("No candidates tested yet", "Test a settings change against stored history before using it. A candidate that beats the current settings on held-out data can be approved.");
  else body = h("ul", { class: "cands" }, list.slice(0, 8).map((sv) => {
    const k = "cand-" + sv.id;
    return h("li", null, h("details", { dataset: { k }, open: openCand.has(k), ontoggle: (e) => { if (e.target.open) openCand.add(k); else openCand.delete(k); } },
      h("summary", null, `#${sv.id} `, chip(humanize(sv.status), sv.status === "pending_approval" ? "ok" : sv.status === "promoted" ? "accent" : "muted"), " ",
        timeEl(sv.created_at), h("span", { class: "muted small" }, ` ${(sv.verdict && sv.verdict.reasons || []).join("; ")}`)),
      replayResults(sv), sv.status === "pending_approval" ? approveBar(sv) : null));
  }));
  return panel("Strategy candidates", { meta: h("span", { class: "tag tag-replay" }, "REPLAY"), actions: btn }, body);
}
export function protectiveList(list, cur) {
  const act = list.filter((p) => p.status === "active");
  if (!act.length) return empty("None armed", "Each entry arms a stop, a target and a time exit.");
  return h("ul", { class: "plist" }, act.map((p) => h("li", null, h("span", { class: "mono" }, p.symbol), " ", chip(p.kind, "muted"), " ",
    p.trigger_price ? h("span", { class: "num" }, `${price(p.trigger_price)} ${cur}`) : h("span", { class: "num", title: utc(p.expires_at) }, `at ${dt(p.expires_at)}`),
    p.decision_id ? [" ", decLink(p.decision_id)] : null)));
}

const openChecks = new Set();
export function ordersTable(orders, cur) {
  if (!orders.length) return empty("No orders yet", "Orders come only from the desk and the schedule, never from a button here, and every one passes the risk checks below before a paper fill.");
  const cols = ["Time", "Symbol", "Side", "Purpose", "Amount", "Status", "Reason", "Decision", "Checks"];
  const body = h("tbody");
  for (const o of orders) {
    const checks = o.checks || [];
    const failed = checks.filter((c) => !c.ok).length;
    const k = "ord-" + o.id;
    const detail = h("tr", { class: "detail-row", hidden: !openChecks.has(k) }, h("td", { colspan: String(cols.length) }, checksTable(checks)));
    const btn = checks.length ? h("button", { type: "button", class: "btn btn-sm btn-ghost", "aria-expanded": String(openChecks.has(k)), dataset: { k },
      onclick: (e) => {
        const open = detail.hidden;
        detail.hidden = !open;
        e.currentTarget.setAttribute("aria-expanded", String(open));
        if (open) openChecks.add(k); else openChecks.delete(k);
      } }, `${checks.length - failed}/${checks.length} pass`) : h("span", { class: "muted" }, "—");
    body.append(h("tr", null,
      h("td", null, timeEl(o.created_at)), h("td", { class: "mono" }, o.symbol), h("td", null, sideEl(o.side)),
      h("td", null, purposeText(o.purpose), o.reduce_only ? chip("reduce-only", "muted") : null),
      h("td", { class: "n" }, isNum(o.notional) ? money(o.notional, null) : qty(o.qty)), h("td", null, statusChip(o.status)),
      h("td", { class: "wrap" }, o.reason || ""), h("td", null, decLink(o.decision_id)), h("td", null, btn)), detail);
  }
  return h("div", { class: "tbl-wrap" }, h("table", { class: "tbl" },
    h("thead", null, h("tr", null, cols.map((c) => h("th", { scope: "col", class: c === "Amount" ? "n" : null }, c)))), body));
}

function fmtCheck(v, name) {
  if (v === null || v === undefined) return "—";
  if (typeof v === "number") return /pct|spread|sanity|daily_loss/.test(name) && Math.abs(v) < 1 ? pct(v, 2) : Number.isInteger(v) ? num(v, 0) : num(v, 2);
  return String(v);
}

export function checksTable(checks) {
  if (!checks || !checks.length) return h("p", { class: "muted" }, "No risk checks recorded.");
  return table([{ label: "Check" }, { label: "Result" }, { label: "Value", num: true }, { label: "Limit", num: true }],
    checks.map((c) => [humanize(c.check), c.ok ? chip("pass", "ok") : chip("fail", "bad"), fmtCheck(c.value, c.check), fmtCheck(c.limit, c.check)]),
    { cls: "tbl-checks", caption: "Risk checks" });
}

export function fillsTable(fills, cur) {
  if (!fills.length) return empty("No fills yet", "Paper fills appear when an order is simulated against the market's fill model.");
  const cols = [{ label: term("Time", "paper_fill") }, { label: "Symbol" }, { label: "Side" }, { label: "Qty", num: true }, { label: "Price", num: true },
    { label: "Amount", num: true }, { label: term("Fee", "fee"), num: true }, { label: term("Slippage", "slippage"), num: true }, { label: "Price source" }, { label: term("Realized", "realized"), num: true }];
  return table(cols, fills.map((f) => linkRow(f.decision_id ? `#/decision/${f.decision_id}` : "#/activity", [
    h("span", null, paperBadge(), " ", timeEl(f.ts)), h("span", { class: "mono" }, f.symbol),
    h("span", null, sideEl(f.side), isShortOpen(f) ? h("span", { class: "muted" }, " short") : isBuyBack(f) ? h("span", { class: "muted" }, " back") : null), qty(f.qty), price(f.price),
    money(f.notional, null), h("span", { title: feeTitle(f) }, num(f.fee, 2)), `${num(f.slippage_bps, 1)} bps`,
    h("span", null, humanize(f.price_source), h("span", { class: "muted small" }, isNum(f.quote_ts) ? ` quote ${dt(f.quote_ts)}` : "")),
    fillEffect(f) === "close" ? pnl(f.realized, null) : h("span", { class: "muted" }, "—")], cols,
    `Paper ${f.side}${isShortOpen(f) ? " short" : isBuyBack(f) ? " back" : ""} ${f.symbol}: open decision ${f.decision_id || ""}`)), { caption: "Paper fills" });
}

const purposeText = (p) => (p === "entry_short" ? "Short entry" : humanize(p));

const feeTitle = (f) => Object.entries(f.fee_detail || {}).map(([k, v]) => `${humanize(k)} ${typeof v === "number" ? num(v, 4, 0) : v}`).join(", ");

export function decisionsTable(decs) {
  if (!decs || !decs.length) return empty("No decisions yet", "Each scheduled purchase, rebalance check and trade review is recorded here with its reasoning.");
  const cols = [{ label: "#", num: true }, { label: "Time" }, { label: "Book" }, { label: "Kind" }, { label: "Action" }, { label: "Status" }, { label: "AI cost", num: true }, { label: "Why" }];
  return table(cols, decs.map((d) => linkRow(`#/decision/${d.id}`, [String(d.id), timeEl(d.decided_at || d.created_at), bookName(d.book_id),
    `${humanize(d.kind)} ${d.symbol || ""}`, d.action || "—", h("span", null, statusChip(d.status), d.degraded.length ? [" ", chip("degraded", "warn", d.degraded.join("; "))] : null),
    d.cost_usd ? `$${num(d.cost_usd, 4)}` : h("span", { class: "muted" }, "$0"), h("span", { class: "wrap clamp" }, d.rationale || "")], cols, `Open decision ${d.id}`)), { caption: "Decisions" });
}
// ===================================================================== decision inspector
export const decisionView = {
  title: (p) => `Decision #${p.id}`,
  load: async ({ id }) => {
    const d = await api.get("decisions/" + id);
    let fcChart = null;
    if (d.forecast && d.symbol) {
      fcChart = await api.get(`chart/${encPath(d.symbol)}?interval=${d.forecast.interval_min}&bars=80`).catch(() => null);
    }
    return { d, fcChart };
  },
  render({ d, fcChart }) {
    const root = h("div", { class: "view decision" });
    const [mode, market] = String(d.book_id).split(":");
    const cur = CURRENCY[market] || "";
    root.appendChild(crumbs(h("a", { href: `#/market/${market}` }, MARKET_LABEL[market] || market), h("a", { href: "#/activity" }, "Activity"), `Decision #${d.id}`));
    root.appendChild(pageHead("Why the app did this", `${bookName(d.book_id)} · ${dt(d.decided_at || d.created_at)}`, statusChip(d.status),
      d.status === "deferred" || d.status === "skipped" ? q("deferred") : null));
    root.appendChild(h("p", { class: "summary", id: "dec-summary" }, decisionSummary(d)));
    const rr = d.plan && d.plan.review_request;
    if (d.status === "running" && rr) {
      root.appendChild(h("div", { class: "alert alert-info", role: "status" },
        h("strong", null, rr.status === "expired" ? "The Grok Bot review did not arrive in time. " : `Waiting for Grok Bot review (deadline ${isNum(rr.deadline) ? dt(rr.deadline).slice(11) : "—"}). `),
        rr.status === "expired" ? "New trades are postponed without a review; investing follows your rules as set up. "
          : "If it does not arrive in time, a new trade is postponed and investing follows your rules as set up. ",
        "Stop-losses and other automatic selling never wait for a review.",
        h("span", { class: "muted small" }, ` Sent ${isNum(rr.sent_at) ? dt(rr.sent_at) : "—"}, attempt ${rr.attempts ?? 1}.`), " ", q("webhook")));
    }
    // A Grok Bot news review covers every asset it was asked about: its per-asset "news unavailable" slots are not gaps.
    const botNews = (d.steps || []).some((s) => s.role === "news" && s.status === "ok" && s.provider === "grok_bot");
    const lessInfo = (d.degraded || []).filter((x) => !(botNews && /^news unavailable for /i.test(x)));
    if (lessInfo.length) root.appendChild(degradedBanner(lessInfo, "Ran with less information"));
    const why = whyAmounts(d, cur);
    if (why) root.appendChild(why);
    root.appendChild(outcome(d, cur));
    const advice = adviceBlock(d, cur);
    if (advice) root.appendChild(advice);
    const news = newsPanel(d);
    if (news) root.appendChild(news);
    root.appendChild(keep("dec-adv", "Show the technical details",
      h("div", { class: "stack" },
        panel("Timing and cost", null, h("div", { class: "dec-meta" }, kv([
          ["Created", timeEl(d.created_at)], ["Decided", timeEl(d.decided_at)],
          [term("Evidence cutoff", "evidence_cutoff"), h("span", { class: "num" }, utc(d.evidence_cutoff_ts))],
          ["Expires", d.expires_at ? h("span", { class: "num", title: utc(d.expires_at) }, `${dt(d.expires_at)} (${until(d.expires_at)})`) : "—"],
          ["Total AI cost", h("span", { class: "num" }, `$${num(d.cost_usd || 0, 4)}`)],
        ]), d.trigger && d.trigger.setup ? h("p", { class: "small" }, h("span", { class: "muted" }, "Pattern found: "), `${humanize(d.trigger.setup)}: ${d.trigger.detail || ""}`) : null)),
        mode === "investing" || (d.plan && d.plan.legs) ? planPanel(d, cur) : tradePlan(d, cur),
        panel("Safety checks", null, (d.orders || []).length ? (d.orders.map((o) => h("div", null, h("p", { class: "small muted" }, `Order ${o.id}: ${o.side} ${o.symbol} (${purposeText(o.purpose)})`), checksTable(o.checks)))) : empty("No order was created", "Safety checks run only when a decision produces an order.")),
        panel("Who looked at it", { meta: h("span", { class: "muted" }, "the app's rules run first; the AI can only shrink or skip") }, pipeline(d)),
        d.forecast ? forecastPanel(d, fcChart) : null)));
    return root;
  },
};

/** "Why these amounts": the cash arithmetic and one row per asset for an investing purchase (design: Fable). */
function whyAmounts(d, cur) {
  if (d.kind !== "scheduled_purchase" || !d.plan || !d.plan.drift || !Object.keys(d.plan.drift).length) return null;
  const f = purchaseFacts(d);
  if (!f.orders.length && !(d.plan.legs || []).length && !f.totals.skipped) return null; // a hold: the summary says why
  const m = f.money;
  const none = (t = "—") => h("span", { "aria-label": "none" }, t);
  const moneyRows = m ? kv([
    ["Portfolio value before", h("span", { class: "num" }, money(m.equity, cur))],
    ["Cash before", h("span", { class: "num" }, money(m.cash, cur))],
    m.reservePct > 0 ? [`Kept as safety cushion (${pct(m.reservePct, 0)} of portfolio value)`, h("span", { class: "num" }, `−${money(m.reserve, cur)}`)] : null,
    m.feeKnown && m.fee >= 0.005 ? ["Set aside for fees", h("span", { class: "num" }, `−${money(m.fee, cur)}`)] : null,
    [m.feeKnown ? "Available to invest" : "Cash above the cushion", h("span", { class: "num strong" }, money(m.avail, cur))],
  ]) : null;
  if (moneyRows) moneyRows.classList.add("why-money");
  const ruleText = f.nothingHeld ? "Nothing was held yet, so the rule split it by each asset's target share."
    : f.method === "shortfall" ? "That was not enough to bring every asset up to its target, so the rule split it in proportion to how far below target each asset was."
    : f.method === "fill_then_weights" ? "That was enough to bring every asset up to its target; the rule did that first and split the rest by target share."
    : "The rule moved each asset toward its target share.";
  const source = f.allocation === "auto" ? "The target shares are the app's automatic picks from market data (no AI)."
    : f.allocation === "custom" ? "The target shares are the ones you set." : null;
  const statusText = (r) => {
    if (r.bought > 0) return r.ordered > 0 && r.bought < 0.99 * r.ordered ? `${money(r.bought, cur)} of ${money(r.ordered, cur)}` : money(r.bought, cur);
    if (!r.orders.length) return none();
    if (r.orders.some((o) => o.status === "pending" || o.status === "claimed")) return "Waiting to be filled";
    if (r.orders.every((o) => o.status === "expired")) return "Not bought: the order ran out of time";
    const why = r.orders.map((o) => o.reason).find(Boolean);
    return `Not bought${why ? `: ${why}` : ""}`;
  };
  const rows = f.rows.map((r) => {
    const name = h("span", { title: r.sym }, shortSym(r.sym));
    if (!r.inMix) return [name, "Not in the target mix", money(r.held, cur), none(), none(), r.bought > 0 ? money(r.bought, cur) : none()];
    const target = `${pct(r.target, 1)}${isNum(r.targetValue) ? ` · ${money(r.targetValue, cur)}` : ""}`;
    const below = r.below === null ? none() : r.below > 0.005 ? money(r.below, cur) : r.above > 0.005 ? `Above by ${money(r.above, cur)}` : "At target";
    let planned;
    if (r.skipped > 0) planned = `${money(r.skipped, cur)}, skipped: below the ${isNum(f.minTrade) ? money(f.minTrade, cur) : "smallest"} minimum`;
    else if (r.planned <= 0.005) planned = "None";
    else planned = r.nLegs > 1 ? `${money(r.planned, cur)} in ${r.nLegs} orders` : money(r.planned, cur);
    const changed = f.reviewed && r.orders.length && Math.abs(r.ordered - r.planned) >= 0.01;
    return [name, target, money(r.held, cur), below,
      changed ? h("span", null, planned, h("br"), h("span", { class: "small muted" }, `Ordered ${money(r.ordered, cur)} after review`)) : planned,
      statusText(r)];
  });
  const t = f.totals;
  const foot = h("tr", null, h("th", { scope: "row" }, "Total"), h("td"), h("td", { class: "n" }, money(t.held, cur)),
    h("td", { class: "n" }, money(t.below, cur)), h("td", { class: "n" }, money(t.planned, cur)), h("td", { class: "n" }, money(t.bought, cur)));
  const recon = [];
  if (m) recon.push(`Bought ${money(t.bought, cur)} of the ${money(m.avail, cur)} available.`);
  if (t.skipped > 0.005) recon.push(`${money(t.skipped, cur)} stays in cash because ${Object.keys(f.skipped).join(", ")} ${Object.keys(f.skipped).length > 1 ? "were" : "was"} below the minimum.`);
  const opp = (d.fills || []).filter((x) => !f.fills.includes(x) && x.side === "buy").reduce((a, x) => a + (x.notional || 0), 0);
  if (opp > 0.005) recon.push(`${money(opp, cur)} went to purchases advised by Grok Bot, listed under "Grok Bot investing advice".`);
  const ordered = f.rows.reduce((a, r) => a + (r.bought > 0 ? r.ordered : 0), 0);
  if (t.bought > 0 && Math.abs(ordered - t.bought) >= 0.01) recon.push(`Filled amounts differ from the plan by ${money(Math.abs(ordered - t.bought), cur)}: prices move between planning and buying.`);
  if (t.fee > 0.005) recon.push(`Fees paid: ${money(t.fee, cur)}.`);
  const tbl = table([{ label: "Asset" }, { label: "Target", num: true }, { label: "Held before", num: true }, { label: "Below target by", num: true },
    { label: "Planned by the rule", num: true }, { label: "Bought", num: true }], rows,
    { caption: "How the cash was split", rowHeader: true, foot, cls: "why-tbl" });
  // On narrow screens the table scrolls sideways: keyboard-reachable, labelled, with a fade while more is to the right.
  Object.assign(tbl, { tabIndex: 0 });
  tbl.setAttribute("role", "region");
  tbl.setAttribute("aria-label", "How the cash was split (scrolls sideways)");
  tbl.classList.add("why-scroll");
  const edge = () => tbl.classList.toggle("more-right", tbl.scrollLeft + tbl.clientWidth < tbl.scrollWidth - 2);
  tbl.addEventListener("scroll", edge, { passive: true });
  setTimeout(edge, 0); // after the page has drawn it
  if (typeof ResizeObserver === "function") new ResizeObserver(edge).observe(tbl); // and whenever its width changes
  return panel("Why these amounts", { id: "why-amounts" },
    moneyRows,
    h("p", null, ruleText, source ? " " + source : ""),
    tbl,
    h("p", { class: "small muted" }, "Target shares are shares of the invested money, after the cushion."),
    recon.length ? h("p", { class: "small" }, recon.join(" ")) : null);
}

function adviceBlock(d, cur) {
  const notes = ((d.final && d.final.guards && d.final.guards.investing_advice) || []).filter((t) => !String(t).startsWith("accepted_opportunities:"));
  const opps = (d.orders || []).filter((o) => o.purpose === "opportunity_buy");
  if (!notes.length && !opps.length) return null;
  const news = (d.steps || []).filter((s) => s.role === "news").flatMap((s) => ((s.output && s.output.items) || []).map((n) => ({ ...n, sym: s.input && s.input.symbol })));
  return panel("Grok Bot investing advice", { meta: h("span", { class: "muted" }, "code bounded every number; the Bot cannot raise the total spend") },
    notes.length ? h("ul", null, notes.map((t) => h("li", null, String(t)))) : null,
    opps.map((o) => {
      const c = o.conditions || {};
      const cites = news.filter((n) => !n.sym || n.sym === o.symbol);
      return h("div", { class: "opp" },
        h("p", null, h("span", { class: "mono strong" }, o.symbol), " ", c.satellite ? chip("Satellite", "info") : chip("target asset", "muted"), " ",
          money(o.notional, cur), " ", statusChip(o.status)),
        c.thesis ? h("blockquote", null, c.thesis) : null,
        kv([["Expected return", isNum(c.expected_return_pct) ? pct(c.expected_return_pct, 1) : "—"], ["Horizon", isNum(c.horizon_days) ? `${c.horizon_days} days` : "—"],
          isNum(c.stop_pct) ? ["Own stop", `−${pct(c.stop_pct, 0)}`] : null, isNum(c.max_hold_hours) ? ["Sold after", `${num(c.max_hold_hours / 24, 0)} days`] : null]),
        cites.length ? h("ul", { class: "news" }, cites.map((n) => h("li", null, extLink(n.url, n.title || "(untitled)"), h("span", { class: "small muted" }, ` ${n.source || ""}`)))) : null);
    }));
}

function outcome(d, cur) {
  const fills = d.fills || [], orders = d.orders || [];
  let body;
  if (fills.length || orders.length) {
    body = h("div", null,
      orders.length ? table([{ label: "Order" }, { label: "Side" }, { label: "Purpose" }, { label: "Amount", num: true }, { label: "Status" }, { label: "Reason" }],
        orders.map((o) => [`#${o.id}`, sideEl(o.side), purposeText(o.purpose), isNum(o.notional) ? money(o.notional, cur) : qty(o.qty), statusChip(o.status), h("span", { class: "wrap" }, o.reason || "")]), { caption: "Orders" }) : null,
      fills.length ? h("ul", { class: "fills-list" }, fills.map((f) => h("li", null,
        h("p", null, paperBadge(), " ", sideEl(f.side), isShortOpen(f) ? h("span", { class: "muted" }, " short") : isBuyBack(f) ? h("span", { class: "muted" }, " back") : null,
          h("span", { class: "num strong" }, ` ${qty(f.qty)} ${f.symbol} @ ${price(f.price)} ${cur}`), h("span", { class: "muted" }, ` = ${money(f.notional, cur)}`)),
        kv([["Price source", humanize(f.price_source)], ["Quote time", h("span", { class: "num" }, utc(f.quote_ts))],
          ["Reference mid", h("span", { class: "num" }, price(f.reference_mid))], ["Slippage", h("span", { class: "num" }, `${num(f.slippage_bps, 2)} bps`)],
          ["Fee", h("span", { class: "num" }, `${money(f.fee, cur)}${feeTitle(f) ? " (" + feeTitle(f) + ")" : ""}`)]])))) : null,
      (d.protective || []).length ? h("p", { class: "small" }, "Protective exits: ", d.protective.map((p) => `${p.kind}${p.trigger_price ? " " + price(p.trigger_price) : ""} (${p.status})`).join(", ")) : null);
  } else {
    const f = d.final || {};
    body = h("div", null, h("p", { class: "strong" }, d.status === "deferred" ? "Deferred" : d.action === "hold" ? "Held" : "No order"),
      h("p", null, f.rationale || f.reason || d.rationale || "No reason recorded."));
  }
  return panel("Outcome", { cls: "outcome" }, body);
}

const ROLE_ORDER = ["scout", "news", "chart", "strategist", "skeptic", "lead"];

function stepChip(st) {
  const fb = st.fallback || "";
  if (st.status === "rules") return chip("Rules (no AI)", "muted");
  if (st.provider === "grok_bot") return chip("Grok Bot · plan usage", "accent");
  if (/^cache hit/i.test(fb)) return chip(fb.length > 40 ? "cache hit" : fb, "info");
  if (!st.used_llm) {
    if (/^deterministic|unavailable/i.test(fb)) return chip(`deterministic fallback — ${fb.replace(/^deterministic\s*/i, "").replace(/^\(|\)$/g, "")}`, "warn");
    return chip("code only (no model call)", "muted", fb || null);
  }
  if (/^backup:/i.test(fb)) return chip(fb, "warn");
  return chip(`${st.model || "model"} · ${st.effort || "default"}`, "accent");
}

function stepKeys(role, out, d) {
  if (!out || typeof out !== "object") return null;
  const rows = [];
  const add = (k, v) => { if (v !== undefined && v !== null && v !== "") rows.push([k, typeof v === "object" ? JSON.stringify(v) : String(v)]); };
  switch (role) {
    case "scout": add("Read", out.interpretation); add("Worth review", out.worth_review === undefined ? null : out.worth_review ? "yes" : "no"); break;
    case "news": add("Summary", out.summary); add("Status", out.status); add("Conflicting", out.conflicting ? "yes" : null); break;
    case "chart": add("Bias", out.bias); add("Invalidation", [out.invalidation, isNum(out.invalidation_price) ? price(out.invalidation_price) : null].filter(Boolean).join(" at ")); add("Note", out.note); add("Forecast considered", out.forecast_considered === undefined ? null : out.forecast_considered ? "yes" : "no"); break;
    case "strategist": add("Action", out.action); add("Size", isNum(out.size_multiplier) ? `${num(out.size_multiplier, 2)}× plan` : null); add("Rationale", out.rationale); break;
    case "lead": add("Action", out.action); add("Size", isNum(out.size_multiplier) ? `${num(out.size_multiplier, 2)}× plan` : null); add("Rationale", out.rationale); add("Dissent resolution", out.dissent_resolution); add("Confidence", isNum(out.confidence) ? pct(out.confidence, 0) : null);
      { const g = (d.final && d.final.guards) || out.guards; if (g) add("Guards applied", Object.entries(g).map(([k, v]) => `${humanize(k)} ${isNum(v) ? num(v, v > 100 ? 2 : 4, 0) : v}`).join(", ")); }
      break;
    case "skeptic": add("Strongest counter", out.strongest_counter); add("Recommend", out.recommend); add("Invalidation", out.invalidation); break;
    default: for (const [k, v] of Object.entries(out)) if (typeof v !== "object" && !k.startsWith("_")) add(humanize(k), v);
  }
  if (out._dropped_unknown_refs) add("Dropped refs (not in evidence)", out._dropped_unknown_refs.join(", "));
  if (out._primary_failure) add("Primary model failure", out._primary_failure);
  const objections = role === "skeptic" && Array.isArray(out.objections) ? out.objections : [];
  return h("div", null,
    rows.length ? h("dl", { class: "kv kv-tight" }, rows.map(([k, v]) => [h("dt", null, k), h("dd", null, v)])) : null,
    objections.length ? h("ul", { class: "objections" }, objections.map((o) => h("li", null, chip(o.severity || "?", o.severity === "high" ? "bad" : o.severity === "medium" ? "warn" : "muted"), " ", o.claim || "", o.evidence_ref ? [" ", chip(o.evidence_ref, "ref")] : null))) : null);
}

const openRaw = new Set();
function pipeline(d) {
  const steps = (d.steps || []).slice().sort((a, b) => (ROLE_ORDER.indexOf(a.role) - ROLE_ORDER.indexOf(b.role)) || a.seq - b.seq);
  if (!steps.length) return empty("No desk steps", d.kind === "rebalance" ? "This decision was made by code alone; no AI role ran." : "No role has run for this decision yet.");
  return h("ol", { class: "pipeline" }, steps.map((st) => {
    const k = `raw-${d.id}-${st.role}-${st.seq}`;
    const det = h("details", { dataset: { k }, open: openRaw.has(k), ontoggle: (e) => { if (e.target.open) openRaw.add(k); else openRaw.delete(k); } },
      h("summary", null, "Raw input and output"),
      h("div", { class: "raw" }, h("h4", null, "Input"), h("pre", null, JSON.stringify(st.input, null, 2)), h("h4", null, "Output"), h("pre", null, JSON.stringify(st.output, null, 2)),
        st.error ? [h("h4", null, "Error"), h("pre", null, String(st.error))] : null));
    return h("li", { class: ["step", "st-" + st.status] },
      h("div", { class: "step-h" },
        h("span", { class: "step-role" }, humanize(st.role)),
        st.seq > 0 ? chip(`re-run at ${st.effort || "high"}`, "info") : null,
        stepChip(st),
        st.status !== "ok" ? statusChip(st.status) : null,
        h("span", { class: "step-cost muted num" }, `$${num(st.cost_usd || 0, 4)} · ${st.latency_ms ? (st.latency_ms / 1000).toFixed(1) + " s" : "—"}${st.searches ? ` · ${st.searches} search${st.searches > 1 ? "es" : ""}` : ""}`)),
      stepKeys(st.role, st.output, d),
      (st.evidence_refs || []).length ? h("div", { class: "refs" }, st.evidence_refs.map((r) => chip(r, "ref"))) : null,
      det);
  }));
}

function newsPanel(d) {
  const items = (d.steps || []).filter((s) => s.role === "news").flatMap((s) => ((s.output && s.output.items) || []).map((n) => ({ ...n, _bot: s.provider === "grok_bot" })));
  if (!(d.steps || []).some((s) => s.role === "news")) return null;
  return panel("News considered", { meta: h("span", { class: "muted" }, "headlines and claims are third-party text, shown as-is") },
    items.length ? h("ul", { class: "news" }, items.map((n) => h("li", null,
      h("p", { class: "news-t" }, extLink(n.url, n.title || "(untitled)")),
      h("p", { class: "small muted" }, [n.source, n.published_at ? `published ${n.published_at.replace("T", " ").replace("Z", " UTC")}` : null, n.stance].filter(Boolean).join(" · "),
        " ", n.verified ? chip("verified", "ok") : chip("unverified", "warn"), n.stale ? [" ", chip("stale", "warn")] : null, n.material ? [" ", chip("material", "info")] : null,
        n._bot ? [" ", chip("source found by Grok Bot search; not re-checked by the app", "warn")] : null),
      n.claim ? h("p", null, n.claim) : null,
      n.id ? chip("news:" + n.id, "ref") : null)))
      : empty("No news items", "The news role found nothing material in its window, or news was unavailable."));
}

function forecastPanel(d, fcChart) {
  const fc = d.forecast;
  const chartStep = (d.steps || []).find((s) => s.role === "chart");
  const fin = chartStep && chartStep.input && chartStep.input.forecast;
  const use = fin && fin.decision_use ? fin.decision_use : fin && fin.status !== "ok" ? `not used: ${fin.reason || fin.status}` : "unknown";
  let chart = null;
  if (fcChart) {
    const iv = fc.interval_min * 60;
    const observed = fcChart.observed.filter((c) => c[0] + iv <= fc.cutoff_ts);
    chart = priceChart({ symbol: d.symbol, interval_min: fc.interval_min, currency: fcChart.currency, observed, observed_until: fc.cutoff_ts, forecast: { ...fc, stale: false }, fills: [] },
      { height: 220, allowStaleForecast: true });
  }
  return panel("Forecast", { meta: h("span", { class: "tag tag-fc" }, "FORECAST") },
    h("p", { class: "small" }, `Made for the candle closing ${utc(fc.cutoff_ts)}. Decision use: `, h("strong", null, use), fin && fin.decision_use_reason ? h("span", { class: "muted" }, ` (${fin.decision_use_reason})`) : null),
    chart || h("p", { class: "muted" }, "Observed candles for this forecast are not available."),
    h("p", { class: "small muted" }, `${fc.label || "FORECAST — not an observed price"}. Model ${fc.model}.`));
}

function planPanel(d, cur) {
  const p = d.plan || {};
  const legs = p.legs || [];
  const drift = p.drift || {};
  return panel("Plan", null,
    (p.explanation || []).length ? h("ul", null, p.explanation.map((t) => h("li", null, t))) : null,
    legs.length ? table([{ label: "Side" }, { label: "Symbol" }, { label: "Amount", num: true }, { label: "Reason" }],
      legs.map((l) => [sideEl(l.side), h("span", { class: "mono" }, l.symbol), money(l.notional, cur), h("span", { class: "wrap" }, l.reason || "")]), { caption: "Plan legs" }) : h("p", { class: "muted" }, "No legs: nothing to buy or sell."),
    Object.keys(drift).length ? [h("h3", null, "Drift at decision time"), table([{ label: "Symbol" }, { label: "Current", num: true }, { label: "Target", num: true }, { label: "Drift", num: true }, { label: "Gap", num: true }],
      Object.entries(drift).map(([sym, x]) => [h("span", { class: "mono" }, sym), pct(x.current, 1), pct(x.target, 1), signedPct(x.drift, 1), money(x.gap_value, null)]), { caption: "Drift" })] : null);
}

function tradePlan(d, cur) {
  const e = d.plan && d.plan.entry;
  if (!e) return null;
  return panel("Trade plan (code)", null, kv([
    ["Entry", h("span", { class: "num" }, price(e.entry))], ["Stop", h("span", { class: "num" }, price(e.stop))], ["Target", h("span", { class: "num" }, price(e.target))],
    ["Size", h("span", { class: "num" }, money(e.notional, cur))], ["Risk if stopped", h("span", { class: "num" }, money(e.risk_amount, cur))],
    ["Binding limit", humanize(e.binding)], ["Max hold", `${e.max_hold_hours} h`], e.reason ? ["Note", e.reason] : null]));
}

// ===================================================================== desk
export const deskView = {
  title: "AI reviewer details",
  load: async () => { const [u, grok, prov] = await Promise.all([api.get("usage"), loadGrok(), loadProvider()]); store.usage = u; return { ...u, grok, prov }; },
  render(u) {
    const root = h("div", { class: "view" });
    const b = u.budget || {};
    const g = u.grok;
    const prov = u.prov ? u.prov.provider : g && g.provider;
    const plan = prov === "grok_bot";
    const rules = prov === "rules";
    root.appendChild(advCrumbs("AI reviewer details"));
    root.appendChild(pageHead("AI reviewer details", "The AI roles behind each decision, what they cost, and the limits on their use.",
      plan ? chip("Grok Bot (your plan usage)", "accent") : rules ? chip("Rules only (no AI)", "muted") : b.exhausted ? chip("budget exhausted", "warn") : chip("within budget", "ok")));
    if (rules) root.appendChild(h("p", { class: "alert alert-info" }, RULES_NOTE));
    if (b.exhausted && prov === "xai_api") root.appendChild(degradedBanner(["AI budget exhausted: new AI-dependent entries are deferred; exits and code-only checks keep running"], "Degraded"));
    const by = Object.fromEntries((u.by_role || []).map((r) => [r.role, r]));
    const roles = ROLE_ORDER.filter((r) => u.roles && u.roles[r]).concat(Object.keys(u.roles || {}).filter((r) => !ROLE_ORDER.includes(r)));
    const cols = [{ label: "Role" }, { label: "Model" }, { label: "Effort" }, { label: "Escalation" }, { label: "Calls", num: true }, { label: plan ? "Paid with" : "Cost", num: !plan }, { label: "Searches", num: true }];
    const mv = u.models;
    const dec = u.decisions || {};
    root.appendChild(h("div", { class: "cols" },
      h("div", { class: "col-main" },
        panel("Roles", { meta: h("span", { class: "muted" }, "calls and cost since the start") }, table(cols, roles.map((r) => {
          const c = u.roles[r], x = by[r] || {};
          return [h("span", { class: "strong" }, humanize(r)), h("span", { class: "mono" }, c.model), c.effort, c.escalation_effort || h("span", { class: "muted" }, "none"), String(x.calls || 0), plan ? "plan usage" : `$${num(x.cost || 0, 4)}`, String(x.searches || 0)];
        }), { caption: "Desk roles" })),
        panel("How spend works", null, h("ul", null,
          h("li", null, "Every candle close and schedule tick is checked by code first. Idle ticks, and decisions code can settle alone, cost nothing."),
          h("li", null, "A role calls the model only when code finds something worth reviewing. Escalated re-runs use a higher effort and cost more."),
          plan ? h("li", null, "Reviews run through your Grok Bot routine and use your Grok plan's usage, not per-call money. Quiet markets make no requests.")
            : h("li", null, `Spend is estimated from token counts and published prices (${b.note || "not billed amounts"}).`),
          h("li", null, "When a cap is reached, new AI-dependent entries wait. Exits, stops and code-only checks keep running.")))),
      h("div", { class: "col-side" },
        panel("Who reviews decisions", null, providerKeep("desk", u.prov)),
        g && plan ? panel("Grok Bot usage", { actions: h("a", { href: "#/settings/grok", class: "btn btn-sm" }, "Set up Grok Bot") }, grokStatus(g)) : null,
        prov !== "xai_api" ? null : panel("Budget", null,
          h("p", { class: "small" }, "Today"),
          meter((b.day || {}).spent, (b.day || {}).cap, { label: "AI spend today", reserved: (b.day || {}).reserved, text: `$${num((b.day || {}).spent, 4)} of $${num((b.day || {}).cap, 2)}${(b.day || {}).reserved ? ` (+$${num(b.day.reserved, 4)} reserved)` : ""}` }),
          h("p", { class: "small" }, "This month"),
          meter((b.month || {}).spent, (b.month || {}).cap, { label: "AI spend this month", reserved: (b.month || {}).reserved, text: `$${num((b.month || {}).spent, 4)} of $${num((b.month || {}).cap, 2)}` }),
          kv([["Per decision cap", `$${num(b.per_decision_cap, 2)}`], ["Calls today", String((b.day || {}).calls ?? 0)], ["Web searches today", String((b.day || {}).searches ?? 0)],
            ["Web search price", `$${num(b.web_search_per_call, 3)} each`]])),
        panel("Decisions", null, kv([["Total", String(dec.total ?? 0)], prov !== "xai_api" ? null : ["Total AI cost", `$${num(dec.cost || 0, 4)}`],
          ["Zero-cost share", dec.total ? `${pct(dec.zero_cost / dec.total, 0)} (${dec.zero_cost} of ${dec.total})` : "—"]])),
        panel("Model validation", null, modelsBlock(mv)))));
    return root;
  },
};

function modelsBlock(mv) {
  if (!mv) return empty("Not checked yet", "The desk checks each configured model against the API key when the orchestrator starts.");
  return h("div", null,
    h("p", null, statusChip(mv.status === "ok" ? "ok" : mv.status === "unverified" ? "pending" : "error"), " ", humanize(mv.status), mv.checked_at ? h("span", { class: "muted small" }, ` checked ${ago(mv.checked_at)}`) : null),
    mv.reason ? h("p", { class: "small" }, mv.reason) : null,
    kv([["Wanted", (mv.wanted || []).join(", ") || "—"], mv.missing && mv.missing.length ? ["Missing", h("span", { class: "down" }, mv.missing.join(", "))] : null]));
}
const provNodes = {};
window.addEventListener("hashchange", () => { for (const k of Object.keys(provNodes)) delete provNodes[k]; });
/** The provider cards keep the user's unsaved choice across the 10 s refresh. */
export function providerKeep(where, prov) {
  const key = where + ":" + (prov ? prov.provider + prov.changed_at : "none");
  if (!provNodes[key]) {
    for (const k of Object.keys(provNodes)) if (k.startsWith(where + ":")) delete provNodes[k];
    provNodes[key] = providerPicker(prov, { onSaved: () => store.refresh() });
  }
  return provNodes[key];
}
// ===================================================================== system
export const systemView = {
  title: "System status",
  load: async () => {
    const [ov, inc, cas, legacy] = await Promise.all([api.get("overview"), api.getRaw("/api/incidents?limit=30").catch(() => null),
      api.get("corporate-actions?status=open").catch(() => null), api.getRaw("/api/strategies").catch(() => null)]);
    store.overview = ov;
    return { ov, inc, cas, legacy };
  },
  render({ ov, inc, cas: caRows, legacy }) {
    const root = h("div", { class: "view" });
    root.appendChild(advCrumbs("System status"));
    root.appendChild(pageHead("System status", "Whether the background engine is running, recent errors, and one-off reviews."));
    const svc = Object.entries(ov.services || {});
    const cas = caRows ? caRows.filter((c) => c.blocks_buys).map((c) => ({ corporate_action_id: c.id,
      text: `${c.symbol}: unexplained price gap on ${c.ex_date}${c.detail ? ` (${typeof c.detail === "string" ? c.detail : JSON.stringify(c.detail)})` : ""}; new buys are blocked` }))
      : ov.attention.filter((a) => a.corporate_action_id);
    root.appendChild(h("div", { class: "cols" },
      h("div", { class: "col-main" },
        panel("Services", { meta: h("span", { class: "muted" }, "from heartbeats") }, svc.length
          ? table([{ label: "Service" }, { label: "Status" }, { label: "Last heartbeat", num: true }, { label: "Info" }],
            svc.map(([name, s]) => [h("span", null, serviceName(name), " ", h("span", { class: "mono muted small" }, name)), statusChip(s.age_s > 180 && name !== "api" ? "degraded" : s.status), `${dur(s.age_s)} ago`,
              h("span", { class: "wrap small mono" }, s.info ? JSON.stringify(s.info) : "")]), { caption: "Services" })
          : empty("No service is reporting", "Heartbeats appear when the supervisor starts the services (trading-ai run). Without them prices, decisions and the ledger do not advance.")),
        panel("Incidents", { meta: h("span", { class: "muted" }, "latest 30") }, incidentsTable(inc)),
        panel("Bookkeeping check", null, booksCheck(ov))),
      h("div", { class: "col-side" },
        panel("Older-engine strategies", null, legacyStrategies(legacy)),
        panel("Pre-upgrade portfolio", null, legacyBlock(ov)),
        panel("Corporate-action review", null, cas.length ? h("ul", { class: "feed" }, cas.map((a) => h("li", null,
          h("span", { class: "feed-x" }, a.text), h("button", { type: "button", class: "btn btn-sm", onclick: () => dismissCA(a) }, "Dismiss…"))))
          : empty("Nothing to review", "When a price gap is not explained by a split or dividend, new buys of that symbol stop until you review it here.")))));
    return root;
  },
};

function booksCheck(ov) {
  const c = ov.combined || {};
  const gaps = Object.entries(c.identity_gaps || {});
  const bad = gaps.filter(([, g]) => isNum(g) && Math.abs(g) >= 1e-4);
  const fx = ov.fx;
  return h("div", null,
    !gaps.length ? h("p", { class: "muted" }, "No portfolios yet.")
      : bad.length ? h("p", { class: "recon-bad" }, `✗ Does not add up: ${bad.map(([id, g]) => `${bookName(id)} is off by ${num(g, 4)}`).join("; ")}.`)
        : h("p", { class: "recon-ok" }, "✓ Every portfolio adds up: cash + what was paid for holdings = money put in + profit locked in."),
    h("p", { class: "small muted" }, fx ? `Exchange rate used for totals: USDINR ${num(fx.rate, 4)} on ${fx.date} (${fx.source}).` : "No USDINR reference rate stored yet."),
    c.note ? h("p", { class: "small muted" }, c.note) : null);
}

function incidentsTable(inc) {
  if (inc === null) return errorBox(["Incidents could not be loaded."], () => store.refresh());
  if (!inc.length) return empty("No incidents", "Errors and warnings from any service are recorded here.");
  return table([{ label: "Time" }, { label: "Severity" }, { label: "Service" }, { label: "Kind" }, { label: "Message" }],
    inc.map((i) => [timeEl(i.ts), chip(i.severity, i.severity === "critical" || i.severity === "error" ? "bad" : i.severity === "warning" ? "warn" : "muted"),
      h("span", { class: "mono" }, i.service), humanize(i.kind), h("span", { class: "wrap" }, i.message)]), { caption: "Incidents" });
}

function legacyBlock(ov) {
  const l = ov.legacy;
  if (!l || l.status === "empty") return empty("Nothing to migrate", "There was no pre-upgrade paper account, or it was empty.");
  if (l.status === "pending_assignment") return assignPanel(ov);
  const before = l.before || {}, after = l.after || {};
  return h("div", null,
    h("p", null, statusChip(l.status), l.assigned_book ? ` assigned to ${bookName(l.assigned_book)}` : ""),
    table([{ label: "" }, { label: "Before", num: true }, { label: "After", num: true }],
      [["Cash", money(before.cash, null), money(after.cash, null)],
        ["Positions value", money(before.positions_market_value, null), money(after.positions_market_value ?? after.positions_value, null)],
        ["Equity", money(before.equity_marked, null), money(after.equity_marked ?? after.equity, null)]], { caption: "Migration reconciliation" }),
    h("p", { class: l.reconciled ? "recon-ok" : "recon-bad" }, l.reconciled ? "Reconciled ✓" : "Not reconciled ✗", isNum(l.difference) ? h("span", { class: "num" }, `  difference ${signed(l.difference, 4)} USD`) : null),
    legacyTable(before));
}

function legacyStrategies(rows) {
  if (rows === null) return errorBox(["Older-engine strategies could not be loaded."], () => store.refresh());
  const pend = (rows || []).filter((sv) => sv.status === "pending_approval" && sv.strategy_name !== "trading_book");
  if (!pend.length) return empty("Nothing waiting", "The older engine sometimes proposes a variation of its strategy. It appears here for you to approve or reject; your portfolios never use it.");
  return h("ul", { class: "feed" }, pend.map((sv) => h("li", null,
    h("span", { class: "feed-x" }, h("strong", null, `#${sv.id} `), legacyStrategyText(sv)),
    h("button", { type: "button", class: "btn btn-sm", onclick: () => decideLegacy(sv) }, "Decide…"))));
}

function decideLegacy(sv) {
  const m = openModal(`Older-engine strategy #${sv.id}`);
  const out = h("div", { class: "form-errs" });
  const lost = isNum((sv.tested || {}).return) && sv.tested.return < 0;
  const act = (verb) => async () => {
    for (const b of btns) b.disabled = true;
    try {
      await api.post(`legacy-strategies/${sv.id}/${verb}`, {});
      closeModal();
      toast(verb === "approve" ? `Strategy #${sv.id} is now the older engine's strategy.` : `Strategy #${sv.id} rejected.`);
      store.refresh();
    } catch (e) { clear(out).appendChild(errorBox(e.errors)); for (const b of btns) b.disabled = false; }
  };
  const btns = [
    h("button", { type: "button", class: lost ? "btn btn-primary" : "btn", onclick: act("reject") }, "Reject"),
    h("button", { type: "button", class: lost ? "btn" : "btn btn-primary", onclick: act("approve") }, "Approve"),
  ];
  m.setBody(h("p", null, legacyStrategyText(sv)),
    h("p", { class: "small muted" }, "Approve makes it the older engine's strategy for the pre-upgrade paper account. Reject removes it from your to-do list. Either way your portfolios do not change."),
    out, h("div", { class: "modal-actions" }, h("button", { type: "button", class: "btn", onclick: closeModal }, "Cancel"), ...btns));
}

function dismissCA(a) {
  const m = openModal("Dismiss price gap");
  const out = h("div", { class: "form-errs" });
  const btn = h("button", { type: "button", class: "btn btn-primary", onclick: async () => {
    btn.disabled = true;
    try {
      await api.post(`corporate-actions/${a.corporate_action_id}/dismiss`, {});
      closeModal();
      toast("Gap dismissed. New buys of this symbol are allowed again.");
      store.refresh();
    } catch (e) { clear(out).appendChild(errorBox(e.errors)); btn.disabled = false; }
  } }, "Dismiss and allow buys");
  m.setBody(h("p", null, a.text), h("p", null, "Dismiss only if you checked that no split, bonus issue or dividend explains the gap. Positions are valued as they are; no adjustment is applied."), out,
    h("div", { class: "modal-actions" }, h("button", { type: "button", class: "btn", onclick: closeModal }, "Cancel"), btn));
}
