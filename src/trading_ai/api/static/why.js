// "Why no trades?": what the short-term trading scan saw and why each possible trade was taken or passed on.
// Read-only; the reasons are grouped on the server, so the browser never parses reason text.
import { h, num, isNum, upDown, dayTime } from "./dom.js";
import { store } from "./store.js";

export const whyDays = {};  // market -> 7 | 14, kept across refreshes

const ROW = {
  cost_gate: ["Expected move too small to cover fees", (w) => `The expected move was under ${num(w.ratio ?? 3, 0)} times the cost of buying and selling (${isNum(w.round_trip_pct) ? num(w.round_trip_pct, 2) + "%" : "fees"} there and back).`],
  trend_filter: ["Price was not in an uptrend", () => "A dip only counts while the longer trend is still up."],
  ai_no_edge: ["The AI desk saw no clear edge after fees", () => "It reviewed the plan and chose to skip."],
  low_confidence: ["Not confident enough, set aside", (w) => `The desk was under ${num((w.confidence_floor || 0.55) * 100, 0)}% sure, or chose to wait. Set-aside trades are not tried again.`],
  ai_unavailable: ["AI review was not available", () => "New trades wait when the review cannot run."],
  breaker: ["Paused by a safety stop", () => "After several losing trades in a row the app cools down."],
  max_positions: ["Already holding the most trades allowed", () => "New trades wait until an open one closes."],
  stale_data: ["Prices were too old to act on", () => "The app does not trade on old prices."],
  expired: ["Ran out of time", () => "A chance is dropped if it is not decided while its price bar is current."],
  other: ["Other reasons", () => "Open the decisions to see each one."],
};

// The scan stops before looking for a trade (counted once per price-bar period, or per symbol for old prices).
const BLOCK = {
  blocked_breaker: ["cool-down after losing trades", "Trading starts again by itself when the cool-down after the losing streak ends."],
  stale: ["prices too old", "Prices have to be up to date; the app does not trade on old prices. Check that the price feed is running."],
  blocked_halted: ["portfolio stopped itself", "The portfolio looks for trades again once its stop is cleared."],
  blocked_max_positions: ["most trades allowed already open", "New trades wait until an open one closes."],
  blocked_no_symbols: ["nothing to watch yet", "The app picks what to watch once market data arrives."],
};
const blocksOf = (scan) => Object.keys(BLOCK).filter((k) => isNum(scan[k]) && scan[k] > 0).sort((a, b) => scan[b] - scan[a]);

const shortDate = (ts) => new Date(ts * 1000).toLocaleDateString("en-GB", { day: "numeric", month: "short" });

function changeLine(w, market) {
  const what = market === "crypto" ? "coin" : "share";
  const blocks = blocksOf(w.scan || {});
  if (!w.decisions && blocks.length) return BLOCK[blocks[0]][1];
  if (!w.decisions) {
    const since = isNum(w.last_setup_at) ? ` None has since ${shortDate(w.last_setup_at)}.` : " None has yet.";
    return `A trade starts only when a ${what} on the watch list shows a pattern the app looks for, such as a dip while its longer trend is still up.${since}${w.shorts_enabled ? "" : " Short selling is off, so falling prices produce no trades."}`;
  }
  switch (w.dominant) {
    case "cost_gate": {
      const hurdle = w.hurdle_pct ?? (isNum(w.round_trip_pct) ? (w.ratio ?? 3) * w.round_trip_pct : null);
      return `For a trade to happen the app must expect a move of at least ${num(hurdle, 1)}%, which is ${num(w.ratio ?? 3, 0)} times the ${num(w.round_trip_pct, 2)}% cost.${isNum(w.median_target_pct) ? ` The typical chance here expected ${num(w.median_target_pct, 1)}%.` : ""}`;
    }
    case "trend_filter": return "A dip has to come while the longer trend is still up; here prices have been falling or running too hot.";
    case "ai_no_edge": case "low_confidence": case "ai_unavailable":
      return `The AI desk has to see an edge after fees and be at least ${num((w.confidence_floor || 0.55) * 100, 0)}% sure.`;
    case "breaker": return "Trading starts again by itself when the cool-down after the losing streak ends.";
    default: return null;
  }
}

