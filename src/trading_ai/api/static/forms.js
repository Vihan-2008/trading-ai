// Book settings forms (shared by onboarding, the market page and Settings) and the book action modals.
import {
  h, api, clear, isNum, num, pct, money, bookName, humanize, uuid, errorBox, chip, CURRENCY, MARKET_TZ, utc, dt, focusHeading,
} from "./dom.js";
import { store, openModal, closeModal, toast } from "./store.js";
import { term } from "./glossary.js";

// ------------------------------------------------------------------ ceilings and defaults
/** Mirrors risk.limits.ceilings_for so ceilings show before a book exists. */
export function ceilingsFor(limits, mode, market) {
  const hard = limits && limits.hard;
  if (!hard) return {};
  const ol = hard.order_limits;
  if (ol && ol.mode === "relative") {
    const cap = market === "in" ? ol.absolute_max_order_inr : ol.absolute_max_order_usd;
    const oc = isNum(cap) ? { max_order_notional: cap } : {};
    if (mode === "trading") return { max_position_pct: hard.max_position_pct, max_exposure_pct: hard.max_gross_exposure_pct, max_daily_loss_pct: hard.max_daily_loss_pct, ...oc };
    return { max_asset_weight: (hard.investing || {}).max_asset_weight, ...oc };
  }
  if (mode === "trading") {
    return { max_position_pct: hard.max_position_pct, max_exposure_pct: hard.max_gross_exposure_pct,
      max_daily_loss_pct: hard.max_daily_loss_pct, max_order_notional: hard.max_order_notional };
  }
  const il = hard.investing || {};
  return { max_order_notional: market === "in" ? il.max_order_notional_inr : il.max_order_notional_usd,
    max_asset_weight: il.max_asset_weight };
}

const clone = (o) => JSON.parse(JSON.stringify(o));

export function defaultConfig(mode, market, symbols, ceilings) {
  const cap = ceilings && ceilings.max_order_notional;
  if (mode === "trading") {
    return { kind: "trading", timeframe: "1h", symbols_mode: "auto", auto: { count: null, refresh: "monthly" }, symbols: [],
      setups: ["trend_pullback", "range_mean_reversion", "volume_breakout"],
      risk_per_trade_pct: 0.005, max_position_pct: Math.min(0.2, ceilings.max_position_pct ?? 0.2),
      max_exposure_pct: Math.min(0.5, ceilings.max_exposure_pct ?? 0.5), max_open_positions: 3,
      max_daily_loss_pct: Math.min(0.02, ceilings.max_daily_loss_pct ?? 0.02),
      max_order_notional: Math.min(1000, cap ?? 1000),
      exits: { stop_atr_mult: 2, target_r: 2, max_hold_hours: 48 }, use_forecast: "auto", min_reward_cost_ratio: 3, limits_mode: "auto" };
  }
  return { kind: "investing", allocation: "auto", auto: { count: null, refresh: "monthly" }, assets: [], phase_out: [], cash_reserve_pct: 0.05,
    contribution: { amount: 0, schedule: { cadence: "none", weekday: 0, day_of_month: 1, hour: 11 } },
    purchase: { cadence: "weekly", weekday: 0, day_of_month: 1, hour: 11 },
    rebalance: { method: "threshold", drift_threshold: 0.05, calendar: "quarterly", allow_sells: true, min_trade: market === "in" ? 2000 : 25 },
    max_order_notional: market === "in" ? Math.min(100000, cap ?? 100000) : Math.min(1000, cap ?? 1000), ai_review: "advisory",
    start_immediately: true, limits_mode: "auto", satellite_pct: 0.1, satellite_stop_pct: 0.15, satellite_max_hold_days: 180 };
}

const get = (o, path) => path.split(".").reduce((a, k) => (a == null ? a : a[k]), o);
const set = (o, path, v) => {
  const ks = path.split(".");
  let a = o;
  for (const k of ks.slice(0, -1)) a = a[k] = a[k] || {};
  a[ks[ks.length - 1]] = v;
};

const WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];
/** Presets fill beginner-friendly values; ceilings are applied on top, so a preset never exceeds a hard limit. */
export const PRESETS = {
  trading: {
    cautious: { label: "Cautious", desc: "Few, slow trades. One losing trade costs about 0.25%; stops buying for the day after losing 1%.",
      values: { timeframe: "4h", risk_per_trade_pct: 0.0025, max_position_pct: 0.1, max_exposure_pct: 0.3, max_open_positions: 2, max_daily_loss_pct: 0.01,
        exits: { stop_atr_mult: 2.5, target_r: 2, max_hold_hours: 96 }, min_reward_cost_ratio: 4 } },
    balanced: { label: "Balanced", desc: "Checks every hour. One losing trade costs about 0.5%; stops buying for the day after losing 2%.",
      values: { timeframe: "1h", risk_per_trade_pct: 0.005, max_position_pct: 0.2, max_exposure_pct: 0.5, max_open_positions: 3, max_daily_loss_pct: 0.02,
        exits: { stop_atr_mult: 2, target_r: 2, max_hold_hours: 48 }, min_reward_cost_ratio: 3 } },
    active: { label: "Active", desc: "Checks every 15 minutes. One losing trade costs about 1%; more trades, more fees.",
      values: { timeframe: "15m", risk_per_trade_pct: 0.01, max_position_pct: 0.25, max_exposure_pct: 0.5, max_open_positions: 5, max_daily_loss_pct: 0.03,
        exits: { stop_atr_mult: 1.5, target_r: 2, max_hold_hours: 24 }, min_reward_cost_ratio: 3 } },
  },
  investing: {
    cautious: { label: "Cautious", desc: "Buys once a month, keeps 10% cash, rebalances only with new cash.",
      values: { cash_reserve_pct: 0.1, purchase: { cadence: "monthly", day_of_month: 1, hour: 11 }, rebalance: { method: "threshold", drift_threshold: 0.08, allow_sells: false } } },
    balanced: { label: "Balanced", desc: "Buys every week, keeps 5% cash, rebalances when the mix is 5 points off.",
      values: { cash_reserve_pct: 0.05, purchase: { cadence: "weekly", weekday: 0, hour: 11 }, rebalance: { method: "threshold", drift_threshold: 0.05, allow_sells: true } } },
    active: { label: "Active", desc: "Buys every day, keeps 2% cash, rebalances when the mix is 3 points off or every quarter.",
      values: { cash_reserve_pct: 0.02, purchase: { cadence: "daily", hour: 11 }, rebalance: { method: "both", drift_threshold: 0.03, calendar: "quarterly", allow_sells: true } } },
  },
};

const SETUPS = { trend_pullback: "Trend pullback", range_mean_reversion: "Range mean reversion", volume_breakout: "Volume breakout" };

function trimPct(v) {
  return isNum(v) ? String(+(v * 100).toFixed(4)) : "";
}

let fid = 0;
const nextId = (p) => `${p}-${++fid}`;

// ------------------------------------------------------------------ config form
/**
 * Editable form for one book's config. Returns {el, read() -> {config, errors[]}}.
 * Values are kept in a working copy; percentages are shown as % and stored as fractions.
 */
