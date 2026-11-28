// First-run onboarding (#/setup) and the legacy-portfolio assignment.
import { h, api, clear, num, pct, money, bookName, uuid, errorBox, chip, isNum, panel, kv, MARKET_LABEL, CURRENCY, humanize, shortSym, cash } from "./dom.js";
import { store, go, toast } from "./store.js";
import { configForm, defaultConfig, ceilingsFor } from "./forms.js";
import { loadProvider, providerPicker } from "./grokbot.js";
import { openModal, closeModal } from "./store.js";

const STEPS = ["Style", "Markets", "Money", "Settings", "Review"];
const MARKETS = ["crypto", "us", "in"];

let wiz = null;

function freshWizard() {
  return { path: "auto", plan: null, planFor: null, step: 0, modes: "both", markets: new Set(["crypto"]), usd: 10000, inr: 500000, split: {}, forms: {},
    legacyTo: "", setupId: uuid(), applying: false, err: null, provider: "grok_bot", providerInfo: undefined };
}

function wantedBooks(ov) {
  const out = [];
  for (const m of MARKETS) {
    if (!wiz.markets.has(m)) continue;
    if (wiz.modes !== "trading") out.push(`investing:${m}`);
    if (wiz.modes !== "investing" && tradingAllowed(ov, m)) out.push(`trading:${m}`);
  }
  return out;
}

const tradingAllowed = (ov, m) => !!(ov && ov.markets && ov.markets[m] && ov.markets[m].trading_allowed);
const usdBooks = (books) => books.filter((b) => !b.endsWith(":in"));

function ensureSplit(books) {
  const usd = usdBooks(books);
  const keys = Object.keys(wiz.split);
  if (keys.length !== usd.length || !usd.every((b) => b in wiz.split)) {
    wiz.split = {};
    const each = usd.length ? Math.floor(100 / usd.length) : 0;
    usd.forEach((b, i) => { wiz.split[b] = i === 0 ? 100 - each * (usd.length - 1) : each; });
  }
}

function capitalOf(bookId) {
  if (bookId.endsWith(":in")) return wiz.inr;
  return (wiz.usd * (wiz.split[bookId] || 0)) / 100;
}

export const setupApplying = () => !!(wiz && wiz.applying);

export function renderSetup(root, ov) {
  if (wiz && wiz.applying) return renderApplying(root, ov);
  if (ov && ov.setup_done) return renderAfterSetup(root, ov);
  if (!wiz) wiz = freshWizard();
  if (wiz.path === "auto") return renderAuto(root, ov);
  const books = wantedBooks(ov);
  clear(root);
  const stepper = h("ol", { class: "stepper", "aria-label": "Setup steps" },
    STEPS.map((t, i) => h("li", { class: [i === wiz.step && "cur", i < wiz.step && "done"], "aria-current": i === wiz.step ? "step" : null },
      h("span", { class: "step-n num" }, String(i + 1)), h("span", null, t))));
  const body = h("div", { class: "wiz-body" });
  const errs = h("div", { class: "form-errs", "aria-live": "assertive" });
  const back = h("button", { type: "button", class: "btn", disabled: wiz.step === 0, onclick: () => { wiz.step--; renderSetup(root, store.overview); } }, "Back");
  const next = h("button", { type: "submit", class: "btn btn-primary" }, wiz.step === STEPS.length - 1 ? "Start paper trading" : "Continue");
  const form = h("form", { class: "wizard", onsubmit: (e) => { e.preventDefault(); advance(); } },
    h("div", { class: "wiz-head" }, h("h1", null, "Set up your practice money"),
      h("p", { class: "lede" }, "Everything here is simulated. No exchange or broker account is connected, and no real money moves."),
      h("p", null, h("button", { type: "button", class: "btn btn-ghost btn-sm", onclick: () => { wiz.path = "auto"; renderSetup(root, store.overview); } }, "← Back to automatic setup"))),
    stepper, body, errs, h("div", { class: "wiz-nav" }, back, next));
  root.appendChild(form);

  const steps = [stepModes, stepMarkets, stepCapital, stepBooks, stepReview];
  steps[wiz.step](body, ov, books);
  const firstInput = body.querySelector("input,select");
  if (firstInput && wiz.focusStep !== wiz.step) { wiz.focusStep = wiz.step; firstInput.focus({ preventScroll: true }); }

  async function advance() {
    clear(errs);
    const problems = validateStep(ov, books);
    if (problems.length) { errs.appendChild(errorBox(problems)); return; }
    if (wiz.step < STEPS.length - 1) { wiz.step++; renderSetup(root, store.overview); window.scrollTo(0, 0); return; }
    next.disabled = true;
    next.textContent = "Starting…";
    const payload = { setup_id: wiz.setupId, assign_legacy_to: wiz.legacyTo || null,
      books: books.map((id) => { const [mode, market] = id.split(":"); return { mode, market, capital: capitalOf(id), config: wiz.forms[id].read().config }; }) };
    try {
      await api.post("setup", payload);
      if (wiz.providerInfo && wiz.provider !== wiz.providerInfo.provider) await api.post("desk/provider", { provider: wiz.provider }).catch(() => null);
      wiz.applying = true;
      wiz.appliedAt = Date.now();
      wiz.books = books;
      renderSetup(root, store.overview);
    } catch (e) {
      errs.appendChild(errorBox(e.errors));
      next.disabled = false;
      next.textContent = "Start paper trading";
    }
  }
}

