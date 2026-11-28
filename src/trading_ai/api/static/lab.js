// Strategy Lab: test trading rules on past prices, with overfitting and underfitting checks, and a Monte Carlo
// view of what the current holdings could do. Research only: nothing here places orders or changes a book.
import { h, api, isNum, num, pct, signedPct, chip, empty, errorBox, table, kv, keep, skeleton, shortSym, bookName, MARKET_LABEL } from "./dom.js";
import { lineChart } from "./charts.js";
import { store } from "./store.js";

const TOOL_LABEL = { learn: "Find what works", walk_forward: "Walk-forward", backtest: "Crossover backtest", sensitivity: "Sensitivity", montecarlo: "Monte Carlo risk", pairs: "Pairs trading", stat_arb: "Stat arb" };
const TOOL_ORDER = ["learn", "walk_forward", "backtest", "sensitivity", "pairs", "stat_arb", "montecarlo"];
const LS_TOOLS = ["pairs", "stat_arb"];
const TOOL_HELP = {
  learn: "Tries every rule (moving-average crossover, trend following, mean reversion) with walk-forward tuning, judges each against all the settings tried, and keeps one only if it beats simply holding on data it never saw and holds up on the most recent stretch. If none passes, the answer is “keep holding”.",
  walk_forward: "Tunes the rule on an early stretch of history, trades the next stretch untouched, then moves forward and repeats. Only the untouched stretches count, so the result is not flattered by hindsight.",
  backtest: "Runs one rule with fixed settings and compares it with simply holding, on the earlier history and on the most recent 20%, which is kept back as a hold-out.",
  sensitivity: "Nudges each setting and the trading costs. A rule that only works at one exact setting, or only with very low costs, is probably fitted to noise.",
  pairs: "Finds pairs of symbols whose prices have moved together and whose gap keeps snapping back. When the gap stretches, it buys the cheap one and sells the dear one short, and closes both when the gap closes. Pairs and their hedge ratios are picked on earlier data only, then traded on the next stretch untouched.",
  stat_arb: "Every few days, buys the symbols that lagged the group lately and sells short the ones that led it, in equal money, betting the gaps close (short-term reversal). Settings are chosen on earlier data only, then traded on the next stretch untouched.",
  montecarlo: "Replays random runs of real past days thousands of times to show the range of outcomes for the holdings over the next few weeks, then checks that estimate against what actually happened.",
};
const VKIND = { robust: "ok", "likely overfit": "bad", "underfit (no edge)": "warn", mixed: "warn", "not enough evidence": "info", stable: "ok", fragile: "bad", "no edge": "warn" };
const SYM_HINT = { crypto: "BTC/USD ETH/USD SOL/USD", us: "SPY QQQ AAPL", in: "TCS INFY RELIANCE" };

const st = { tool: "learn", market: "", symbols: "", strategy: "ma_crossover", params: {}, folds: 4, pairA: "", pairB: "", book: "", horizon: 21, paths: 5000, error: null, submitting: false };
let pollTimer = null;

function pageHead(title, subtitle) {
  return h("div", { class: "page-h" }, h("div", { class: "page-t" }, h("h1", null, title), h("p", { class: "subtitle" }, subtitle)));
}

function section(title, opts, ...children) {
  opts = opts || {};
  return h("section", { class: "card" }, h("header", { class: "card-h" }, h("h2", null, title), opts.meta ? h("div", { class: "card-meta" }, opts.meta) : null), children);
}

const day = (ts) => (isNum(ts) ? new Date(ts * 1000).toISOString().slice(0, 10) : "—");
const span = (p) => (p ? `${day(p.from)} to ${day(p.to)} (${p.bars} days)` : "—");
const cap = (t) => String(t || "").charAt(0).toUpperCase() + String(t || "").slice(1);
const settingsText = (p) => Object.entries(p || {}).filter(([k]) => k !== "weight" && k !== "max_weight").map(([k, v]) => `${k.replace(/_/g, " ")} ${num(v, Number.isInteger(v) ? 0 : 2, 0)}`).join(" · ");
const splitSyms = (t) => String(t || "").split(/[\s,;]+/).map((x) => x.trim()).filter(Boolean).slice(0, 30);

/** Re-draw after a choice that changes the form. The app does not re-draw under a focused field, so step
 * out of it first and come back once the page is redrawn. */