/** The panel for one trading book. onDays(d) re-loads with a 7- or 14-day window. */
export function whyPanel(w, b, market) {
  if (!w) return null;
  const days = w.days;
  const skipped = w.decisions - w.taken;
  const title = !w.taken ? "Why no trades?" : w.taken / Math.max(1, w.decisions) < 0.1 ? "Why so few trades?" : "Trades and skipped chances";
  // data-k lets app.js put focus back on the pressed pill after the re-render
  const pills = h("div", { class: "pills why-pills", role: "group", "aria-label": "Period" }, [7, 14].map((d) =>
    h("button", { type: "button", class: "pill", "aria-pressed": String(days === d), dataset: { k: `why-days:${market}:${d}` },
      onclick: (e) => { e.currentTarget.focus(); whyDays[market] = d; store.refresh(); } }, `${d} days`)));
  const scan = w.scan || {};
  const paused = b.status !== "active" || b.halted;
  const windowStart = w.now - days * 86400;
  const partial = isNum(w.counted_since) && w.counted_since > windowStart;
  // when bars were only counted for part of the window, the two counts get their own periods
  const bars = isNum(scan.screened) ? `${num(scan.screened, 0)} price bar${scan.screened === 1 ? "" : "s"}` : null;
  const found = `found ${w.decisions} possible trade${w.decisions === 1 ? "" : "s"}. It took ${w.taken} and passed on ${skipped}.`;
  const lead = bars && !partial ? `In the last ${days} days the app checked ${bars} and ${found}` : `In the last ${days} days the app ${found}`;
  const noSetup = isNum(scan.no_setup) && scan.no_setup
    ? `${num(scan.no_setup, 0)} showed none of the patterns it looks for${scan.setup_off ? `, and ${num(scan.setup_off, 0)} showed one that is switched off in this portfolio's settings` : ""}.` : "";
  const barsLine = !bars ? null : partial ? `Since ${dayTime(w.counted_since)} it has checked ${bars}${noSetup ? "; " + noSetup : "."}`
    : noSetup ? `Of those price bars, ${noSetup}` : null;
  const rows = Object.entries(w.groups).filter(([k, v]) => k !== "traded" && v > 0).sort((a, c) => c[1] - a[1]);
  const max = Math.max(1, ...rows.map(([, v]) => v), w.taken);
  const bar = (v, cls) => h("span", { class: ["why-bar", cls], "aria-hidden": "true" }, h("span", { style: { width: (100 * v / max).toFixed(1) + "%" } }));
  const closed = w.closed || {};
  const change = changeLine(w, market);
  return h("div", { class: "why", id: "why-trading" },
    h("div", { class: "why-h" }, h("h3", null, title), pills),
    paused ? h("p", { class: "alert alert-info" }, "This portfolio is not running, so it is not looking for trades.") : null,
    h("div", { "aria-live": "polite" }, h("p", { class: "why-lead" }, lead), barsLine ? h("p", { class: "small muted" }, barsLine) : null,
      blocksOf(scan).length ? h("p", { class: "small" }, "Checks that stopped before looking for a trade: ",
        blocksOf(scan).map((k) => `${BLOCK[k][0]} ${num(scan[k], 0)} time${scan[k] === 1 ? "" : "s"}`).join(" · "), ".") : null),
    rows.length || w.taken ? h("ul", { class: "why-rows" },
      rows.map(([k, v]) => { const [t, d] = ROW[k] || ROW.other; return h("li", null,
        h("div", { class: "why-t" }, h("span", null, t), h("span", { class: "num" }, String(v))), bar(v), h("p", { class: "small muted" }, d(w))); }),
      w.taken ? h("li", { class: "why-taken" }, h("div", { class: "why-t" }, h("span", null, "Trades taken"), h("span", { class: "num" }, String(w.taken))), bar(w.taken, "why-bar-ok"),
        h("p", { class: "small muted" }, closed.count ? `${closed.count} closed in this period, ${closed.losses} at a loss. Result: ${upDown(closed.pnl, b.currency)}.` : w.taken === 1 ? "It is still open." : `${w.taken} are still open.`)) : null)
      : h("p", { class: "muted" }, w.counted_since || w.decisions ? "No possible trades in this period." : "The app has only just started counting. Check back after a day of prices."),
    change ? h("p", { class: "why-change" }, h("strong", null, "What would have to change: "), change) : null,
    h("p", { class: "help" }, `Skipping is the app working as designed: when fees and slippage are ${isNum(w.round_trip_pct) ? num(w.round_trip_pct / 2, 2) + "%" : "high"} a side, most short moves cost more than they earn. These rules stay as they are unless a test on held-out data shows a looser rule still pays after costs.`),
    market !== "crypto" ? h("p", { class: "small muted" }, "Prices are only checked while the market is open.") : null,
    h("p", null, h("a", { href: "#/activity" }, "See these decisions")));
}