function validateStep(ov, books) {
  const p = [];
  if (wiz.step === 1 && !books.length) p.push(wiz.modes === "trading" && [...wiz.markets].every((m) => !tradingAllowed(ov, m))
    ? "Short-term trading is not available for the markets you picked. Add Crypto or US stocks, or choose Investing." : "Pick at least one market.");
  if (wiz.step === 2) {
    if (usdBooks(books).length && !(wiz.usd > 0)) p.push("Enter the USD paper capital (above 0).");
    if (books.some((b) => b.endsWith(":in")) && !(wiz.inr > 0)) p.push("Enter the INR paper capital (above 0).");
    const sum = usdBooks(books).reduce((a, b) => a + (wiz.split[b] || 0), 0);
    if (usdBooks(books).length > 1 && Math.abs(sum - 100) > 0.001) p.push(`The USD split adds up to ${num(sum, 2, 0)}%; it must add up to 100%.`);
  }
  if (wiz.step === 3) {
    for (const b of books) {
      const r = wiz.forms[b] && wiz.forms[b].read();
      if (r && r.errors.length) p.push(...r.errors.map((e) => `${bookName(b)}: ${e}`));
    }
  }
  return p;
}

function choice(name, value, checked, title, text, onchange, disabled, reason) {
  const id = `${name}-${value}`;
  return h("label", { class: ["choice", disabled && "is-disabled"], for: id },
    h("input", { id, type: name === "markets" ? "checkbox" : "radio", name, value, checked, disabled, onchange }),
    h("span", { class: "choice-t" }, title), h("span", { class: "choice-d" }, text),
    reason ? h("span", { class: "choice-why" }, reason) : null);
}

function stepModes(body, ov) {
  const pick = (v) => () => { wiz.modes = v; };
  body.append(h("fieldset", { class: "choices" }, h("legend", null, "How should the app use your paper money?"),
    choice("modes", "investing", wiz.modes === "investing", "Investing",
      "The app picks a mix of investments (or you pick it), buys it on a schedule and holds it. It tops the mix back up when it gets lopsided. Few decisions, low cost.", pick("investing")),
    choice("modes", "trading", wiz.modes === "trading", "Trading",
      "The app looks for short chances and buys with a stop-loss to cap the loss and a take-profit price to lock in a gain. Most chances are skipped because fees would eat the gain; crypto and US stocks only.", pick("trading")),
    choice("modes", "both", wiz.modes === "both", "Both",
      "Your paper money is split into separate investing and trading portfolios. Each has its own money, limits and results, so one never affects the other.", pick("both"))));
}

function stepMarkets(body, ov) {
  const note = (m) => {
    if (m === "in" && wiz.modes !== "investing") return "Investing only: Indian prices arrive once a day, so short-term trading is not offered.";
    return null;
  };
  body.append(h("fieldset", { class: "choices" }, h("legend", null, "Which markets?"),
    MARKETS.map((m) => {
      const onlyTrading = wiz.modes === "trading" && !tradingAllowed(ov, m);
      const desc = { crypto: "Bitcoin, Ethereum and other widely traded coins. Open around the clock, priced in dollars. Simulated against real Kraken prices.",
        us: "Widely traded US shares and funds, priced in dollars. Simulated from real quotes while the New York market is open.",
        in: "Widely traded Indian shares on the NSE, priced in rupees. Simulated at the day's official closing price." }[m];
      return choice("markets", m, wiz.markets.has(m) && !onlyTrading, MARKET_LABEL[m], desc,
        (e) => { if (e.target.checked) wiz.markets.add(m); else wiz.markets.delete(m); }, onlyTrading,
        onlyTrading ? "Not available for short-term trading: prices arrive once a day." : note(m));
    })));
}