function redraw(e) {
  const k = e && e.target && e.target.dataset.k;
  if (e && e.target) e.target.blur();
  Promise.resolve(store.refresh()).then(() => {
    const el = k && document.querySelector(`[data-k="${CSS.escape(k)}"]`);
    if (el) el.focus({ preventScroll: true });
  });
}

function marketsWithData(opts) {
  return ["crypto", "us", "in"].filter((m) => (opts.symbols[m] || []).length);
}

function currentMarket(opts) {
  const have = marketsWithData(opts);
  return have.includes(st.market) ? st.market : have[0] || "crypto";
}

// ------------------------------------------------------------------ form
function field(label, input, help) {
  return h("label", null, h("span", null, label), input, help ? h("span", { class: "muted", style: { fontSize: "12.5px" } }, help) : null);
}

function numberInput(key, value, min, max, onset, placeholder) {
  return h("input", { type: "number", min, max, step: "any", value: value ?? "", placeholder: placeholder ?? "", dataset: { k: "lab-" + key },
    oninput: (e) => onset(e.target.value) });
}

function form(opts) {
  const tool = st.tool;
  const mk = currentMarket(opts);
  const strat = opts.strategies.find((x) => x.name === st.strategy) || opts.strategies[0];
  const out = [];
  const pickBook = tool === "montecarlo" && st.book;
  if (tool === "montecarlo") {
    out.push(field("Holdings", h("select", { dataset: { k: "lab-book" }, onchange: (e) => { st.book = e.target.value; redraw(e); } },
      h("option", { value: "" }, "Symbols I type, in equal parts"),
      opts.books.map((b) => h("option", { value: b, selected: st.book === b }, `What the ${bookName(b)} book holds now`)))));
  }
  if (!pickBook) {
    const have = marketsWithData(opts);
    out.push(field("Market", h("select", { dataset: { k: "lab-market" }, onchange: (e) => { st.market = e.target.value; redraw(e); } },
      (have.length ? have : ["crypto"]).map((m) => h("option", { value: m, selected: m === mk }, MARKET_LABEL[m])))));
    const n = (opts.symbols[mk] || []).length;
    out.push(h("label", { class: "wide" }, h("span", null, "Symbols"),
      h("input", { type: "text", value: st.symbols, placeholder: tool === "montecarlo" ? SYM_HINT[mk] : `Leave blank to use the ${Math.min(8, n)} with the longest history, or type e.g. ${SYM_HINT[mk]}`,
        dataset: { k: "lab-symbols" }, autocomplete: "off", spellcheck: "false", oninput: (e) => { st.symbols = e.target.value; } }),
      h("span", { class: "muted", style: { fontSize: "12.5px" } }, `${n} ${MARKET_LABEL[mk]} symbol${n === 1 ? "" : "s"} have at least ${opts.min_history} days of prices stored. Separate symbols with spaces.`)));
  }
  if (["walk_forward", "backtest", "sensitivity"].includes(tool)) {
    out.push(field("Rule", h("select", { dataset: { k: "lab-strategy" }, onchange: (e) => { st.strategy = e.target.value; st.pairA = st.pairB = ""; redraw(e); } },
      opts.strategies.map((x) => h("option", { value: x.name, selected: x.name === st.strategy }, cap(x.name.replace(/_/g, " "))))), strat ? strat.description : null));
  }
  if ((tool === "backtest" || tool === "sensitivity") && strat) {
    const cur = st.params[strat.name] || (st.params[strat.name] = {});
    for (const p of strat.params) {
      out.push(field(cap(p.description || p.name), numberInput(`p-${strat.name}-${p.name}`, cur[p.name], p.low, p.high, (v) => { cur[p.name] = v; }, String(p.default)), `${num(p.low, p.kind === "int" ? 0 : 2, 0)} to ${num(p.high, p.kind === "int" ? 0 : 2, 0)}`));
    }
  }
  if (tool === "sensitivity" && strat) {
    const sel = (key, val, set) => h("select", { dataset: { k: "lab-" + key }, onchange: (e) => set(e.target.value) },
      h("option", { value: "" }, "—"), strat.params.map((p) => h("option", { value: p.name, selected: val === p.name }, p.name.replace(/_/g, " "))));
    out.push(field("Heat map across", sel("pairA", st.pairA, (v) => { st.pairA = v; }), "optional"));
    out.push(field("and", sel("pairB", st.pairB, (v) => { st.pairB = v; }), "optional"));
  }
  if (tool === "walk_forward" || LS_TOOLS.includes(tool)) out.push(field("Re-tunes (folds)", numberInput("folds", st.folds, 2, 8, (v) => { st.folds = v; }), "2 to 8; fewer folds need less history"));
  if (tool === "montecarlo") {
    out.push(field("Days ahead", numberInput("horizon", st.horizon, 1, 252, (v) => { st.horizon = v; }), "21 trading days is about a month"));
    out.push(field("Simulated paths", h("select", { dataset: { k: "lab-paths" }, onchange: (e) => { st.paths = Number(e.target.value); } },
      [1000, 5000, 20000].map((n) => h("option", { value: String(n), selected: Number(st.paths) === n }, n.toLocaleString())))));
  }
  return h("div", { class: "lab-form" }, out);
}