export function configForm({ mode, market, config, ceilings = {}, capital = null, presets = false, initialPreset = null, bookId = null }) {
  const cfg = clone(config);
  // Settings saved before automatic selection existed are the user's own list.
  if (mode === "investing") { cfg.allocation = cfg.allocation || "custom"; cfg.phase_out = cfg.phase_out || []; }
  if (mode === "trading") cfg.symbols_mode = cfg.symbols_mode || "custom";
  cfg.auto = cfg.auto || { count: null, refresh: "monthly" };
  let lastPick = null;
  if (mode === "investing" && cfg.start_immediately === undefined) cfg.start_immediately = true;
  if (mode === "trading" && cfg.min_reward_cost_ratio === undefined) cfg.min_reward_cost_ratio = 3;
  if (!cfg.limits_mode) cfg.limits_mode = "auto";
  if (mode === "investing") {
    if (cfg.satellite_pct === undefined) cfg.satellite_pct = 0.1;
    if (cfg.satellite_stop_pct === undefined) cfg.satellite_stop_pct = 0.15;
    if (cfg.satellite_max_hold_days === undefined) cfg.satellite_max_hold_days = 180;
  }
  const cur = CURRENCY[market];
  const fieldErrors = new Map(); // path -> element
  const el = h("div", { class: "cfg-form" });
  let internal = [];
  const external = [];
  const changed = () => { internal.forEach((f) => f()); external.forEach((f) => f()); };

  function errSlot(path) {
    const e = h("p", { class: "field-err", "aria-live": "polite" });
    fieldErrors.set(path, e);
    return e;
  }

  function ceilNote(key, asPct) {
    const c = ceilings[key];
    if (!isNum(c)) return null;
    return h("span", { class: "ceil", title: "Safety limit from config/risk_limits.yaml. Your settings can only be stricter." },
      `limit ${asPct ? pct(c, 2) : money(c, cur, 0)}`);
  }

  function field(path, label, type, o = {}) {
    // Remember the on-screen label so the review table can show "Risk per trade" instead of the config key.
    FIELD_LABELS[path] = (typeof label === "string" ? label : String(label.textContent || "")).replace(/\?$/, "").trim();
    const id = nextId("f");
    const v = get(cfg, path);
    let input;
    if (type === "select") {
      input = h("select", { id, onchange: (e) => { set(cfg, path, o.int ? +e.target.value : e.target.value); changed(); } },
        o.options.map(([val, txt]) => h("option", { value: String(val), selected: String(v) === String(val) }, txt)));
    } else if (type === "bool") {
      input = h("input", { id, type: "checkbox", checked: !!v, onchange: (e) => { set(cfg, path, e.target.checked); changed(); } });
    } else {
      const isPct = type === "pct";
      input = h("input", { id, type: "number", inputmode: "decimal", step: o.step || (type === "int" ? "1" : "any"),
        min: o.min, max: o.max, value: isPct ? trimPct(v) : isNum(v) ? String(v) : "", "aria-describedby": id + "-help",
        oninput: (e) => {
          const raw = e.target.value.trim();
          const n = raw === "" ? NaN : Number(raw);
          set(cfg, path, Number.isFinite(n) ? (isPct ? n / 100 : type === "int" ? Math.round(n) : n) : null);
          changed();
        } });
    }
    const unit = type === "pct" ? "%" : type === "money" ? cur : o.unit || null;
    return h("div", { class: ["field", type === "bool" && "field-bool"], dataset: { path } },
      h("label", { for: id }, label),
      h("div", { class: "field-in" }, input, unit ? h("span", { class: "unit" }, unit) : null, ceilNote(o.ceil || "", type === "pct")),
      o.help ? helpEl(id, o.help) : null,
      errSlot(path));
  }

  function helpEl(id, help) {
    const p = h("p", { class: "help", id: id + "-help" });
    if (typeof help === "function") { const upd = () => { p.textContent = help(); }; internal.push(upd); upd(); } else p.textContent = help;
    return p;
  }

  function scheduleFields(path, label) {
    const box = h("fieldset", { class: "sched" }, h("legend", null, label));
    const sync = () => {
      const c = get(cfg, path + ".cadence");
      box.querySelector('[data-path$=".weekday"]').hidden = !(c === "weekly" || c === "biweekly");
      box.querySelector('[data-path$=".day_of_month"]').hidden = c !== "monthly";
      box.querySelector('[data-path$=".hour"]').hidden = c === "none";
    };
    box.append(
      field(path + ".cadence", "How often", "select", { options: [["none", "Never"], ["daily", "Daily"], ["weekly", "Weekly"], ["biweekly", "Every two weeks"], ["monthly", "Monthly"]],
        help: "Never switches this schedule off." }),
      field(path + ".weekday", "Day of week", "select", { int: true, options: WEEKDAYS.map((d, i) => [i, d]), help: "The day it runs each week." }),
      field(path + ".day_of_month", "Day of month", "int", { min: 1, max: 28, help: "1–28, so every month has it." }),
      field(path + ".hour", "Hour", "int", { min: 0, max: 23, unit: MARKET_TZ[market], help: market === "crypto" ? "Crypto schedules run on UTC." : "Market-local time; runs at the next session if the market is closed." }));
    internal.push(sync);
    requestAnimationFrame(sync);
    return box;
  }

  // ---- instrument search (shared by the asset and symbol pickers)
  function searchBox(onPick, label, has) {
    const id = nextId("q");
    const results = h("ul", { class: "pick-results", role: "list" });
    let timer = 0, seq = 0;
    const input = h("input", { id, type: "search", placeholder: market === "us" ? "e.g. AAPL or US:VTI" : market === "in" ? "e.g. INFY or NSE:TCS" : "e.g. BTC", autocomplete: "off",
      oninput: () => { clearTimeout(timer); timer = setTimeout(run, 250); },
      onkeydown: (e) => { if (e.key === "Enter") { e.preventDefault(); run(true); } } });
    async function run(manual) {
      const q = input.value.trim();
      const my = ++seq;
      clear(results);
      let rows = [];
      try { rows = await api.get(`instruments?market=${market}&q=${encodeURIComponent(q)}&limit=12`); } catch (e) {
        results.appendChild(h("li", { class: "muted" }, "Search failed: " + e.message));
        return;
      }
      if (my !== seq) return;
      for (const r of rows) {
        results.appendChild(h("li", null,
          h("button", { type: "button", class: "btn btn-sm", disabled: !r.eligible || has(r.symbol), onclick: () => { onPick(r.symbol); input.value = ""; clear(results); } }, has(r.symbol) ? "Added" : "Add"),
          h("span", { class: "mono" }, r.symbol), r.name ? h("span", { class: "muted" }, r.name) : null,
          r.eligible ? chip("eligible", "ok", r.reason) : chip("not eligible", "bad", r.reason),
          !r.eligible ? h("span", { class: "muted small" }, r.reason) : null));
      }
      const typed = normalise(q);
      if (typed && !rows.some((r) => r.symbol === typed)) {
        results.appendChild(h("li", null,
          h("button", { type: "button", class: "btn btn-sm", onclick: () => { onPick(typed); input.value = ""; clear(results); } }, "Add"),
          h("span", { class: "mono" }, typed),
          chip("not in the instrument list", "warn", "Eligibility is checked by the ledger when it trades."),
        ));
      }
      if (!rows.length && !typed && manual !== undefined) results.appendChild(h("li", { class: "muted" }, "No instruments found. Type an exact symbol to add it."));
    }
    function normalise(q) {
      q = q.toUpperCase().replace(/\s+/g, "");
      if (q.length < 2) return "";
      if (market === "us") return q.startsWith("US:") ? q : "US:" + q;
      if (market === "in") return q.startsWith("NSE:") ? q : "NSE:" + q;
      return q.includes("/") ? q : q.length >= 3 && q.length <= 5 ? q + "/USD" : "";
    }
    requestAnimationFrame(() => run());
    return h("div", { class: "pick" }, h("label", { for: id }, label), input, results);
  }

  // ---- investing: assets with weights
  function assetsEditor() {
    const list = h("tbody");
    const total = h("p", { class: "weight-total", "aria-live": "polite" });
    const box = h("div", { class: "assets-custom" },
      h("p", { class: "help" }, "Shares are of the invested money (after the cash cushion) and must add up to 100%.",
        isNum(ceilings.max_asset_weight) ? ` One asset may be at most ${pct(ceilings.max_asset_weight, 0)} of the portfolio.` : ""),
      h("div", { class: "tbl-wrap" }, h("table", { class: "tbl tbl-form" },
        h("thead", null, h("tr", null, h("th", { scope: "col" }, "Symbol"), h("th", { scope: "col", class: "n" }, "Share"), h("th", { scope: "col" }, h("span", { class: "sr-only" }, "Remove")))),
        list)),
      total,
      h("div", { class: "row-actions" }, h("button", { type: "button", class: "btn btn-sm", onclick: () => {
        const n = cfg.assets.length;
        if (!n) return;
        const w = Math.floor(10000 / n) / 10000;
        cfg.assets.forEach((a, i) => { a.weight = i === 0 ? +(1 - w * (n - 1)).toFixed(4) : w; });
        draw(); changed();
      } }, "Split evenly")),
      searchBox((sym) => { if (!cfg.assets.some((a) => a.symbol === sym)) { cfg.assets.push({ symbol: sym, weight: 0 }); draw(); changed(); } }, "Add an investment", (sym) => cfg.assets.some((a) => a.symbol === sym)),
      errSlot("assets"));
    function draw() {
      clear(list);
      cfg.assets.forEach((a, i) => {
        const id = nextId("w");
        list.appendChild(h("tr", null,
          h("td", null, h("label", { for: id, class: "mono" }, a.symbol)),
          h("td", { class: "n" }, h("div", { class: "field-in" }, h("input", { id, type: "number", min: "0", max: "100", step: "any", class: "w-in", value: trimPct(a.weight),
            oninput: (e) => { const n = Number(e.target.value); a.weight = Number.isFinite(n) ? n / 100 : 0; changed(); } }), h("span", { class: "unit" }, "%"))),
          h("td", null, h("button", { type: "button", class: "btn btn-ghost btn-sm", "aria-label": `Remove ${a.symbol}`,
            onclick: () => { cfg.assets.splice(i, 1); draw(); changed(); } }, "Remove"))));
      });
      if (!cfg.assets.length) list.appendChild(h("tr", null, h("td", { colspan: "3", class: "muted" }, "Nothing chosen yet. Search below and add at least one.")));
    }
    box.redraw = draw;
    internal.push(() => {
      const sum = cfg.assets.reduce((a, x) => a + (x.weight || 0), 0);
      const ok = Math.abs(sum - 1) < 1e-6;
      total.textContent = `Total ${num(sum * 100, 2, 0)}% ${ok ? "✓" : "— must be 100%"}`;
      total.className = "weight-total " + (ok ? "ok" : "bad");
    });
    draw();
    return box;
  }

  // ---- automatic selection (investing assets + weights, trading symbols)
  function autoBlock(kind) {
    const isInv = kind === "investing";
    const key = isInv ? "allocation" : "symbols_mode";
    const group = nextId("al");
    const seg = h("div", { class: "segmented", role: "radiogroup", "aria-label": isInv ? "How assets are chosen" : "How symbols are chosen" },
      [["auto", "Automatic (recommended)"], ["custom", "Choose my own"]].map(([v, label]) => {
        const id = nextId("alo");
        return h("label", { for: id, class: "seg" }, h("input", { id, type: "radio", name: group, value: v, checked: cfg[key] === v,
          onchange: () => {
            cfg[key] = v;
            if (v === "auto") pick();
            else if (isInv && !cfg.assets.length && lastPick && lastPick.available) setFromPick(lastPick);
            else if (!isInv && !cfg.symbols.length && lastPick && lastPick.available) cfg.symbols = [...new Set(lastPick.symbols)];
            redraw(); changed();
          } }), h("span", null, label));
      }));
    const status = h("p", { class: "help", "aria-live": "polite" });
    const table = h("div");
    const defN = isInv ? { crypto: 3, us: 6, in: 6 }[market] : { crypto: 3, us: 3, in: 0 }[market];
    const countId = nextId("ac");
    const countIn = h("input", { id: countId, type: "number", min: "1", max: "20", step: "1", class: "w-in", value: cfg.auto.count ?? "", placeholder: String(defN),
      onchange: (e) => { const n = parseInt(e.target.value, 10); cfg.auto.count = Number.isInteger(n) && n >= 1 && n <= 20 ? n : null; pick(); } });
    const refId = nextId("ar");
    const refreshSel = h("select", { id: refId, onchange: (e) => { cfg.auto.refresh = e.target.value; changed(); } },
      [["monthly", "Every month"], ["quarterly", "Every quarter"]].map(([v, l]) => h("option", { value: v, selected: cfg.auto.refresh === v }, l)));
    const autoPanel = h("div", null,
      h("p", { class: "help" }, isInv
        ? "The app picks the biggest, steadiest investments in this market and gives the bigger, steadier ones a larger share. It re-checks on the schedule below and only changes the list when the market has really moved; anything that drops out is sold at the next rebalance."
        : "The app watches the most traded names (they are the cheapest to trade) and refreshes the list on the schedule below. Anything with an open trade is never dropped."),
      h("div", { class: "grid-2" },
        h("div", { class: "field" }, h("label", { for: countId }, isInv ? "How many to hold" : "How many to watch"),
          h("div", { class: "field-in" }, countIn), h("p", { class: "help" }, `Empty = the app's choice (${defN} for ${({ crypto: "crypto", us: "US stocks", in: "Indian stocks" })[market]}).`)),
        h("div", { class: "field" }, h("label", { for: refId }, "Re-check the picks"), h("div", { class: "field-in" }, refreshSel),
          h("p", { class: "help" }, "How often the app looks again at what it picked. It only changes the picks when the market has really moved."))),
      h("div", { class: "row-actions" }, h("button", { type: "button", class: "btn btn-sm", onclick: () => pick() }, "Re-pick now")),
      table, status);
    const customPanel = isInv ? assetsEditor() : symbolsEditor();
    function setFromPick(r) {
      cfg.assets = r.symbols.map((s) => ({ symbol: s, weight: r.weights[s] }));
      cfg.phase_out = r.phase_out || [];
    }
    function drawTable() {
      clear(table);
      const rows = isInv ? cfg.assets.map((a) => [a.symbol, pct(a.weight, 1)]) : cfg.symbols.map((s) => [s, ""]);
      if (!rows.length) return;
      table.appendChild(h("div", { class: "tbl-wrap" }, h("table", { class: "tbl" },
        h("thead", null, h("tr", null, h("th", { scope: "col" }, isInv ? "Picked for you" : "Picked for you"), isInv ? h("th", { scope: "col", class: "n" }, "Target share") : null)),
        h("tbody", null, rows.map(([s, w]) => h("tr", null, h("td", { class: "mono" }, s), isInv ? h("td", { class: "n" }, w) : null))))));
      if (isInv && (cfg.phase_out || []).length) table.appendChild(h("p", { class: "help" }, `Being sold because they dropped out: ${cfg.phase_out.join(", ")}.`));
    }
    let seq = 0;
    async function pick() {
      const my = ++seq;
      status.textContent = "Checking today's market data…";
      const q = new URLSearchParams({ mode: kind, market });
      if (cfg.auto.count) q.set("count", String(cfg.auto.count));
      if (isInv) q.set("reserve", String(cfg.cash_reserve_pct ?? 0.05));
      if (bookId) q.set("book_id", bookId);
      try {
        const r = await api.get(`auto-pick?${q}`);
        if (my !== seq) return;
        lastPick = r;
        if (cfg[key] !== "auto") return;
        if (r.available) {
          if (isInv) setFromPick(r); else cfg.symbols = [...new Set(r.symbols)];
          const why = r.explanation.join(". ");
          status.textContent = `${why.charAt(0).toUpperCase()}${why.slice(1)}.`;
        } else {
          if (isInv) { cfg.assets = []; cfg.phase_out = []; } else cfg.symbols = [];
          status.textContent = "No usable market data for this market yet. The app picks automatically as soon as prices arrive; until then nothing is bought.";
        }
      } catch (e) {
        if (my === seq) status.textContent = "Could not check market data right now; the app will pick when you save.";
        if (isInv) cfg.assets = []; else cfg.symbols = [];
      }
      drawTable(); changed();
    }
    function redraw() {
      const a = cfg[key] === "auto";
      autoPanel.hidden = !a; customPanel.hidden = a;
      if (a) drawTable();
      else if (customPanel.redraw) customPanel.redraw();
    }
    redraw();
    const empty = isInv ? !cfg.assets.length : !cfg.symbols.length;
    if (cfg[key] === "auto" && empty) pick();
    else if (cfg[key] === "auto") status.textContent = "These are the current automatic picks. Press Re-pick now to check today's market.";
    return h("fieldset", { class: "assets" }, h("legend", null, isInv ? "What to buy" : "What to trade"), seg, autoPanel, customPanel);
  }

  // ---- trading: symbols
  function symbolsEditor() {
    const list = h("ul", { class: "sym-list" });
    const box = h("div", { class: "assets-custom" }, list,
      searchBox((sym) => { if (!cfg.symbols.includes(sym)) { cfg.symbols.push(sym); draw(); changed(); } }, "Add a symbol", (sym) => cfg.symbols.includes(sym)),
      errSlot("symbols"));
    function draw() {
      clear(list);
      cfg.symbols.forEach((sym, i) => list.appendChild(h("li", null, h("span", { class: "mono" }, sym),
        h("button", { type: "button", class: "btn btn-ghost btn-sm", "aria-label": `Remove ${sym}`, onclick: () => { cfg.symbols.splice(i, 1); draw(); changed(); } }, "Remove"))));
      if (!cfg.symbols.length) list.appendChild(h("li", { class: "muted" }, "No symbols. Add at least one."));
    }
    box.redraw = draw;
    draw();
    return box;
  }

  // ---- plain-English hints with worked examples (recomputed as values change)
  const C = isNum(capital) && capital > 0 ? capital : (market === "in" ? 500000 : 4000);
  const M = (v) => money(v, cur, Math.abs(v) < 100 ? 2 : 0);
  const H = {
    risk_per_trade_pct: () => `On ${M(C)}, a stopped-out trade loses about ${M(C * (cfg.risk_per_trade_pct || 0))} plus fees.`,
    max_position_pct: () => `One trade can be worth up to ${M(C * (cfg.max_position_pct || 0))} of ${M(C)}.`,
    max_exposure_pct: () => `All open trades together up to ${M(C * (cfg.max_exposure_pct || 0))}; the rest stays cash.`,
    max_daily_loss_pct: () => `After losing ${M(C * (cfg.max_daily_loss_pct || 0))} in a day, no new trades until 00:00 UTC; exits keep running.`,
    max_open_positions: () => `At most ${cfg.max_open_positions || "?"} trades open at the same time.`,
    timeframe: () => ({ "15m": "Looks for a chance every 15 minutes (96 times a day for crypto). More trades, more fees.", "1h": "Looks for a chance once an hour.",
      "4h": "Looks every 4 hours. Fewer, slower trades.", "1d": "Looks once a day. Fewest trades." })[cfg.timeframe] || "",
    "exits.stop_atr_mult": () => `If BTC usually moves about $420 an hour, ${num(cfg.exits.stop_atr_mult, 1)}× puts the stop-loss about $${num(420 * (cfg.exits.stop_atr_mult || 0), 0)} below the buying price.`,
    "exits.target_r": () => `If the stop risks ${M(C * (cfg.risk_per_trade_pct || 0))}, the target aims for about ${M(C * (cfg.risk_per_trade_pct || 0) * (cfg.exits.target_r || 0))}.`,
    "exits.max_hold_hours": () => `A trade still open after ${num(cfg.exits.max_hold_hours, 0)} hours is closed at the market price.`,
    min_reward_cost_ratio: () => `${num(cfg.min_reward_cost_ratio, 1)}×: if fees and slippage cost $8 for the round trip, the target must offer at least $${num(8 * (cfg.min_reward_cost_ratio || 0), 0)}.`,
    max_order_notional: () => (mode === "investing" ? `Purchases above ${M(cfg.max_order_notional || 0)} are split into several orders.` : `No single purchase is larger than ${M(cfg.max_order_notional || 0)}, whatever the other limits allow.`),
    cash_reserve_pct: () => `${M(C * (cfg.cash_reserve_pct || 0))} of ${M(C)} always stays as cash.`,
    "rebalance.drift_threshold": () => { const t = (cfg.rebalance.drift_threshold || 0) * 100; return `${num(t, 1, 0)} points: a 60% target is rebalanced below ${num(60 - t, 1, 0)}% or above ${num(60 + t, 1, 0)}%.`; },
    satellite_pct: () => `Up to ${M(C * (cfg.satellite_pct || 0))} of ${M(C)} may hold researched names outside your target list.`,
    satellite_stop_pct: () => `A satellite bought for ${M(C * 0.05)} is sold if it falls to about ${M(C * 0.05 * (1 - (cfg.satellite_stop_pct || 0)))}.`,
    satellite_max_hold_days: () => `A satellite still held after ${num(cfg.satellite_max_hold_days, 0)} days is sold, win or lose.`,
    "rebalance.min_trade": () => `Rebalance trades smaller than ${M(cfg.rebalance.min_trade || 0)} are skipped; they would mostly pay fees.`,
    "contribution.amount": () => (cfg.contribution.amount > 0 ? `${M(cfg.contribution.amount)} of new paper money each time. It counts as money you added, never as profit.` : "0 = no recurring contribution. Added money never counts as profit."),
  };
  const hint = (path) => (H[path] ? () => H[path]() : undefined);

  // ---- presets
  let presetName = "custom";
  function presetBar() {
    const P = PRESETS[mode];
    const group = "preset-" + mode + "-" + market;
    return h("fieldset", { class: "choices presets" }, h("legend", null, "How careful should it be?"),
      [...Object.keys(P), "custom"].map((name) => {
        const id = nextId("pr");
        return h("label", { class: "choice", for: id },
          h("input", { id, type: "radio", name: group, value: name, checked: presetName === name,
            onchange: () => { if (name !== "custom") applyPreset(name); else presetName = "custom"; } }),
          h("span", { class: "choice-t" }, name === "custom" ? "Custom" : P[name].label),
          h("span", { class: "choice-d" }, name === "custom" ? "Keep the values below and change them yourself." : P[name].desc));
      }));
  }
  function applyPreset(name, focusIt = true) {
    const vals = PRESETS[mode][name].values;
    for (const [k, v] of Object.entries(vals)) {
      if (v && typeof v === "object" && !Array.isArray(v)) cfg[k] = { ...cfg[k], ...clone(v) };
      else cfg[k] = v;
    }
    for (const k of ["max_position_pct", "max_exposure_pct", "max_daily_loss_pct", "max_order_notional"]) {
      if (isNum(ceilings[k]) && isNum(cfg[k])) cfg[k] = Math.min(cfg[k], ceilings[k]);
    }
    if (mode === "trading" && cfg.max_position_pct > cfg.max_exposure_pct) cfg.max_position_pct = cfg.max_exposure_pct;
    presetName = name;
    build();
    const focus = el.querySelector(`.presets input[value="${name}"]`);
    if (focus && focusIt) focus.focus();
  }

  // A value typed by hand turns the preset choice into "Custom".
  el.addEventListener("input", (e) => {
    if (!presets || (e.target.name || "").startsWith("preset-")) return;
    if (presetName !== "custom") {
      presetName = "custom";
      const c = el.querySelector('.presets input[value="custom"]');
      if (c) c.checked = true;
    }
  });

  function limitsBox() {
    const ol = (store.limits && store.limits.hard && store.limits.hard.order_limits) || {};
    const mo = ol.min_order || {};
    const minTxt = `$${num(mo.crypto ?? 0.5, 2, 2)} crypto, $${num(mo.us ?? 1, 2, 0)} US stocks, ${mo.in ? "₹" + num(mo.in, 0) : "1 share"} NSE`;
    const autoTxt = `Each order is at most ${pct(ol.trading_max_order_pct ?? 0.25, 0)} of a trading portfolio (${pct(ol.investing_max_order_pct ?? 0.5, 0)} for investing); ` +
      `the smallest order is the market minimum (${minTxt}); the smallest rebalance trade is 1% of the portfolio.`;
    const group = nextId("lm");
    const seg = h("div", { class: "segmented", role: "radiogroup", "aria-label": "Order size limits" },
      [["auto", "Automatic (scales with your money)"], ["custom", "Choose my own"]].map(([v, label]) => {
        const id = nextId("lmo");
        return h("label", { for: id, class: "seg" }, h("input", { id, type: "radio", name: group, value: v, checked: cfg.limits_mode === v,
          onchange: () => { cfg.limits_mode = v; changed(); } }), h("span", null, label));
      }));
    const auto = h("p", { class: "help" }, autoTxt);
    const custom = h("div", { class: "grid-2" },
      field("max_order_notional", "Largest single order", "money", { min: 1, ceil: "max_order_notional", help: hint("max_order_notional") }),
      mode === "investing" ? field("rebalance.min_trade", "Smallest rebalance trade", "money", { min: 0, help: hint("rebalance.min_trade") }) : null);
    internal.push(() => { const a = cfg.limits_mode !== "custom"; auto.hidden = !a; custom.hidden = a; });
    return h("fieldset", { class: "sched" }, h("legend", null, "Order size limits"), seg, auto, custom);
  }

  function build() {
    clear(el);
    fieldErrors.clear();
    internal = [];
    if (presets) el.append(presetBar());
    if (mode === "investing") {
      const rebal = h("fieldset", { class: "sched" }, h("legend", null, term("Keeping the mix balanced", "rebalance")),
        field("rebalance.method", "When to rebalance", "select", { options: [["threshold", "When the mix is off by a set amount"], ["calendar", "On fixed dates"], ["both", "Either of the two"], ["none", "Never"]],
          help: "Rebalancing buys or sells a little to bring each investment back to its target share." }),
        field("rebalance.drift_threshold", term("How far off before rebalancing", "drift"), "pct", { min: 0.1, max: 50, help: hint("rebalance.drift_threshold") }),
        field("rebalance.calendar", "Fixed dates", "select", { options: [["monthly", "Monthly"], ["quarterly", "Quarterly"]], help: "How often the calendar rebalance runs." }),
        field("rebalance.allow_sells", "Allow selling when rebalancing", "bool", { help: "Off: rebalance only by sending new cash to the assets that are below target." }));
      internal.push(() => {
        const m = cfg.rebalance.method;
        rebal.querySelector('[data-path="rebalance.drift_threshold"]').hidden = !(m === "threshold" || m === "both");
        rebal.querySelector('[data-path="rebalance.calendar"]').hidden = !(m === "calendar" || m === "both");
      });
      el.append(
        autoBlock("investing"),
        scheduleFields("purchase", term("When to buy (invests spare cash)", "scheduled_purchase")),
        h("div", { class: "grid-2" },
          field("cash_reserve_pct", term("Cash cushion to keep", "cash_reserve"), "pct", { min: 0, max: 90, help: hint("cash_reserve_pct") }),
          field("start_immediately", "Invest the starting money right away", "bool", { help: "Off: the money waits as cash until the first scheduled purchase." })),
        h("details", { class: "advanced" }, h("summary", null, "Advanced settings (the defaults are fine)"),
          h("fieldset", { class: "sched" }, h("legend", null, term("Regular top-up of paper money", "contribution")),
            field("contribution.amount", "Amount", "money", { min: 0, help: hint("contribution.amount") }),
            scheduleFields("contribution.schedule", "Top-up schedule")),
          rebal,
          limitsBox(),
          h("fieldset", { class: "sched" }, h("legend", null, term("Researched extras", "satellite")),
            h("p", { class: "help" }, "Investments your Grok Bot researched can be bought with a small slice of the portfolio. Rebalancing never sells them; each has its own stop-loss and time limit."),
            h("div", { class: "grid-2" },
              field("satellite_pct", "Share allowed for extras", "pct", { min: 0, max: 50, help: hint("satellite_pct") }),
              field("satellite_stop_pct", "Stop-loss for each extra", "pct", { min: 1, max: 99, help: hint("satellite_stop_pct") }),
              field("satellite_max_hold_days", "Longest time to hold one", "int", { min: 7, max: 3650, unit: "days", help: hint("satellite_max_hold_days") }))),
          h("div", { class: "grid-2" },
            field("ai_review", "AI review of purchases", "select", { options: [["advisory", "On: may delay or shrink a purchase, never enlarge it"], ["off", "Off: your rule runs exactly as set"]],
              help: "The AI reviewer reads recent news before a purchase. It can only make the purchase smaller or later." }))));
    } else {
      el.append(
        autoBlock("trading"),
        h("div", { class: "grid-2" },
          field("timeframe", "How often to look for trades", "select", { options: [["15m", "Every 15 minutes"], ["1h", "Every hour"], ["4h", "Every 4 hours"], ["1d", "Once a day"]], help: hint("timeframe") }),
          field("risk_per_trade_pct", term("Most to lose on one trade", "risk_per_trade"), "pct", { min: 0.01, max: 5, help: hint("risk_per_trade_pct") }),
          field("max_daily_loss_pct", term("Stop buying for the day after losing", "daily_loss"), "pct", { min: 0.1, max: 99, ceil: "max_daily_loss_pct", help: hint("max_daily_loss_pct") })),
        h("details", { class: "advanced" }, h("summary", null, "Advanced settings (the defaults are fine)"),
          h("div", { class: "grid-2" },
            field("max_open_positions", "Most trades open at once", "int", { min: 1, max: 20, help: hint("max_open_positions") }),
            field("max_position_pct", "Biggest single trade", "pct", { min: 0.1, max: 100, ceil: "max_position_pct", help: hint("max_position_pct") }),
            field("max_exposure_pct", "Most money in trades at once", "pct", { min: 0.1, max: 100, ceil: "max_exposure_pct", help: hint("max_exposure_pct") })),
          limitsBox(),
          h("fieldset", { class: "sched" }, h("legend", null, shortsAllowed(market) ? "When a trade is closed" : "When a trade is sold"),
            h("div", { class: "grid-2" },
              field("exits.stop_atr_mult", term("Stop-loss distance", "atr"), "num", { min: 0.3, max: 10, step: "0.1", unit: "× the usual price swing (ATR)", help: hint("exits.stop_atr_mult") }),
              field("exits.target_r", term("Take-profit distance", "r_multiple"), "num", { min: 0.3, max: 10, step: "0.1", unit: "× the stop-loss distance", help: hint("exits.target_r") }),
              field("exits.max_hold_hours", term("Longest time to hold", "time_exit"), "num", { min: 1, max: 1440, unit: "hours", help: hint("exits.max_hold_hours") }))),
          h("div", { class: "grid-2" },
            field("min_reward_cost_ratio", "Possible gain must beat the fees by", "num", { min: 0, max: 20, step: "0.5", unit: "× the fees", help: hint("min_reward_cost_ratio") }),
            field("use_forecast", "Price forecast", "select", { options: [["auto", "Auto: only where it tested well"], ["off", "Off"]], help: "Auto lets the app use the Kronos price forecast only for symbols where it tested well." }),
            market === "in" ? null : field("short_selling", term("Selling short", "short_selling"), "select", {
              options: [["auto", "Auto: when this market allows it"], ["off", "Off: never in this portfolio"]], help: shortHelp(market) })),
          h("fieldset", { class: "sched" }, h("legend", null, "Price patterns the app looks for"),
            Object.entries(SETUPS).map(([k, label]) => {
              const id = nextId("s");
              return h("div", { class: "field field-bool" }, h("label", { for: id }, label),
                h("div", { class: "field-in" }, h("input", { id, type: "checkbox", checked: cfg.setups.includes(k), onchange: (e) => {
                  cfg.setups = e.target.checked ? [...new Set([...cfg.setups, k])] : cfg.setups.filter((x) => x !== k);
                  changed();
                } })));
            }), errSlot("setups"))));
    }
    internal.push(validate);
    requestAnimationFrame(changed);
  }

  function validate() {
    const errs = {};
    const add = (p, m) => { (errs[p] = errs[p] || []).push(m); };
    const c = ceilings;
    if (mode === "investing") {
      if (!cfg.assets.length && cfg.allocation !== "auto") add("assets", "Add at least one asset.");
      const sum = cfg.assets.reduce((a, x) => a + (x.weight || 0), 0);
      if (cfg.assets.length && Math.abs(sum - 1) > 1e-6) add("assets", `Weights add up to ${num(sum * 100, 2, 0)}%; they must add up to 100%.`);
      if (cfg.assets.some((a) => !(a.weight > 0))) add("assets", "Every asset needs a weight above 0%.");
      const maxW = Math.max(0, ...cfg.assets.map((a) => a.weight || 0)) * (1 - (cfg.cash_reserve_pct || 0));
      if (isNum(c.max_asset_weight) && maxW > c.max_asset_weight + 1e-12) add("assets", `The largest one would be ${pct(maxW, 1)} of the portfolio; the safety limit is ${pct(c.max_asset_weight, 0)}.`);
      if (!isNum(cfg.cash_reserve_pct) || cfg.cash_reserve_pct < 0 || cfg.cash_reserve_pct > 0.9) add("cash_reserve_pct", "Between 0% and 90%.");
      if (!isNum(cfg.contribution.amount) || cfg.contribution.amount < 0) add("contribution.amount", "0 or more.");
      for (const sp of ["purchase", "contribution.schedule"]) {
        const sc = get(cfg, sp);
        if (!(sc.hour >= 0 && sc.hour <= 23)) add(sp + ".hour", "0–23.");
        if (!(sc.day_of_month >= 1 && sc.day_of_month <= 28)) add(sp + ".day_of_month", "1–28.");
      }
      if (!(cfg.rebalance.drift_threshold > 0 && cfg.rebalance.drift_threshold <= 0.5)) add("rebalance.drift_threshold", "Above 0% and at most 50%.");
      if (cfg.limits_mode === "custom" && (!isNum(cfg.rebalance.min_trade) || cfg.rebalance.min_trade < 0)) add("rebalance.min_trade", "0 or more.");
    } else {
      if (!cfg.symbols.length && cfg.symbols_mode !== "auto") add("symbols", "Add at least one symbol.");
      if (!cfg.setups.length) add("setups", "Pick at least one price pattern.");
      const rng = (p, lo, hi, msg) => { const v = get(cfg, p); if (!isNum(v) || v <= lo || v > hi) add(p, msg); };
      rng("risk_per_trade_pct", 0, 0.05, "Above 0% and at most 5%.");
      rng("max_position_pct", 0, 1, "Above 0% and at most 100%.");
      rng("max_exposure_pct", 0, 1, "Above 0% and at most 100%.");
      rng("max_daily_loss_pct", 0, 0.99, "Above 0% and below 100%.");
      rng("exits.stop_atr_mult", 0.2, 10, "Above 0.2 and at most 10.");
      rng("exits.target_r", 0.2, 10, "Above 0.2 and at most 10.");
      rng("exits.max_hold_hours", 0, 1440, "Above 0 and at most 1440 hours.");
      if (!isNum(cfg.min_reward_cost_ratio) || cfg.min_reward_cost_ratio < 0 || cfg.min_reward_cost_ratio > 20) add("min_reward_cost_ratio", "From 0 to 20.");
      if (!(Number.isInteger(cfg.max_open_positions) && cfg.max_open_positions >= 1 && cfg.max_open_positions <= 20)) add("max_open_positions", "A whole number from 1 to 20.");
      if (cfg.max_position_pct > cfg.max_exposure_pct) add("max_position_pct", "Cannot be more than the most money in trades at once.");
      for (const k of ["max_position_pct", "max_exposure_pct", "max_daily_loss_pct"]) {
        if (isNum(c[k]) && cfg[k] > c[k] + 1e-12) add(k, `Above the safety limit of ${pct(c[k], 2)}.`);
      }
    }
    if (mode === "investing") {
      if (!(cfg.satellite_pct >= 0 && cfg.satellite_pct <= 0.5)) add("satellite_pct", "From 0% to 50%.");
      if (!(cfg.satellite_stop_pct > 0 && cfg.satellite_stop_pct < 1)) add("satellite_stop_pct", "Above 0% and below 100%.");
      if (!(Number.isInteger(cfg.satellite_max_hold_days) && cfg.satellite_max_hold_days >= 7 && cfg.satellite_max_hold_days <= 3650)) add("satellite_max_hold_days", "A whole number of days from 7 to 3650.");
    }
    if (cfg.limits_mode !== "custom") { /* auto: the engine sizes orders from the book's equity */ }
    else if (!(cfg.max_order_notional > 0)) add("max_order_notional", "Above 0.");
    else if (isNum(c.max_order_notional) && cfg.max_order_notional > c.max_order_notional + 1e-9) add("max_order_notional", `Above the safety limit of ${money(c.max_order_notional, cur, 0)}.`);
    for (const [p, e] of fieldErrors) e.textContent = (errs[p] || []).join(" ");
    for (const f of el.querySelectorAll(".field")) f.classList.toggle("has-err", !!errs[f.dataset.path]);
    return Object.values(errs).flat();
  }
  if (presets && initialPreset && PRESETS[mode][initialPreset]) applyPreset(initialPreset, false);
  else build();

  function read() {
    const errors = validate();
    for (const d of el.querySelectorAll("details.advanced")) if (d.querySelector(".has-err")) d.open = true;
    return { config: clone(cfg), errors };
  }
  return { el, read, onChange: (f) => external.push(f) };
}