function stepCapital(body, ov, books) {
  ensureSplit(books);
  const usd = usdBooks(books);
  const hasIn = books.some((b) => b.endsWith(":in"));
  const amounts = new Map();
  const refresh = () => { for (const [b, el] of amounts) el.textContent = money(capitalOf(b), CURRENCY[b.split(":")[1]], 0); updSum(); };
  const sumEl = h("p", { class: "weight-total", "aria-live": "polite" });
  const updSum = () => {
    const sum = usd.reduce((a, b) => a + (wiz.split[b] || 0), 0);
    const ok = Math.abs(sum - 100) < 0.001;
    sumEl.textContent = `Split ${num(sum, 2, 0)}% ${ok ? "✓" : "— must be 100%"}`;
    sumEl.className = "weight-total " + (ok ? "ok" : "bad");
  };
  if (usd.length) {
    body.append(h("fieldset", { class: "sched" }, h("legend", null, "US dollar portfolios"),
      h("div", { class: "field" }, h("label", { for: "usd" }, "Total paper money"),
        h("div", { class: "field-in" }, h("input", { id: "usd", type: "number", min: "1", step: "any", value: String(wiz.usd), oninput: (e) => { wiz.usd = Number(e.target.value); refresh(); } }), h("span", { class: "unit" }, "USD"))),
      usd.length > 1 ? h("div", { class: "tbl-wrap" }, h("table", { class: "tbl tbl-form" },
        h("thead", null, h("tr", null, h("th", { scope: "col" }, "Portfolio"), h("th", { scope: "col", class: "n" }, "Share"), h("th", { scope: "col", class: "n" }, "Money"))),
        h("tbody", null, usd.map((b) => {
          const amt = h("span", { class: "num" });
          amounts.set(b, amt);
          const id = "split-" + b.replace(":", "-");
          return h("tr", null, h("th", { scope: "row" }, h("label", { for: id }, bookName(b))),
            h("td", { class: "n" }, h("div", { class: "field-in" }, h("input", { id, type: "number", class: "w-in", min: "0", max: "100", step: "any", value: String(wiz.split[b]),
              oninput: (e) => { wiz.split[b] = Number(e.target.value) || 0; refresh(); } }), h("span", { class: "unit" }, "%"))),
            h("td", { class: "n" }, amt));
        })))) : h("p", { class: "help" }, `All of it goes to ${bookName(usd[0])}.`),
      usd.length > 1 ? sumEl : null));
  }
  if (hasIn) {
    body.append(h("fieldset", { class: "sched" }, h("legend", null, "Indian rupee portfolio"),
      h("div", { class: "field" }, h("label", { for: "inr" }, "Paper money for India investing"),
        h("div", { class: "field-in" }, h("input", { id: "inr", type: "number", min: "1", step: "any", value: String(wiz.inr), oninput: (e) => { wiz.inr = Number(e.target.value); } }), h("span", { class: "unit" }, "INR"))),
      h("p", { class: "help" }, "Kept in rupees. Home converts it to dollars at the latest reference rate for the total only.")));
  }
  const legacy = ov && ov.legacy;
  if (legacy && legacy.status === "pending_assignment") {
    const crypto = books.filter((b) => b.endsWith(":crypto"));
    body.append(legacyBox(legacy, crypto));
  }
  refresh();
}

function legacyBox(legacy, cryptoBooks) {
  const b = legacy.before || {};
  return h("fieldset", { class: "sched legacy" }, h("legend", null, "Your portfolio from before the upgrade"),
    h("p", null, "This existing paper account can become the starting balance of one crypto portfolio. Its cash and holdings move as they are; nothing is sold."),
    legacyTable(b),
    cryptoBooks.length ? h("div", { class: "field" }, h("label", { for: "legacy-to" }, "Assign it to"),
      h("select", { id: "legacy-to", onchange: (e) => { wiz.legacyTo = e.target.value; } },
        h("option", { value: "" }, "Not now (keep it waiting)"),
        cryptoBooks.map((id) => h("option", { value: id, selected: wiz.legacyTo === id }, bookName(id)))))
      : h("p", { class: "note" }, "Pick the Crypto market in step 2 to assign it now, or assign it later from Settings › Advanced › System status."));
}