function body(opts) {
  const b = { tool: st.tool };
  const mk = currentMarket(opts);
  const syms = splitSyms(st.symbols);
  const int = (v, d) => (Number.isFinite(Number(v)) && String(v).trim() !== "" ? Math.round(Number(v)) : d);
  if (st.tool === "montecarlo") {
    if (st.book) b.book = st.book;
    else { b.symbols = syms; b.market = mk; }
    b.horizon = int(st.horizon, 21);
    b.paths = int(st.paths, 5000);
    return b;
  }
  b.market = mk;
  if (syms.length) b.symbols = syms;
  if (LS_TOOLS.includes(st.tool)) {
    b.folds = int(st.folds, 4);
    return b;
  }
  if (st.tool !== "learn") b.strategy = st.strategy;
  if (st.tool === "backtest" || st.tool === "sensitivity") {
    const cur = st.params[st.strategy] || {};
    b.params = Object.fromEntries(Object.entries(cur).filter(([, v]) => String(v).trim() !== "" && Number.isFinite(Number(v))).map(([k, v]) => [k, Number(v)]));
  }
  if (st.tool === "walk_forward") b.folds = int(st.folds, 4);
  if (st.tool === "sensitivity" && st.pairA && st.pairB && st.pairA !== st.pairB) b.pair = [st.pairA, st.pairB];
  return b;
}

async function submit(opts) {
  st.error = null;
  st.submitting = true;
  store.refresh();
  try {
    await api.post("lab/run", body(opts));
  } catch (e) {
    st.error = e.errors || [String(e.message || e)];
  }
  st.submitting = false;
  store.refresh();
}

// ------------------------------------------------------------------ results
function verdictBox(v) {
  if (!v) return null;
  const k = VKIND[v.label] || "info";
  return h("div", { class: ["lab-verdict", k === "ok" ? "v-ok" : k === "bad" ? "v-bad" : "v-warn"] },
    h("p", { style: { margin: 0 } }, chip(cap(v.label), k), " ", v.text),
    v.reasons && v.reasons.length ? h("ul", null, v.reasons.map((r) => h("li", null, r))) : null,
    v.note ? h("p", { class: "muted", style: { margin: "6px 0 0", fontSize: "13.5px" } }, v.note) : null);
}

// Win rate, profit factor and average per sale count closing sales, after fees. Profit factor is money made on
// winning sales divided by money lost on losing ones ("—" with no losing sale); the average is a share of the
// 10,000 every run starts with.
const STAT_COLS = [{ label: "" }, { label: "Return", num: true }, { label: "Sharpe", num: true }, { label: "Worst drop", num: true }, { label: "Trades", num: true },
  { label: "Sales won", num: true }, { label: "Profit factor", num: true }, { label: "Average sale", num: true }];
const statRow = (label, m) => [label, signedPct(m && m.return, 1), num(m && m.sharpe, 2), pct(m && m.max_drawdown, 1), m && isNum(m.trades) ? String(m.trades) : "—",
  m && isNum(m.win_rate) ? pct(m.win_rate, 0) : "—", m && isNum(m.profit_factor) ? num(m.profit_factor, 2) : "—",
  m && isNum(m.expectancy) ? signedPct(m.expectancy, 2) : "—"];

function curveChart(curve, hold, title, sub) {
  return lineChart([{ label: "This rule", cls: "lab-a", lg: "lg-a", pts: curve || [] }, { label: "Simply holding", cls: "lab-b", lg: "lg-b", pts: hold || [] }],
    { title, sub, time: true, yFmt: (v) => num(v, 0), label: `${title}: this rule against simply holding` });
}