// ------------------------------------------------------------------ diff
function flatten(o, prefix = "", out = {}) {
  for (const [k, v] of Object.entries(o || {})) {
    const p = prefix ? prefix + "." + k : k;
    if (k === "assets" && Array.isArray(v)) out[p] = v.map((a) => `${a.symbol} ${num(a.weight * 100, 2, 0)}%`).join(", ");
    else if (Array.isArray(v)) out[p] = v.join(", ");
    else if (v && typeof v === "object") flatten(v, p, out);
    else out[p] = v;
  }
  return out;
}

const PCT_KEYS = /(_pct|drift_threshold)$/;

function showVal(path, v, cur) {
  if (path === "short_selling") return v === "off" ? "Off" : "Auto";
  if (v === undefined || v === null || v === "") return "—";
  if (path === "allocation" || path === "symbols_mode" || path === "limits_mode") return v === "auto" ? "Automatic" : "My own choice";
  if (typeof v === "number" && PCT_KEYS.test(path)) return pct(v, 2);
  if (typeof v === "number" && /(notional|amount|min_trade)$/.test(path)) return money(v, cur);
  if (path.endsWith("weekday") && typeof v === "number") return WEEKDAYS[v];
  if (typeof v === "boolean") return v ? "yes" : "no";
  return String(v);
}