export function legacyTable(b) {
  const pos = b.positions || [];
  return h("div", null,
    kv([["Cash", money(b.cash, "USD")], ["Positions value", money(b.positions_market_value, "USD")], ["Equity", money(b.equity_marked, "USD")]]),
    pos.length ? h("div", { class: "tbl-wrap" }, h("table", { class: "tbl" },
      h("thead", null, h("tr", null, ["Symbol", "Qty", "Avg cost", "Mark", "Mark source"].map((t, i) => h("th", { scope: "col", class: i && i < 4 ? "n" : null }, t)))),
      h("tbody", null, pos.map((p) => h("tr", null, h("td", { class: "mono" }, p.symbol), h("td", { class: "n" }, num(p.qty, 6, 0)),
        h("td", { class: "n" }, num(p.avg_price, 2)), h("td", { class: "n" }, num(p.mark, 2)), h("td", { class: "muted" }, humanize(p.mark_source))))))) : null);
}

function stepBooks(body, ov, books) {
  const limits = store.limits;
  for (const id of Object.keys(wiz.forms)) if (!books.includes(id)) delete wiz.forms[id];
  for (const id of books) {
    const [mode, market] = id.split(":");
    const ceilings = ceilingsFor(limits, mode, market);
    const sec = h("section", { class: "wiz-book", "aria-labelledby": "wb-" + id.replace(":", "-") },
      h("h2", { id: "wb-" + id.replace(":", "-") }, bookName(id), h("span", { class: "muted small" }, `  ${money(capitalOf(id), CURRENCY[market], 0)}`)));
    body.appendChild(sec);
    if (wiz.forms[id]) { sec.appendChild(wiz.forms[id].el); continue; }
    const holder = h("p", { class: "muted" }, "Loading instruments…");
    sec.appendChild(holder);
    api.get(`instruments?market=${market}&limit=10`).catch(() => []).then((rows) => {
      const syms = rows.filter((r) => r.eligible).map((r) => r.symbol);
      if (!wiz.forms[id]) wiz.forms[id] = configForm({ mode, market, config: defaultConfig(mode, market, syms, ceilings), ceilings, capital: capitalOf(id), presets: true, initialPreset: "balanced" });
      holder.replaceWith(wiz.forms[id].el);
    });
  }
}

const CAD = { none: "never", daily: "every day", weekly: "every week", biweekly: "every two weeks", monthly: "every month" };
const DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];
function when(sc, market) {
  if (!sc || sc.cadence === "none") return "never";
  const tz = market === "crypto" ? "UTC" : market === "us" ? "New York time" : "India time";
  const at = `${String(sc.hour).padStart(2, "0")}:00 ${tz}`;
  if (sc.cadence === "monthly") return `on day ${sc.day_of_month} of every month at ${at}`;
  if (sc.cadence === "weekly" || sc.cadence === "biweekly") return `${CAD[sc.cadence]} on ${DAYS[sc.weekday]} at ${at}`;
  return `${CAD[sc.cadence]} at ${at}`;
}