function backtestResult(r) {
  return [verdictBox(r.verdict),
    table(STAT_COLS, [statRow(`Earlier history · ${span(r.periods.earlier)}`, r.earlier), statRow("Simply holding, same days", r.hold_earlier),
      statRow(`Hold-out (latest 20%) · ${span(r.periods.holdout)}`, r.holdout), statRow("Simply holding, same days", r.hold_holdout)], { caption: "Results" }),
    curveChart(r.curve, r.hold_curve, "Growth of 10,000", "after costs"),
    kv([["Rule", `${cap(r.strategy.replace(/_/g, " "))} · ${settingsText(r.params)}`], ["Symbols", r.symbols.map(shortSym).join(", ")],
      ["Chance the Sharpe is above zero by luck alone", r.luck && isNum(r.luck.psr) ? pct(1 - r.luck.psr, 0) : "—"], ["Sizing", r.sizing]])];
}

function walkForwardResult(r) {
  const dsr = r.deflated_sharpe || {};
  return [verdictBox(r.verdict),
    kv([["Sharpe on untouched data", `${num(r.out_of_sample.sharpe, 2)} (simply holding: ${num(r.hold_out_of_sample.sharpe, 2)})`],
      ["Kept of its tuning Sharpe", isNum(r.efficiency) ? pct(r.efficiency, 0) : "—"],
      ["Chance the best setting is overfit (PBO)", r.pbo ? pct(r.pbo.pbo, 0) : "not enough history to split"],
      ["Chance its Sharpe is real, after allowing for settings tried", isNum(dsr.dsr) ? pct(dsr.dsr, 0) : "—"],
      ["Best Sharpe luck alone would give", num(dsr.luck_threshold_sharpe, 2)],
      ["Settings tried", `${r.settings_tried}${r.settings_dropped ? ` (${r.settings_dropped} left out: need more history)` : ""}`],
      ["Best setting changed between re-tunes", `${r.settings_changes} of ${r.folds.length - 1} times`]]),
    curveChart(r.curve, r.hold_curve, "Untouched stretches, joined", "growth of 10,000 after costs"),
    table([{ label: "Re-tune" }, { label: "Tuned on" }, { label: "Then traded" }, { label: "Settings chosen" }, { label: "Tuning Sharpe", num: true }, { label: "Traded Sharpe", num: true }, { label: "Holding Sharpe", num: true }],
      r.folds.map((f) => [String(f.fold), span(f.train), span(f.test_period), settingsText(f.params), num(f.train_sharpe, 2), num(f.test.sharpe, 2), num(f.hold_test.sharpe, 2)]), { caption: "Each re-tune" }),
    h("h3", null, "Hold-out (latest 20%, never used for tuning)"),
    table(STAT_COLS, [statRow(`Final settings · ${settingsText(r.final_params)}`, r.holdout), statRow("Simply holding", r.hold_holdout)], { caption: "Hold-out" }),
    r.note ? h("p", { class: "muted" }, r.note) : null];
}