export function diffConfig(oldCfg, newCfg) {
  const a = flatten(oldCfg), b = flatten(newCfg);
  // "auto" is not stored (the pre-short image must still read the config), so a missing value means Auto.
  for (const x of [a, b]) if (x.short_selling === undefined && (a.short_selling !== undefined || b.short_selling !== undefined)) x.short_selling = "auto";
  return [...new Set([...Object.keys(a), ...Object.keys(b)])].filter((k) => k !== "kind" && JSON.stringify(a[k]) !== JSON.stringify(b[k]))
    .map((k) => ({ path: k, old: a[k], new: b[k] }));
}

/** The market's hard short-selling block from config/market_limits.yaml, or undefined. */
const marketShort = (market) => (((store.limits && store.limits.hard && store.limits.hard.markets) || {})[market] || {}).short;
const shortsAllowed = (market) => Boolean((marketShort(market) || {}).enabled);

/** Help for the "Selling short" setting: says plainly when the market has short selling switched off. */
function shortHelp(market) {
  const s = marketShort(market);
  const name = market === "us" ? "US stocks" : "Crypto";
  if (!s || !s.enabled) {
    return `Not in use. Selling short is switched off for all ${name} portfolios, because on past prices it lost money after fees and borrowing. `
      + "Your choice here only matters if the market is switched on later in config/market_limits.yaml.";
  }
  return `Paper only. In a downtrend the app sells first and buys back later. It gains if the price falls and loses if it rises. `
    + `Borrowing costs ${num((s.borrow_bps_per_year || 0) / 100, 1)}% a year while a short sale is open, and all short sales together stay under ${pct(s.max_short_exposure_pct || 0, 0)} of the portfolio.`;
}