function stepReview(body, ov, books) {
  const bud = (store.usage && store.usage.budget) || (ov && ov.desk && ov.desk.budget) || {};
  body.append(h("h2", null, "What happens when you start"));
  const list = h("ol", { class: "review" });
  for (const id of books) {
    const [mode, market] = id.split(":");
    const cur = CURRENCY[market];
    const c = wiz.forms[id] ? wiz.forms[id].read().config : null;
    if (!c) continue;
    const items = [];
    items.push(`${money(capitalOf(id), cur, 0)} of paper money goes to ${bookName(id)}.`);
    if (mode === "investing") {
      items.push(mixSentence(c));
      items.push(c.start_immediately === false ? "The starting capital waits as cash until the first scheduled purchase." : "The starting capital is invested toward the target mix right away.");
      items.push(`Available cash is invested ${when(c.purchase, market)}, ${c.limits_mode === "custom" ? `at most ${money(c.max_order_notional, cur, 0)} per order` : "each order sized automatically from the portfolio's money"}.`);
      if (c.satellite_pct > 0) items.push(`Up to ${pct(c.satellite_pct, 0)} may hold researched satellite names, each with a ${pct(c.satellite_stop_pct, 0)} stop and a ${c.satellite_max_hold_days}-day limit.`);
      if (c.contribution.amount > 0) items.push(`${money(c.contribution.amount, cur, 0)} of new paper capital is added ${when(c.contribution.schedule, market)}.`);
      items.push(c.rebalance.method === "none" ? "The mix is never rebalanced." : `Rebalancing: ${humanize(c.rebalance.method)}${c.rebalance.method !== "calendar" ? `, when an investment is more than ${pct(c.rebalance.drift_threshold, 1)} away from its target share` : ""}${c.rebalance.allow_sells ? "" : "; new cash only, no sells"}.`);
      items.push(c.ai_review === "off" ? "No AI review; the app's rules decide." : "The AI reviewer checks each purchase and may delay or shrink it, never enlarge it.");
    } else {
      items.push(`The app watches ${c.symbols.length ? c.symbols.join(", ") : "the most traded symbols (picked as soon as data arrives)"}${c.symbols_mode === "auto" ? `, picked automatically and re-checked every ${c.auto.refresh === "quarterly" ? "quarter" : "month"},` : ""} every ${({ "15m": "15 minutes", "1h": "hour", "4h": "4 hours", "1d": "day" })[c.timeframe] || c.timeframe}. When a chance appears, the AI reviewer checks it.`);
      items.push(`One losing trade costs at most about ${pct(c.risk_per_trade_pct, 2)} of the portfolio; one trade can be up to ${pct(c.max_position_pct, 0)} of it, all trades together up to ${pct(c.max_exposure_pct, 0)}, at most ${c.max_open_positions} open at once.`);
      items.push(`Chances whose possible gain is less than ${num(c.min_reward_cost_ratio, 1)}× the fees are skipped.`);
      items.push(`Buying stops for the day after losing ${pct(c.max_daily_loss_pct, 1)}. Every trade has a stop-loss and a take-profit price, and is closed after ${c.exits.max_hold_hours} hours at the latest.`);
    }
    list.appendChild(h("li", null, h("h3", null, bookName(id)), h("ul", null, items.map((t) => h("li", null, t)))));
  }
  body.append(list);
  if (wiz.legacyTo) body.append(h("p", null, `Your pre-upgrade portfolio is assigned to ${bookName(wiz.legacyTo)}.`));
  const provBox = h("div", null, h("p", { class: "muted" }, "Loading the reviewer choices…"));
  body.append(h("section", { class: "wiz-book" }, h("h2", null, "Who double-checks decisions"),
    h("p", { class: "help" }, "The app's own rules always find chances, size orders and set stop-losses. You choose who double-checks them. You can change this later in Settings."),
    provBox));
  const fill = (p) => {
    wiz.providerInfo = p;
    clear(provBox).appendChild(providerPicker(p, { live: false, value: wiz.provider, onPick: (id) => { wiz.provider = id; } }));
    if (wiz.provider === "grok_bot") provBox.appendChild(h("p", { class: "help" }, "After you start, Settings walks you through the one-time Grok Bot connection. Until it is connected, investing purchases follow the app's rules and new short-term trades wait (stop-losses always work). Pick Rules only if you never want to connect it."));
  };
  if (wiz.providerInfo !== undefined) fill(wiz.providerInfo); else loadProvider().then(fill);
  body.append(h("div", { class: "alert alert-info" },
    h("p", null, `When the xAI API is used, AI spend is capped at ${money(bud.day && bud.day.cap, "USD")} a day and ${money(bud.month && bud.month.cap, "USD")} a month` +
      (isNum(bud.per_decision_cap) ? `, and ${money(bud.per_decision_cap, "USD")} per decision.` : ".")),
    h("p", null, "Idle checks run as code and cost nothing. If the budget runs out, new AI-dependent entries wait; exits keep running."),
    h("p", null, "You can pause, change settings or add paper money at any time. The built-in safety limits always apply.")));
}