function sensitivityResult(r) {
  const out = [verdictBox(r.verdict),
    kv([["Settings", settingsText(r.params)], ["Sharpe at these settings", num(r.base.sharpe, 2)], ["Variations that kept a positive Sharpe", pct(r.share_positive, 0)], ["Tested on", span(r.period)]]),
    h("h3", null, "Trading costs"),
    table([{ label: "Costs" }, { label: "Per buy or sell", num: true }, { label: "Sharpe", num: true }, { label: "Return", num: true }],
      r.costs.map((c) => [c.multiple === 1 ? "As assumed" : `${num(c.multiple, 1, 0)}×`, `${num(c.cost_bps, 1)} bps`, num(c.sharpe, 2), signedPct(c.return, 1)]), { caption: "Costs" })];
  const byParam = {};
  for (const row of r.sweeps) (byParam[row.param] = byParam[row.param] || []).push(row);
  for (const [p, rows] of Object.entries(byParam)) {
    out.push(h("h3", null, cap(p.replace(/_/g, " "))));
    out.push(table([{ label: "Value" }, { label: "Sharpe", num: true }, { label: "Return", num: true }, { label: "Trades", num: true }],
      rows.map((x) => [x.is_base ? h("strong", null, `${num(x.value, 2, 0)} (yours)`) : num(x.value, 2, 0), num(x.sharpe, 2), signedPct(x.return, 1), String(x.trades)]), { caption: p }));
  }
  if (r.heatmap) {
    const hm = r.heatmap;
    const ny = hm.y_values.length;
    out.push(h("h3", null, `Sharpe across ${hm.x.replace(/_/g, " ")} (rows) and ${hm.y.replace(/_/g, " ")} (columns)`));
    out.push(h("div", { class: "tbl-wrap" }, h("table", { class: "tbl lab-heat" },
      h("thead", null, h("tr", null, h("th", { scope: "col" }, ""), hm.y_values.map((y) => h("th", { scope: "col" }, num(y, 2, 0))))),
      h("tbody", null, hm.x_values.map((x, i) => h("tr", null, h("th", { scope: "row" }, num(x, 2, 0)),
        hm.y_values.map((y, j) => {
          const v = hm.sharpe[i * ny + j];
          const base = x === r.params[hm.x] && y === r.params[hm.y];
          return h("td", { class: [isNum(v) ? (v > 0 ? "heat-pos" : "heat-neg") : "", base && "heat-base"], title: base ? "your settings" : null }, isNum(v) ? num(v, 2) : "—");
        })))))));
  }
  out.push(h("h3", null, "Hold-out (latest 20%)"), table(STAT_COLS, [statRow(span(r.holdout_period), r.holdout)], { caption: "Hold-out" }));
  if (r.note) out.push(h("p", { class: "muted" }, r.note));
  return out;
}

function learnResult(r) {
  const STATUS = { passed: "ok", rejected: "bad", "not tested": "info" };
  const best = r.results.find((x) => x.strategy === r.pick) || null;
  return [h("div", { class: ["lab-verdict", r.pick ? "v-ok" : "v-warn"] }, h("p", { style: { margin: 0 } }, chip(r.pick ? "Found one" : "Keep holding", r.pick ? "ok" : "warn"), " ", r.summary),
      r.pick ? h("p", { class: "muted", style: { margin: "6px 0 0" } }, `Settings: ${settingsText(r.pick_params)}. This is a research result: no book changes because of it.`) : null),
    table([{ label: "Rule" }, { label: "Result" }, { label: "Sharpe, untouched data", num: true }, { label: "Holding", num: true }, { label: "Hold-out Sharpe", num: true }, { label: "Holding", num: true }, { label: "Chance real", num: true }, { label: "Why" }],
      r.results.map((x) => [cap(x.strategy.replace(/_/g, " ")), chip(cap(x.status), STATUS[x.status] || "info"),
        num(x.out_of_sample && x.out_of_sample.sharpe, 2), num(x.hold_out_of_sample && x.hold_out_of_sample.sharpe, 2),
        num(x.holdout && x.holdout.sharpe, 2), num(x.hold_holdout && x.hold_holdout.sharpe, 2),
        x.deflated_sharpe && isNum(x.deflated_sharpe.dsr) ? pct(x.deflated_sharpe.dsr, 0) : "—",
        h("span", null, x.why, x.verdict && x.verdict.reasons && x.verdict.reasons.length ? h("ul", { class: "notes" }, x.verdict.reasons.map((t) => h("li", null, t))) : null)]), { caption: "Every rule tried" }),
    best ? curveChart(best.curve, best.hold_curve, `${cap(best.strategy.replace(/_/g, " "))} on untouched stretches`, "growth of 10,000 after costs") : null,
    keep("lab-how-learn", "How the app learns, and how it avoids fooling itself",
      h("ul", { class: "notes" },
        h("li", null, "Settings are only ever chosen on past data and then judged on the stretch that came after (walk-forward)."),
        h("li", null, `Every setting tried counts against the winner: ${r.total_settings_tried} were tried here, so the bar for “real” is raised to what that many lucky guesses would reach (deflated Sharpe).`),
        h("li", null, "The history is cut into blocks and re-split many ways; if the best setting on one half usually ranks poorly on the other half, it is overfit (PBO)."),
        h("li", null, "A rule that cannot beat simply holding even on the data it was tuned on is underfit: it has found no edge."),
        h("li", null, "The latest 20% of the history is never used for tuning. A rule that passes everything else but fails there is rejected."),
        h("li", null, "Run it again as new prices arrive: the same checks are applied to the longer history each time.")))];
}