const FIELD_LABELS = { short_selling: "Selling short", allocation: "Who picks what to buy", symbols_mode: "Who picks what to trade", "auto.count": "Number of automatic picks",
  "auto.refresh": "Re-check the automatic picks", phase_out: "Being sold (dropped out)", assets: "What it buys, and how much of each", symbols: "What it trades" };
const CEIL_OF = { max_position_pct: "max_position_pct", max_exposure_pct: "max_exposure_pct", max_daily_loss_pct: "max_daily_loss_pct", max_order_notional: "max_order_notional" };

// ------------------------------------------------------------------ edit settings modal
export async function openEditSettings(bookId) {
  const m = openModal(`Change settings: ${bookName(bookId)}`, { wide: true });
  m.setBody(h("p", { class: "muted" }, "Loading current settings…"));
  let book;
  try { book = await api.get("books/" + bookId); } catch (e) { m.setBody(errorBox(e.errors, () => openEditSettings(bookId))); return; }
  if (!book.config) { m.setBody(errorBox(["This portfolio has no settings yet; the setup may still be applying."])); return; }
  const ceilings = book.ceilings || {};
  const form = configForm({ mode: book.mode, market: book.market, config: book.config, ceilings, capital: book.equity, bookId: book.id });
  const errs = h("div", { class: "form-errs", "aria-live": "assertive" });
  const note = h("input", { id: "cfg-note", type: "text", maxlength: "300", placeholder: "e.g. buying monthly instead of weekly" });
  const editView = h("form", { class: "modal-form", onsubmit: (e) => { e.preventDefault(); review(); } },
    h("p", { class: "help" }, `Changes apply from the next decision; trades that are already open keep their stop-loss and take-profit. You will see a summary before anything is saved.`),
    form.el,
    h("div", { class: "field" }, h("label", { for: "cfg-note" }, "Note to yourself (optional)"), note),
    errs,
    h("div", { class: "modal-actions" },
      h("button", { type: "button", class: "btn", onclick: closeModal }, "Cancel"),
      h("button", { type: "submit", class: "btn btn-primary" }, "Review changes")));
  m.setBody(editView);

  function review() {
    const { config, errors } = form.read();
    clear(errs);
    if (errors.length) { errs.appendChild(errorBox(errors)); return; }
    const diff = diffConfig(book.config, config);
    if (!diff.length) { errs.appendChild(h("p", { class: "note" }, "Nothing changed yet.")); return; }
    const out = h("div", { class: "form-errs", "aria-live": "assertive" });
    const save = h("button", { type: "button", class: "btn btn-primary", onclick: async () => {
      save.disabled = true;
      clear(out);
      try {
        const r = await api.post(`books/${bookId}/config`, { config, note: note.value.trim() || null });
        closeModal();
        toast(`Settings saved.`);
        store.refresh();
      } catch (e) {
        out.appendChild(errorBox(e.errors));
        save.disabled = false;
      }
    } }, "Save changes");
    m.setBody(h("div", null,
      h("p", null, `${diff.length} setting${diff.length > 1 ? "s" : ""} will change for ${bookName(bookId)}:`),
      h("div", { class: "tbl-wrap" }, h("table", { class: "tbl" },
        h("thead", null, h("tr", null, ["Setting", "Now", "New", "Safety limit"].map((t, i) => h("th", { scope: "col", class: i ? "n" : null }, t)))),
        h("tbody", null, diff.map((d) => {
          const ck = CEIL_OF[d.path] || (d.path === "assets" ? "max_asset_weight" : null);
          const cv = ck ? ceilings[ck] : null;
          return h("tr", null, h("th", { scope: "row" }, FIELD_LABELS[d.path] || (d.path === "limits_mode" ? "Order size limits" : humanize(d.path.replace(/\./g, " › ")))),
            h("td", { class: "n" }, showVal(d.path, d.old, book.currency)),
            h("td", { class: "n strong" }, showVal(d.path, d.new, book.currency)),
            h("td", { class: "n muted" }, isNum(cv) ? (ck.endsWith("_pct") || ck === "max_asset_weight" ? pct(cv, 2) : money(cv, book.currency, 0)) : "—"));
        })))),
      out,
      h("div", { class: "modal-actions" },
        h("button", { type: "button", class: "btn", onclick: () => m.setBody(editView) }, "Back to editing"),
        save)));
    save.focus();
  }
}