function mixSentence(c) {
  const mix = c.assets.map((a) => `${shortSym(a.symbol)} ${num(a.weight * 100, 1, 0)}%`).join(", ");
  const every = c.auto && c.auto.refresh === "quarterly" ? "quarter" : "month";
  if (c.allocation === "auto") {
    return mix ? `What it buys, picked automatically from market data and re-checked every ${every}: ${mix}, with ${pct(c.cash_reserve_pct, 0)} kept as cash.`
      : `The target mix is picked automatically as soon as market data arrives (re-checked every ${every}); ${pct(c.cash_reserve_pct, 0)} stays as cash.`;
  }
  return `Target mix: ${mix}, with ${pct(c.cash_reserve_pct, 0)} kept as cash.`;
}

// ------------------------------------------------------------------ automatic setup (the default)
function renderAuto(root, ov) {
  clear(root);
  const legacy = ov && ov.legacy && ov.legacy.status === "pending_assignment" ? ov.legacy : null;
  const errs = h("div", { class: "form-errs", "aria-live": "assertive" });
  const planBox = h("div", { "aria-live": "polite" });
  const go_ = h("button", { type: "submit", class: "btn btn-primary btn-lg", disabled: true }, "Turn it on");
  const amount = h("input", { id: "auto-usd", type: "number", min: "1", step: "any", value: String(wiz.usd),
    oninput: (e) => { wiz.usd = Number(e.target.value); clearTimeout(timer); timer = setTimeout(plan, 500); } });
  let timer = 0;
  let seq = 0;
  const form = h("form", { class: "wizard", onsubmit: (e) => { e.preventDefault(); start(); } },
    h("div", { class: "wiz-head" }, h("h1", null, "Welcome. Let's set up your practice money"),
      h("p", { class: "lede" }, "Tell the app how much paper money to use. It decides the rest from market data: which markets, which assets and how much of each, when to buy, when to rebalance and how big each order may be. You can change any of it later."),
      h("p", { class: "small muted" }, "Everything is simulated. No exchange or broker account is connected, and no real money moves.")),
    h("div", { class: "field" }, h("label", { for: "auto-usd" }, "Paper money to start with"),
      h("div", { class: "field-in" }, amount, h("span", { class: "unit" }, "USD"))),
    legacy ? h("p", { class: "help" }, `You also have a paper portfolio from before the upgrade (${money((legacy.before || {}).equity_marked, "USD", 0)}). It is kept as it is and joins the crypto investing portfolio.`) : null,
    planBox, errs,
    h("div", { class: "wiz-nav" },
      h("button", { type: "button", class: "btn btn-ghost", onclick: () => { wiz.path = "manual"; wiz.step = 0; renderSetup(root, store.overview); } }, "Choose my own instead"),
      go_));
  root.appendChild(form);
  amount.focus({ preventScroll: true });

  async function plan() {
    const my = ++seq;
    clear(errs);
    go_.disabled = true;
    if (!(wiz.usd > 0)) { clear(planBox); errs.appendChild(errorBox(["Enter an amount above 0."])); return; }
    if (wiz.plan && wiz.planFor === wiz.usd) return show(wiz.plan);
    clear(planBox).appendChild(h("p", { class: "muted" }, "Looking at today's markets…"));
    try {
      const p = await api.get(`auto-plan?usd=${encodeURIComponent(wiz.usd)}`);
      if (my !== seq) return;
      wiz.plan = p; wiz.planFor = wiz.usd;
      show(p);
    } catch (e) {
      if (my !== seq) return;
      clear(planBox);
      errs.appendChild(errorBox(e.errors || ["Could not plan the setup right now."], plan));
    }
  }

  function show(p) {
    clear(planBox);
    planBox.appendChild(h("h2", null, "What the app decided"));
    planBox.appendChild(h("div", { class: "auto-plan" }, p.books.map((b) => {
      const c = b.config;
      const items = [];
      if (b.mode === "investing") {
        items.push(mixSentence(c));
        items.push(`Invests the starting money right away, then any spare cash every ${DAYS[c.purchase.weekday]} at ${String(c.purchase.hour).padStart(2, "0")}:00 ${b.market === "crypto" ? "UTC" : b.market === "us" ? "New York time" : "India time"}.`);
        items.push(`Rebalances when one of them is more than ${num(c.rebalance.drift_threshold * 100, 0)} points away from its target share. Order sizes scale with the portfolio.`);
      } else {
        items.push(`Watches ${c.symbols.map(shortSym).join(", ")} every hour and trades only when the possible gain is at least ${num(c.min_reward_cost_ratio, 1, 0)}× the fees. One losing trade costs at most about ${pct(c.risk_per_trade_pct, 1)} of the portfolio.`);
      }
      return h("section", { class: "wiz-book" },
        h("h3", null, bookName(b.book_id).replace(/^./, (ch) => ch.toUpperCase()), h("span", { class: "muted" }, ` · ${cash(b.capital, b.currency)}`)),
        h("ul", null, items.map((x) => h("li", null, x))),
        (b.why || []).length ? h("p", { class: "help" }, `Why: ${b.why.join("; ")}.`) : null);
    })));
    if ((p.notes || []).length) planBox.appendChild(h("ul", { class: "auto-notes small muted" }, p.notes.map((n) => h("li", null, n))));
    const provBox = h("div", null, h("p", { class: "muted" }, "Loading the reviewer choices…"));
    planBox.appendChild(h("section", { class: "wiz-book" }, provBox,
      h("p", { class: "help" }, "Either way the app's own rules find chances, size orders and set stop-losses. You can change this later in Settings.")));
    const fill = (info) => {
      wiz.providerInfo = info;
      clear(provBox).appendChild(providerPicker(info, { live: false, value: wiz.provider, onPick: (id) => { wiz.provider = id; } }));
    };
    if (wiz.providerInfo !== undefined) fill(wiz.providerInfo); else loadProvider().then(fill);
    go_.disabled = false;
  }

  async function start() {
    if (!wiz.plan || wiz.planFor !== wiz.usd) return plan();
    go_.disabled = true;
    go_.textContent = "Starting…";
    const p = wiz.plan;
    try {
      await api.post("setup", { setup_id: wiz.setupId, assign_legacy_to: p.assign_legacy_to || null,
        books: p.books.map((b) => ({ mode: b.mode, market: b.market, capital: b.capital, config: b.config })) });
      if (wiz.providerInfo && wiz.provider !== wiz.providerInfo.provider) await api.post("desk/provider", { provider: wiz.provider }).catch(() => null);
      wiz.applying = true;
      wiz.appliedAt = Date.now();
      wiz.books = p.books.map((b) => b.book_id);
      renderSetup(root, store.overview);
    } catch (e) {
      errs.appendChild(errorBox(e.errors));
      go_.disabled = false;
      go_.textContent = "Turn it on";
    }
  }
  plan();
}