function monteCarloResult(r) {
  const f = r.fan;
  const pts = (k) => f.day.map((d, i) => [d, f[k][i]]);
  const mc = r.model_check;
  return [
    kv([["Holdings", r.portfolio], ["Days ahead", String(r.horizon_days)], ["Chance of being down at the end", pct(r.prob_loss, 0)],
      ["Middle outcome", signedPct(r.end_return.p50, 1)], ["Bad case (1 in 20 paths lose at least)", pct(r.var95, 1)],
      ["Average loss in the worst 1 in 20", pct(r.cvar95, 1)], ["Very bad case (1 in 100)", pct(r.var99, 1)],
      ["A bell curve would have said (1 in 20)", pct(r.normal_var95, 1)], ["Biggest drop along the way (1 in 20 paths)", pct(r.drawdown.p95, 1)],
      ["Invested / cash", `${pct(r.invested, 0)} / ${pct(r.cash, 0)}`]]),
    lineChart([{ label: "Middle path", cls: "lab-a", lg: "lg-a", pts: pts("p50") }],
      { title: "Range of outcomes", sub: "shaded: middle half and 9 in 10 of the paths", bands: [{ cls: "lab-band", lo: pts("p5"), hi: pts("p95") }, { cls: "lab-band2", lo: pts("p25"), hi: pts("p75") }],
        yFmt: (v) => pct(v, 0), xFmt: (v) => `day ${num(v, 0)}`, label: "Fan chart of simulated returns" }),
    h("h3", null, "Where the bad cases come from"),
    table([{ label: "Holding" }, { label: "Share of account", num: true }, { label: "Share of bad-case loss", num: true }, { label: "Yearly swings", num: true }],
      r.holdings.map((x) => [shortSym(x.symbol), pct(x.weight, 1), isNum(x.tail_share) ? pct(x.tail_share, 0) : "—", pct(x.vol_ann, 0)]), { caption: "Holdings" }),
    isNum(r.avg_correlation) ? h("p", { class: "muted" }, `Average correlation between holdings: ${num(r.avg_correlation, 2)} (1 means they move together, so spreading money across them protects less).`) : null,
    r.worst_history ? h("p", null, `Worst real ${r.horizon_days}-day stretch for these holdings in the history: ${signedPct(r.worst_history.return, 1)} (${day(r.worst_history.from)} to ${day(r.worst_history.to)}).`) : null,
    mc ? h("p", null, `Check against history: a one-day 1-in-20 loss estimated from past days only was exceeded on ${pct(mc.breach_rate, 1)} of ${mc.days_tested} later days (5% expected), so the model ${mc.reading}.`) : null,
    h("ul", { class: "notes" }, r.caveats.map((c) => h("li", null, c)))];
}

function longShortResult(r) {
  const dsr = r.deflated_sharpe || {};
  const pairCell = (ps) => (ps && ps.length ? ps.map((p) => `${shortSym(p.long_short[0])} / ${shortSym(p.long_short[1])}`).join(", ") : "none passed");
  const isPairs = r.tool === "pairs";
  const out = [verdictBox(r.verdict),
    h("p", { class: "muted" }, r.short_note),
    kv([["Sharpe on untouched data", `${num(r.out_of_sample.sharpe, 2)} (holding the symbols in equal parts: ${num(r.market_sharpe_out_of_sample, 2)})`],
      ["Judged against", r.benchmark],
      ["Kept of its tuning Sharpe", isNum(r.efficiency) ? pct(r.efficiency, 0) : "—"],
      ["Chance the best setting is overfit (PBO)", r.pbo ? `${pct(r.pbo.pbo, 0)}; the pick lost money on unseen data in ${pct(r.pbo.oos_loss_rate, 0)} of splits` : "not enough history to split"],
      ["Chance its Sharpe is real, after allowing for settings tried", isNum(dsr.dsr) ? pct(dsr.dsr, 0) : "—"],
      ["Paid in trading costs / borrowing", `${pct(r.out_of_sample.costs, 1)} / ${pct(r.out_of_sample.borrow, 1)} of the account`],
      ["Settings tried", String(r.settings_tried)], ["Sizing", r.sizing]]),
    lineChart([{ label: "This strategy", cls: "lab-a", lg: "lg-a", pts: r.curve || [] }], { title: "Untouched stretches, joined", sub: "growth of 10,000 after costs and borrowing", time: true, yFmt: (v) => num(v, 0), label: "Long-short strategy on untouched data" }),
    table([{ label: "Re-tune" }, { label: "Tuned on" }, { label: "Then traded" }, ...(isPairs ? [{ label: "Pairs" }] : []), { label: "Settings chosen" }, { label: "Tuning Sharpe", num: true }, { label: "Traded Sharpe", num: true }],
      r.folds.map((f) => [String(f.fold), span(f.train), span(f.test_period), ...(isPairs ? [pairCell(f.pairs)] : []), settingsText(f.params), num(f.train_sharpe, 2), num(f.test.sharpe, 2)]), { caption: "Each re-tune" }),
    h("h3", null, "Trading costs"),
    table([{ label: "Costs" }, { label: "Sharpe", num: true }, { label: "Return", num: true }],
      r.cost_check.map((c) => [c.cost_multiple === 1 ? "As assumed" : c.cost_multiple === 0 ? "None" : `${num(c.cost_multiple, 1, 0)}×`, num(c.sharpe, 2), signedPct(c.return, 1)]), { caption: "Costs" }),
    h("h3", null, "Hold-out (latest 20%, never used for tuning)"),
    table(STAT_COLS, [statRow(`Final settings · ${settingsText(r.final_params)}${isPairs ? ` · ${pairCell(r.final_pairs)}` : ""}`, r.holdout)], { caption: "Hold-out" })];
  if (r.pair_note) out.push(h("p", { class: "muted" }, r.pair_note));
  return out;
}