// ------------------------------------------------------------------ pause / resume / control
export async function openPause(book) {
  const trading = book.mode === "trading";
  const m = openModal(`Pause ${bookName(book.id)}`);
  let flatten = false;
  const effects = h("div", { "aria-live": "polite" });
  const out = h("div", { class: "form-errs" });
  const nPos = (book.positions || []).length;
  const confirm = h("button", { type: "button", class: "btn btn-primary" }, "Pause");
  const cb = trading && nPos ? h("input", { id: "flat", type: "checkbox", onchange: (e) => { flatten = e.target.checked; load(); } }) : null;
  m.setBody(h("div", null,
    h("p", null, "Pausing stops new decisions for this portfolio only. Here is what happens:"),
    effects,
    cb ? h("div", { class: "flatten-box" },
      h("div", { class: "field field-bool" }, h("label", { for: "flat" }, `Also sell everything it holds (${nPos} holding${nPos > 1 ? "s" : ""})`), h("div", { class: "field-in" }, cb)),
      h("p", { class: "help" }, "This creates orders. It sends paper sell orders that can only sell what is held, never buy. They go through at the next usable price, which may be worse than the last one shown.")) : null,
    out,
    h("div", { class: "modal-actions" }, h("button", { type: "button", class: "btn", onclick: closeModal }, "Cancel"), confirm)));
  confirm.addEventListener("click", async () => {
    confirm.disabled = true;
    try {
      await api.post(`books/${book.id}/control`, { action: "pause", flatten });
      closeModal();
      toast(flatten ? "Pause and sell requested. It takes effect within a few seconds." : "Pause requested. It takes effect within a few seconds.");
      store.refresh();
    } catch (e) { clear(out).appendChild(errorBox(e.errors)); confirm.disabled = false; }
  });
  async function load() {
    clear(effects).appendChild(h("p", { class: "muted" }, "Checking what a pause would do…"));
    confirm.disabled = true;
    try {
      const p = await api.get(`books/${book.id}/pause-preview?flatten=${flatten}`);
      // Element.append() would turn a null into the text "null", so drop the absent parts first.
      clear(effects).append(...[
        h("ul", { class: "effects" }, p.effects.map((t) => h("li", null, t))),
        p.cancel_orders.length ? h("p", { class: "small" }, "Cancelled: ", p.cancel_orders.map((o) => `${o.side} ${o.symbol} (${o.purpose})`).join(", ")) : null,
        flatten && p.positions.length ? h("p", { class: "small" }, "Closed: ", p.positions.map((x) => `${x.symbol} ${num(x.qty, 6, 0)}`).join(", ")) : null,
      ].filter(Boolean));
      confirm.textContent = flatten ? `Pause and sell ${p.positions.length} holding${p.positions.length === 1 ? "" : "s"}` : "Pause and keep what it holds";
      if (!nPos) confirm.textContent = "Pause";
      confirm.disabled = false;
    } catch (e) { clear(effects).appendChild(errorBox(e.errors, load)); }
  }
  load();
}

const CONTROL_TEXT = {
  resume: ["Resume", "Decisions, scheduled purchases and contributions start again at their next scheduled time. Nothing is bought immediately."],
  enable: ["Switch on", "The portfolio starts taking decisions again at its next scheduled time."],
  disable: ["Switch off", "The portfolio stops taking decisions until you switch it on. What it holds is kept and keeps being valued."],
  reset_halt: ["Clear the stop", "The portfolio stopped itself because a safety check tripped. Clearing the stop lets it take new decisions at its next scheduled time; the check that caused it still runs."],
};

export function openControl(book, action) {
  const [verb, text] = CONTROL_TEXT[action];
  const m = openModal(`${verb}: ${bookName(book.id)}`);
  const out = h("div", { class: "form-errs" });
  const btn = h("button", { type: "button", class: "btn btn-primary", onclick: async () => {
    btn.disabled = true;
    try {
      await api.post(`books/${book.id}/control`, { action, flatten: false });
      closeModal();
      toast(`${verb} requested. It takes effect within a few seconds.`);
      store.refresh();
    } catch (e) { clear(out).appendChild(errorBox(e.errors)); btn.disabled = false; }
  } }, verb);
  m.setBody(h("div", null, h("p", null, text), book.halted ? h("p", { class: "alert alert-warn" }, "Why it stopped: ", book.halted) : null, out,
    h("div", { class: "modal-actions" }, h("button", { type: "button", class: "btn", onclick: closeModal }, "Cancel"), btn)));
  btn.focus();
}

// ------------------------------------------------------------------ sell all / reset / remove (paper)
const simTag = () => h("span", { class: "tag tag-paper" }, "SIMULATED MONEY");
const plural = (n, w) => `${n} ${w}${n === 1 ? "" : "s"}`;

function sendErr(e) {
  return e && e.network ? ["Cannot reach the app. Nothing was changed."] : (e && e.errors) || ["The request did not go through. Try again."];
}

/** Sell all: the existing pause (or disable) control with flatten, so the desk does not buy straight back. */
export async function openSellAll(book) {
  const n = (book.positions || []).length;
  const action = book.status === "disabled" ? "disable" : "pause";
  const m = openModal(`Sell all: ${bookName(book.id)}`);
  const effects = h("div", { "aria-live": "polite" }, h("p", { class: "muted" }, "Checking what would be sold…"));
  const out = h("div", { class: "form-errs", "aria-live": "assertive" });
  const cancel = h("button", { type: "button", class: "btn", onclick: closeModal }, "Cancel");
  const label = book.status === "active" ? `Sell ${plural(n, "holding")} and pause` : `Sell ${plural(n, "holding")}`;
  const go = h("button", { type: "button", class: "btn btn-danger", disabled: true }, label);
  go.addEventListener("click", async () => {
    go.disabled = cancel.disabled = true;
    clear(out);
    try {
      await api.post(`books/${book.id}/control`, { action, flatten: true });
      closeModal();
      toast("Sell all requested. It takes effect within a few seconds.");
      await store.refresh();
    } catch (e) { out.appendChild(errorBox(sendErr(e))); go.disabled = cancel.disabled = false; }
  });
  m.setBody(h("div", null,
    h("p", null, simTag()),
    h("p", null, `Sells everything this portfolio holds (${plural(n, "holding")}) and pauses it, so it does not buy again until you resume.`),
    effects,
    book.mode === "trading" ? h("p", null, "The Lab's holdings in this market are sold too.") : null,
    h("p", { class: "help" }, "Sales go through at the next usable price, which may be worse than the last one shown. If the market is closed, they wait until it opens."),
    out,
    h("div", { class: "modal-actions" }, cancel, go)));
  cancel.focus();
  liveCopies(book.id).then((c) => { if (c.length) effects.after(realNote()); });
  try {
    const p = await api.get(`books/${book.id}/pause-preview?flatten=true`);
    clear(effects).append(...[
      h("ul", { class: "effects" }, p.effects.map((x) => h("li", null, x))),
      p.positions.length ? h("p", { class: "small" }, "Sold: ", p.positions.map((x) => `${x.symbol} ${num(x.qty, 6, 0)}`).join(", ")) : null,
    ].filter(Boolean));
    go.disabled = false;
  } catch (e) { clear(effects).appendChild(errorBox(sendErr(e))); }
}