function renderApplying(root, ov) {
  clear(root);
  const done = ov && ov.setup_done && wiz.books.every((b) => ov.books.some((x) => x.id === b));
  if (done) {
    const books = wiz.books;
    wiz = null;
    toast("All set. Your paper portfolios are running.");
    go("#/home");
    return;
  }
  const waited = (Date.now() - wiz.appliedAt) / 1000;
  root.appendChild(h("div", { class: "applying", role: "status" },
    h("div", { class: "spinner", "aria-hidden": "true" }),
    h("h1", null, "Applying your setup…"),
    h("p", null, "The app is creating your portfolios and putting the paper money in. This page updates by itself."),
    h("ul", { class: "plain" }, wiz.books.map((b) => h("li", null, (ov && ov.books.some((x) => x.id === b)) ? "✓ " : "… ", bookName(b)))),
    waited > 30 ? h("p", { class: "alert alert-warn" }, "This is taking longer than usual. The background engine may not be running: start it with “trading-ai run”, or check Settings › Advanced › System status.") : null));
  setTimeout(() => { if (wiz && wiz.applying && location.hash.startsWith("#/setup")) store.refresh(); }, 2000);
}

function renderAfterSetup(root, ov) {
  clear(root);
  const legacy = ov.legacy;
  if (legacy && legacy.status === "pending_assignment") {
    root.appendChild(h("div", { class: "page-h" }, h("h1", null, "Give your earlier portfolio a home")));
    root.appendChild(assignPanel(ov));
    return;
  }
  root.appendChild(h("div", { class: "page-h" }, h("h1", null, "Setup is complete")));
  root.appendChild(panel(null, null, h("p", null, "Your portfolios are set up. Change one's settings from its market page or from Settings."),
    h("p", null, h("a", { href: "#/home", class: "btn btn-primary" }, "Go to Home"))));
}