const RENDER = { pairs: longShortResult, stat_arb: longShortResult, backtest: backtestResult, walk_forward: walkForwardResult, sensitivity: sensitivityResult, learn: learnResult, montecarlo: monteCarloResult };

function resultSection(job) {
  const title = `Results: ${TOOL_LABEL[job.tool] || job.tool}`;
  if (job.status === "running") {
    return section(title, { meta: chip("Running", "info") }, h("p", null, "Working on it. This usually takes a few seconds, and up to a few minutes for many symbols. The page updates by itself."), skeleton(3));
  }
  if (job.status === "error") return section(title, { meta: chip("Could not run", "bad") }, errorBox([job.error]));
  const r = job.result;
  const fn = RENDER[r.tool];
  return section(title, { meta: h("span", { class: "muted" }, `${(r.symbols || []).map(shortSym).join(", ")}${r.symbols ? " · " : ""}took ${num(r.elapsed_s, 1)} s`) },
    fn ? fn(r) : h("pre", null, JSON.stringify(r, null, 1)), h("p", { class: "muted", style: { fontSize: "13px" } }, r.paper_note));
}

// ------------------------------------------------------------------ view
export const labView = {
  title: "Strategy Lab",
  async load() {
    const [opts, j] = await Promise.all([api.get("lab/options"), api.get("lab/job")]);
    const job = j && j.job;
    if (job && job.status === "running" && !pollTimer) {
      pollTimer = setTimeout(() => { pollTimer = null; if (location.hash.startsWith("#/lab")) store.refresh(); }, 2000);
    }
    return { opts, job };
  },
  render({ opts, job }) {
    const running = !!job && job.status === "running";
    const root = h("div", { class: "view" });
    root.appendChild(pageHead("Strategy Lab", "Test trading rules on past prices before trusting them. Every test also checks whether a rule is fitted to noise (overfit) or finds nothing at all (underfit). Nothing here places orders or changes your books."));
    root.appendChild(section("What to test", null,
      h("div", { class: "pills lab-tools", role: "group", "aria-label": "Test" }, TOOL_ORDER.map((t) =>
        h("button", { type: "button", class: "pill", "aria-pressed": String(st.tool === t), dataset: { k: "lab-tool-" + t }, onclick: () => { st.tool = t; st.error = null; store.refresh(); } }, TOOL_LABEL[t]))),
      h("p", { class: "muted" }, TOOL_HELP[st.tool]),
      form(opts),
      st.error ? errorBox(st.error) : null,
      h("p", null, h("button", { type: "button", class: "btn btn-primary", disabled: running || st.submitting, dataset: { k: "lab-run" }, onclick: () => submit(opts) },
        running ? "Running…" : st.submitting ? "Starting…" : "Run"))));
    root.appendChild(job ? resultSection(job)
      : section("Results", null, empty("Nothing run yet", "Pick a test and press Run. “Find what works” is a good first step: it tries every rule and keeps one only if it passes every check.")));
    return root;
  },
};