/** Real and paper money are separate: nothing done to a paper portfolio touches its real-money copy. */
function realNote() {
  return h("p", { class: "alert alert-info" }, h("strong", null, "Real money is not affected. "),
    "Its real-money copy keeps what it holds and is not stopped. To sell real money, use Sell all on the Real money page.");
}

/** Live copies (not Off) of a paper book, from the executor's read-only projection. Empty if it cannot be read. */
async function liveCopies(bookId) {
  try {
    const live = await api.get("live");
    return (live.books || []).filter((b) => b.source_book === bookId && b.stage !== "off");
  } catch (e) { return []; }
}

/** Reset (start again from the money put in) or Remove (take it off the dashboard). Both need a typed word. */
export async function openResetRemove(book, action) {
  const reset = action === "reset";
  const word = reset ? "RESET" : "REMOVE";
  const n = (book.positions || []).length;
  const name = bookName(book.id);
  const m = openModal(reset ? `Reset ${name}` : `Remove ${name}`);
  const out = h("div", { class: "form-errs", "aria-live": "assertive" });
  const liveNote = h("div");
  const input = h("input", { id: "rr-word", type: "text", class: "rr-word", autocomplete: "off", autocapitalize: "characters",
    spellcheck: "false", "aria-describedby": "rr-help" });
  const cancel = h("button", { type: "button", class: "btn", onclick: closeModal }, "Cancel");
  const go = h("button", { type: "button", class: "btn btn-danger", disabled: true }, reset ? "Reset portfolio" : "Remove portfolio");
  input.addEventListener("input", () => { go.disabled = input.value.trim() !== word; });
  go.addEventListener("click", async () => {
    if (input.value.trim() !== word) { clear(out).appendChild(errorBox([`Type ${word} exactly.`])); return; }
    go.disabled = cancel.disabled = input.disabled = true;
    clear(out);
    try {
      await api.post(`books/${book.id}/control`, { action, flatten: false, confirm: word });
      closeModal();
      toast(reset ? "Reset requested. It takes effect within a few seconds." : "Removal requested. It takes effect within a few seconds.");
      await store.refresh();
      focusHeading();
    } catch (e) {
      out.appendChild(errorBox(sendErr(e)));
      go.disabled = input.value.trim() !== word;
      cancel.disabled = input.disabled = false;
    }
  });
  const statusLine = book.status === "active" ? "It stays switched on and starts buying again at its next scheduled time."
    : book.status === "paused" ? "It stays paused." : "It stays switched off.";
  const held = (rest) => `Its ${plural(n, "holding")} ${n === 1 ? "is" : "are"} dropped without being sold${rest}`;
  const body = reset ? [
    h("p", null, "Starts this portfolio again from the money you put in."),
    h("ul", { class: "effects" },
      h("li", null, `Cash goes back to ${money(Math.max(0, book.net_contributed), book.currency)}: everything you put in, minus what you took out.`),
      h("li", null, n ? held(". Open orders and stop-losses are cancelled.") : "Open orders and stop-losses are cancelled."),
      h("li", null, "Its trades, results and charts are cleared for every month. The monthly goal counts it from zero from now."),
      book.mode === "trading" ? h("li", null, "The Lab's holdings in this market are dropped too, and its money comes back to this portfolio.") : null,
      h("li", null, "Settings are kept."),
      h("li", null, statusLine)),
  ] : [
    h("p", null, "Takes this portfolio off the dashboard."),
    h("ul", { class: "effects" },
      h("li", null, `${n ? held(", and its") : "Its"} paper money (${money(book.equity, book.currency)} at current prices) leaves your totals. To keep the cash, move it to another portfolio first.`),
      h("li", null, "Its trades, results and charts leave every total and the monthly goal, for every month."),
      book.mode === "trading" ? h("li", null, "The Lab's holdings and money in this market go with it.") : null),
  ];
  m.setBody(h("div", null,
    h("p", null, simTag()),
    ...body,
    liveNote,
    h("p", { class: "help" }, reset ? "The old records are archived on the server, not deleted. The dashboard cannot undo a reset."
      : "You can add this portfolio again later; it starts empty. The old records are archived on the server, not deleted. The dashboard cannot undo this."),
    h("div", { class: "field" }, h("label", { for: "rr-word" }, `Type ${word} to confirm`), h("div", { class: "field-in" }, input)),
    h("p", { id: "rr-help", class: "sr-only" }, `The button stays disabled until you type ${word}.`),
    out,
    h("div", { class: "modal-actions" }, cancel, go)));
  cancel.focus();
  if ((await liveCopies(book.id)).length) {
    liveNote.appendChild(realNote());
  }
}

/** Sell all / Reset / Remove, or the state of a reset or removal already asked for. */
export function dangerGroup(book) {
  const rc = book.reset_control;
  const name = bookName(book.id);
  if (rc && rc.status === "pending") {
    return h("div", { class: "controls controls-danger", role: "status" },
      chip(rc.action === "reset" ? "Reset requested, applying…" : "Removal requested, applying…", "warn"));
  }
  const btn = (label, fn) => h("button", { type: "button", class: "btn", onclick: fn }, label);
  return h("div", { class: "controls-danger-wrap" },
    rc && rc.status === "rejected" ? h("p", { class: "alert alert-warn" },
      `${rc.action === "reset" ? "Reset" : "Removal"} was not applied: ${rc.reason || "refused by the app"}.`) : null,
    h("div", { class: "controls controls-danger", role: "group", "aria-label": `Sell, reset or remove ${name}` },
      (book.positions || []).length ? btn("Sell all…", () => openSellAll(book)) : null,
      btn("Reset…", () => openResetRemove(book, "reset")),
      btn("Remove portfolio…", () => openResetRemove(book, "remove"))));
}

// ------------------------------------------------------------------ capital
export function openMoney(book, kind) {
  const add = kind === "add";
  const key = uuid();
  const owed = !!(book.shorts && book.shorts.short_value > 0);
  const free = owed ? book.shorts.buying_power : book.cash;
  const m = openModal(`${add ? "Add paper money to" : "Take paper money out of"} ${bookName(book.id)}`);
  const out = h("div", { class: "form-errs" });
  const amt = h("input", { id: "amt", type: "number", min: "0.01", step: "any", inputmode: "decimal", required: true });
  const btn = h("button", { type: "submit", class: "btn btn-primary" }, add ? "Add money" : "Take money out");
  m.setBody(h("form", { class: "modal-form", onsubmit: async (e) => {
    e.preventDefault();
    const amount = Number(amt.value);
    clear(out);
    if (!(amount > 0)) { out.appendChild(errorBox(["Enter an amount above 0."])); return; }
    if (!add && amount > free + 1e-9) {
      out.appendChild(errorBox([owed ? `Only ${money(free, book.currency)} can be taken out; the rest is invested or owed back on short sales.`
        : `Only ${money(book.cash, book.currency)} is cash; the rest is invested.`]));
      return;
    }
    btn.disabled = true;
    try {
      const r = await api.post(`books/${book.id}/${add ? "contribute" : "remove-capital"}`, { amount, idempotency_key: key });
      closeModal();
      toast(r.duplicate ? "This request was already recorded." : `${add ? "Adding" : "Taking out"} ${money(amount, book.currency)}. It shows up within a few seconds.`);
      store.refresh();
    } catch (er) { out.appendChild(errorBox(er.errors)); btn.disabled = false; }
  } },
    h("p", null, add ? "Paper money only. It is recorded as money you put in, so it never counts as profit."
      : owed ? `Takes paper cash out of the portfolio. Cash you can take out now: ${money(free, book.currency)}. Money from short sales is owed back, so it cannot be taken out. Nothing is sold for this.`
        : `Takes paper cash out of the portfolio. Cash available now: ${money(book.cash, book.currency)}. Nothing is sold for this.`),
    h("div", { class: "field" }, h("label", { for: "amt" }, "Amount"), h("div", { class: "field-in" }, amt, h("span", { class: "unit" }, book.currency))),
    out,
    h("div", { class: "modal-actions" }, h("button", { type: "button", class: "btn", onclick: closeModal }, "Cancel"), btn)));
  amt.focus();
}