export function assignPanel(ov) {
  const crypto = ov.books.filter((b) => b.market === "crypto");
  const out = h("div", { class: "form-errs" });
  const sel = h("select", { id: "assign-to" }, crypto.map((b) => h("option", { value: b.id }, bookName(b.id))));
  const btn = h("button", { type: "button", class: "btn btn-primary", onclick: async () => {
    btn.disabled = true;
    try {
      await api.post("migration/assign", { book_id: sel.value });
      toast("Assignment requested. It takes effect within a few seconds.");
      store.refresh();
    } catch (e) { clear(out).appendChild(errorBox(e.errors)); btn.disabled = false; }
  } }, "Assign portfolio");
  return panel("Pre-upgrade portfolio", { meta: chip("waiting for assignment", "warn") },
    h("p", null, "Before the upgrade, this paper account held the balances below. Assign it to a crypto portfolio to carry them over unchanged; nothing is sold."),
    legacyTable(ov.legacy.before || {}),
    crypto.length ? h("div", { class: "inline-form" }, h("label", { for: "assign-to" }, "Crypto portfolio"), sel, btn)
      : h("p", { class: "note" }, "There is no crypto portfolio to assign it to. It stays waiting; nothing is lost."),
    out);
}

// ------------------------------------------------------------------ add a book after setup
export function openAddBook(prefer) {
  const ov = store.overview;
  const have = new Set(((ov && ov.books) || []).map((b) => b.id));
  const opts = [];
  for (const m of MARKETS) for (const mode of ["investing", "trading"]) {
    const id = `${mode}:${m}`;
    if (have.has(id)) continue;
    if (mode === "trading" && !tradingAllowed(ov, m)) continue;
    opts.push(id);
  }
  const m = openModal("Add a portfolio", { wide: true });
  if (!opts.length) {
    m.setBody(h("p", null, "Every available portfolio already exists. Add money to an existing one instead."),
      h("div", { class: "modal-actions" }, h("button", { type: "button", class: "btn", onclick: closeModal }, "Close")));
    return;
  }
  let id = opts.includes(prefer) ? prefer : opts[0];
  let form = null;
  const formBox = h("div");
  const out = h("div", { class: "form-errs", "aria-live": "assertive" });
  const cap = h("input", { id: "ab-cap", type: "number", min: "0", step: "any", inputmode: "decimal", value: "1000" });
  const unit = h("span", { class: "unit" });
  const sel = h("select", { id: "ab-book", onchange: (e) => { id = e.target.value; build(); } },
    opts.map((o) => h("option", { value: o, selected: o === id }, bookName(o))));
  async function build() {
    const [mode, market] = id.split(":");
    unit.textContent = CURRENCY[market];
    if (market === "in" && cap.value === "1000") cap.value = "100000";
    clear(formBox).appendChild(h("p", { class: "muted" }, "Loading instruments…"));
    const rows = await api.get(`instruments?market=${market}&limit=10`).catch(() => []);
    const ceilings = ceilingsFor(store.limits, mode, market);
    form = configForm({ mode, market, config: defaultConfig(mode, market, rows.filter((r) => r.eligible).map((r) => r.symbol), ceilings),
      ceilings, capital: Number(cap.value) || 0, presets: true, initialPreset: "balanced" });
    clear(formBox).appendChild(form.el);
  }
  const btn = h("button", { type: "submit", class: "btn btn-primary" }, "Add portfolio");
  m.setBody(h("form", { class: "modal-form", onsubmit: async (e) => {
    e.preventDefault();
    clear(out);
    const capital = Number(cap.value);
    const { config, errors } = form ? form.read() : { config: null, errors: ["The settings are still loading."] };
    if (!(capital >= 0)) errors.push("Enter the paper money to start with (0 or more).");
    if (errors.length) { out.appendChild(errorBox(errors)); return; }
    const [mode, market] = id.split(":");
    btn.disabled = true;
    try {
      await api.post("books", { mode, market, capital, config });
      closeModal();
      toast(`${bookName(id)} is being created. It appears within a few seconds.`);
      store.refresh();
    } catch (er) { out.appendChild(errorBox(er.errors)); btn.disabled = false; }
  } },
    h("p", null, "Paper money only. A new portfolio has its own money, settings and results; your others are not affected."),
    h("div", { class: "grid-2" },
      h("div", { class: "field" }, h("label", { for: "ab-book" }, "Which one"), sel),
      h("div", { class: "field" }, h("label", { for: "ab-cap" }, "Paper money to start with"), h("div", { class: "field-in" }, cap, unit))),
    formBox, out,
    h("div", { class: "modal-actions" }, h("button", { type: "button", class: "btn", onclick: closeModal }, "Cancel"), btn)));
  build();
}