export function openTransfer(book) {
  const books = ((store.overview && store.overview.books) || []).filter((b) => b.id !== book.id);
  const m = openModal(`Move money from ${bookName(book.id)}`);
  if (!books.length) {
    m.setBody(h("p", null, "There is no other portfolio to move money to. Add another one first."),
      h("div", { class: "modal-actions" }, h("button", { type: "button", class: "btn", onclick: closeModal }, "Close")));
    return;
  }
  const key = uuid();
  const fx = store.overview && store.overview.fx;
  const owed = book.shorts && isNum(book.shorts.buying_power) && (book.shorts.short_value || 0) > 0;
  const free = owed ? book.shorts.buying_power : book.cash;
  const out = h("div", { class: "form-errs" });
  const est = h("p", { class: "note", "aria-live": "polite" });
  const sel = h("select", { id: "tgt", onchange: update }, books.map((b) => h("option", { value: b.id }, `${bookName(b.id)} (${b.currency})`)));
  const amt = h("input", { id: "tamt", type: "number", min: "0.01", step: "any", inputmode: "decimal", required: true, oninput: update });
  const btn = h("button", { type: "submit", class: "btn btn-primary" }, "Move money");
  function update() {
    const tgt = books.find((b) => b.id === sel.value);
    const a = Number(amt.value);
    est.textContent = "";
    est.className = "note";
    if (!tgt) return;
    if (tgt.currency !== book.currency) {
      est.className = "alert alert-warn";
      if (!fx) { est.textContent = `Currencies differ (${book.currency} → ${tgt.currency}) and no reference rate is stored yet; the ledger will reject the transfer until one is.`; return; }
      const conv = book.currency === "USD" ? a * fx.rate : a / fx.rate;
      est.textContent = `Currencies differ (${book.currency} → ${tgt.currency}). Converted at the latest reference rate (USDINR ${num(fx.rate, 4)} on ${fx.date}) minus a 0.25% conversion cost` +
        (a > 0 ? `: about ${money(conv * (1 - 0.0025), tgt.currency)} arrives.` : ".");
    } else if (a > 0) est.textContent = `${money(a, tgt.currency)} moves as cash. Neither portfolio counts it as profit or loss.`;
  }
  m.setBody(h("form", { class: "modal-form", onsubmit: async (e) => {
    e.preventDefault();
    const amount = Number(amt.value);
    clear(out);
    if (!(amount > 0)) { out.appendChild(errorBox(["Enter an amount above 0."])); return; }
    if (amount > free + 1e-9) {
      out.appendChild(errorBox([owed ? `Only ${money(free, book.currency)} can be moved; the rest is invested or owed back on short sales.`
        : `Only ${money(book.cash, book.currency)} is cash in this portfolio.`]));
      return;
    }
    btn.disabled = true;
    try {
      await api.post("transfer", { source: book.id, target: sel.value, amount, idempotency_key: key });
      closeModal();
      toast("Money is on its way. It shows up within a few seconds.");
      store.refresh();
    } catch (er) { out.appendChild(errorBox(er.errors)); btn.disabled = false; }
  } },
    h("p", null, owed ? `Cash you can move now: ${money(free, book.currency)}. Money from short sales is owed back, so it cannot be moved.`
      : `Cash available: ${money(book.cash, book.currency)}.`),
    h("div", { class: "field" }, h("label", { for: "tgt" }, "Move it to"), sel),
    h("div", { class: "field" }, h("label", { for: "tamt" }, "Amount"), h("div", { class: "field-in" }, amt, h("span", { class: "unit" }, book.currency))),
    est, out,
    h("div", { class: "modal-actions" }, h("button", { type: "button", class: "btn", onclick: closeModal }, "Cancel"), btn)));
  update();
  amt.focus();
}

/** Controls bar for a book: pause/resume, settings, capital, transfer. */
export function bookControls(book) {
  const btn = (label, fn, cls = "") => h("button", { type: "button", class: "btn btn-sm " + cls, onclick: fn }, label);
  return h("div", { class: "controls", role: "group", "aria-label": `Controls for ${bookName(book.id)}` },
    book.status === "active" ? btn("Pause…", () => openPause(book)) : null,
    book.status === "paused" ? btn("Resume…", () => openControl(book, "resume")) : null,
    book.status === "disabled" ? btn("Enable…", () => openControl(book, "enable")) : null,
    book.halted ? btn("Clear halt…", () => openControl(book, "reset_halt")) : null,
    btn("Edit settings…", () => openEditSettings(book.id)),
    (book.config_version || 0) > 1 ? btn("Roll back settings…", () => openRollback(book)) : null,
    btn("Add capital…", () => openMoney(book, "add")),
    btn("Remove capital…", () => openMoney(book, "remove")),
    btn("Transfer…", () => openTransfer(book)));
}


// ------------------------------------------------------------------ replay test, approve, rollback
const METRICS = [["trades", "Trades", (v) => num(v, 0)], ["win_rate", "Win rate", (v) => pct(v, 1)],
  ["mean_net_per_trade", "Average result per trade", (v) => pct(v, 3)], ["equity_return", "Total return", (v) => pct(v, 2)],
  ["max_drawdown", "Worst drop", (v) => pct(v, 2)]];

/** Held-out comparison table for a strategy candidate (REPLAY = historical simulation, after costs). */
export function replayResults(sv) {
  const res = sv.results || {};
  const variants = Object.keys(res);
  const v = sv.verdict || {};
  const fmtM = (m, k, f) => (m && isNum(m[k]) ? f(m[k]) : "—");
  return h("div", { class: "replay" },
    h("p", { class: "small" }, h("span", { class: "tag tag-replay" }, "REPLAY"), ` A test on past prices, after costs (fee ${num(sv.fee_bps / 100, 2)}% + price slip ${num(sv.slippage_bps / 100, 2)}% each way). `,
      sv.split ? `Split: ${sv.split}. ` : "", (sv.symbols || []).length ? `Symbols: ${sv.symbols.join(", ")}.` : ""),
    variants.length ? h("div", { class: "tbl-wrap" }, h("table", { class: "tbl" },
      h("thead", null, h("tr", null, h("th", { scope: "col" }, "Variant"), h("th", { scope: "col" }, "Period"), METRICS.map(([, l]) => h("th", { scope: "col", class: "n" }, l)))),
      h("tbody", null, variants.flatMap((name) => ["design", "holdout"].map((per) => h("tr", { class: per === "holdout" ? "strong-row" : "" },
        h("th", { scope: "row" }, name), h("td", null, per === "holdout" ? "held out" : "design"),
        METRICS.map(([k, , f]) => h("td", { class: "n" }, fmtM(res[name][per], k, f))))))))) : null,
    h("div", { class: ["alert", v.promote ? "alert-ok" : "alert-warn"] },
      h("strong", null, v.promote ? "Passed the held-out comparison. " : "Did not pass. "),
      (v.reasons || []).join("; ")),
    h("p", { class: "small muted" }, "Past simulated results do not predict future returns. Approval only switches the portfolio's settings; it never places an order."));
}

export function openReplay(book) {
  const m = openModal(`Test a change (replay): ${bookName(book.id)}`, { wide: true });
  const form = configForm({ mode: book.mode, market: book.market, config: book.config, ceilings: book.ceilings || {}, capital: book.equity, bookId: book.id });
  const out = h("div", { class: "form-errs", "aria-live": "assertive" });
  const run = h("button", { type: "submit", class: "btn btn-primary" }, "Run replay");
  const view = h("form", { class: "modal-form", onsubmit: async (e) => {
    e.preventDefault();
    clear(out);
    const { config, errors } = form.read();
    if (errors.length) { out.appendChild(errorBox(errors)); return; }
    if (!diffConfig(book.config, config).length) { out.appendChild(h("p", { class: "note" }, "Change at least one setting to compare against the current one.")); return; }
    run.disabled = true;
    run.textContent = "Replaying history…";
    try {
      const sv = await api.post(`books/${book.id}/evaluate`, { config });
      showResult(sv);
      store.refresh();
    } catch (er) { out.appendChild(errorBox(er.errors)); run.disabled = false; run.textContent = "Run replay"; }
  } },
    h("p", { class: "help" }, "Edit the settings you want to try. The replay runs the current and the changed settings over stored candles and compares them on data held out from design. Nothing is saved to the portfolio unless you approve a test that passed."),
    form.el, out,
    h("div", { class: "modal-actions" }, h("button", { type: "button", class: "btn", onclick: closeModal }, "Cancel"), run));
  m.setBody(view);
  function showResult(sv) {
    const diff = diffConfig(book.config, sv.params || {});
    m.setBody(h("div", null,
      h("p", null, `Candidate #${sv.id} `, chip(humanize(sv.status), sv.status === "pending_approval" ? "ok" : "warn"),
        diff.length ? h("span", { class: "muted small" }, `  changes: ${diff.map((d) => humanize(d.path.replace(/\./g, " › "))).join(", ")}`) : null),
      replayResults(sv),
      approveBar(sv, () => m.close())));
  }
}

export function approveBar(sv, after) {
  const out = h("div", { class: "form-errs" });
  const can = sv.status === "pending_approval";
  const btn = h("button", { type: "button", class: "btn btn-primary", disabled: !can, title: can ? null : "Only a candidate that passed the held-out comparison can be approved",
    onclick: async () => {
      btn.disabled = true;
      try {
        const r = await api.post(`strategies/${sv.id}/approve`, {});
        toast(`Candidate #${sv.id} approved: settings saved as version ${r.config_version}.`);
        after && after();
        store.refresh();
      } catch (e) { clear(out).appendChild(errorBox(e.errors)); btn.disabled = false; }
    } }, `Approve candidate #${sv.id}`);
  return h("div", null, out, h("div", { class: "modal-actions" },
    can ? null : h("span", { class: "muted small" }, "Approve is available only for a candidate pending approval."), btn));
}

export function openRollback(book) {
  const m = openModal(`Undo the last settings change: ${bookName(book.id)}`);
  const out = h("div", { class: "form-errs" });
  const btn = h("button", { type: "button", class: "btn btn-primary", onclick: async () => {
    btn.disabled = true;
    try {
      const r = await api.post(`books/${book.id}/rollback`, {});
      closeModal();
      toast(`Done: the earlier settings are back (saved as version ${r.config_version}).`);
      store.refresh();
    } catch (e) { clear(out).appendChild(errorBox(e.errors)); btn.disabled = false; }
  } }, "Restore previous settings");
  m.setBody(h("p", null, `Puts back the settings from before your last change. Trades that are already open keep their stop-loss and take-profit.`), out,
    h("div", { class: "modal-actions" }, h("button", { type: "button", class: "btn", onclick: closeModal }, "Cancel"), btn));
  btn.focus();
}
