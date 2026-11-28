// Fund page: the whole paper fund at a glance. What it is worth, how each market's money is split between
// long-term investing and short-term trading (and where the fund is steering that split), the safety brake,
// and what the fund decided by itself. Read-only apart from the owner's per-market fund settings.
import {
  h, s, api, tickEl, isNum, num, pct, cash, plEl, utc, dayTime, chip, empty, panel, table, tone, MARKET_LABEL,
} from "./dom.js";
import { equityChart } from "./charts.js";
import { store, toast } from "./store.js";
import { mountCore } from "./core.js";

const MARKETS = ["crypto", "us", "in"];
const RECOVER_MARGIN = 0.015; // fund/policy.py: eases one step this far under the step's threshold, 5+ days after a change
const RECOVER_DAYS = 5;
const editing = {}; // market -> true while its settings form is open

function pageHead() {
  return h("div", { class: "page-h" }, h("div", { class: "page-t" }, h("h1", null, "Fund"),
    h("p", { class: "subtitle" }, "The fund runs itself: it steers money between long-term investing and short-term trading, and slows new trades down after a loss. Practice money only.")));
}

function brakeWords(m) {
  const ladder = m.brake_ladder || [];
  const next = ladder.find((s) => s.mult < m.risk_mult - 1e-9);
  if (m.config && m.config.brake === "off") return { chip: chip("Brake off", "warn"), text: "You switched the safety brake off for this market, so new trades always use their normal size." };
  if (m.risk_mult >= 0.999) {
    return { chip: chip("Normal size", "ok"),
      text: next ? `Down ${pct(m.drawdown, 1)} from its high. If that reaches ${pct(next.at, 0)}, new trades are cut to ${pct(next.mult, 0)} of their normal size.` : "New trades use their normal size." };
  }
  const step = ladder[(m.brake_level || 1) - 1];
  const clearAt = step ? step.at - RECOVER_MARGIN : null;
  return { chip: chip(`${pct(m.risk_mult, 0)} size`, "warn"),
    text: `A fall of ${step ? pct(step.at, 0) : "5%"} from its high switched the brake on, so new trades are cut to ${pct(m.risk_mult, 0)} of their normal size. `
      + `It is now down ${pct(m.drawdown, 1)} from its high of ${cash(m.peak_nav, m.currency)}. The brake eases one step once the fall is under `
      + `${clearAt !== null ? pct(clearAt, 1) : "that level"} and it has been on for at least ${RECOVER_DAYS} days. Selling is never limited.` };
}

function brakeMeter(m) {
  // drawdown on a 0..15% scale with the ladder steps marked
  const max = 0.15, at = Math.min(1, (m.drawdown || 0) / max);
  return h("div", { class: "brake-meter", role: "meter", "aria-label": `Fall from the high: ${pct(m.drawdown, 1)}`,
    "aria-valuemin": "0", "aria-valuemax": String(max), "aria-valuenow": String(m.drawdown || 0) },
  h("div", { class: ["brake-fill", m.risk_mult < 0.999 && "on"], style: { width: (at * 100).toFixed(1) + "%" } }),
  (m.brake_ladder || []).map((s) => h("span", { class: "brake-tick", style: { left: ((s.at / max) * 100).toFixed(1) + "%" }, title: `${pct(s.at, 0)} fall: ${pct(s.mult, 0)} size` },
    h("span", { class: "brake-tick-l" }, pct(s.at, 0)))));
}

function hero(d) {
  const c = d.consolidated;
  const ms = MARKETS.filter((k) => d.markets[k]);
  const braked = ms.filter((k) => d.markets[k].risk_mult < 0.999);
  const frac = c.net_contributed > 0 ? c.pnl / c.net_contributed : null;
  const main = h("div", { class: "fund-hero-main" },
      h("p", { class: "hero-l" }, c.partial && c.partial.length ? "The fund is worth (partial total)" : "The fund is worth"),
      h("p", { class: "hero-v num" }, tickEl("fund:total", c.nav, (v) => cash(v, c.currency))),
      h("p", { class: "hero-pl" }, plEl(c.pnl, c.currency, frac), h("span", { class: "muted" }, " since you started")),
      h("p", { class: "hero-sub" }, `You put in ${cash(c.net_contributed, c.currency)}`),
      ms.some((k) => d.markets[k].currency !== c.currency)
        ? h("p", { class: "hero-sub small" }, c.partial && c.partial.length
          ? `${c.partial.map((k) => MARKET_LABEL[k]).join(", ")} left out: no exchange rate is stored yet. Each market keeps its own currency.`
          : `Rupee money is converted for this total only (${c.fx ? num(c.fx.rate, 2) + " rupees per dollar" : "reference rate"}). Each market keeps its own currency.`)
        : null,
      h("p", { class: "hero-note" }, h("span", { class: "tag tag-paper" }, "PAPER"), " Practice money only. Nothing here is a real order or a real balance, and no profit is guaranteed."));
  mountCore(main, { markets: ms.map((k) => ({ key: k, share: d.markets[k].share, riskMult: d.markets[k].risk_mult })), pnlFrac: frac });
  return h("section", { class: "hero fund-hero", "aria-label": "Fund value and safety brake" }, main,
    h("div", { class: "fund-brake" },
      h("p", { class: "hero-l" }, "Safety brake"),
      h("p", { class: "fund-brake-v" }, braked.length ? chip(`On in ${braked.map((k) => MARKET_LABEL[k]).join(", ")}`, "warn") : chip("Not needed", "ok")),
      h("p", { class: "small" }, ms.filter((k) => d.markets[k].sleeves.some((sl) => sl.key === "trading")).map((k, i) => {
        const dd = d.markets[k].drawdown || 0;
        return [i ? h("br") : null, `${MARKET_LABEL[k]}: `, dd > 0.0005 ? h("span", { class: "pl pl-down" }, h("span", { class: "pl-arrow", "aria-hidden": "true" }, "▼"), ` Down ${pct(dd, 1)} from its highest value`) : "at its highest value so far"];
      })),
      h("p", { class: "small muted" }, braked.length
        ? "After a loss the fund makes new trades smaller in that market until it recovers. Selling is never limited."
        : "After a 5% fall from a market's high, the fund makes new trades smaller until it recovers. Selling is never limited.")));
}

function marketCard(k, m) {
  return h("a", { href: `#/market/${k}`, class: "mcard" },
    h("span", { class: "mcard-n" }, MARKET_LABEL[k], m.risk_mult < 0.999 ? chip(`${pct(m.risk_mult, 0)} size`, "warn") : null),
    h("span", { class: "mcard-v num" }, tickEl("fund:" + k, m.nav, (v) => cash(v, m.currency))),
    h("span", { class: "mcard-pl" }, plEl(m.pnl, m.currency, m.net_contributed > 0 ? m.pnl / m.net_contributed : null)),
    h("span", { class: "mcard-d" }, isNum(m.share) ? `${pct(m.share, 0)} of the fund` : "Not in the total (no rate)"),
    h("span", { class: "mcard-go" }, "Open ›"));
}

function sleeveRow(sl, m) {
  const w = Math.max(0, Math.min(1, sl.weight || 0));
  const t = isNum(sl.target) ? Math.max(0, Math.min(1, sl.target)) : null;
  let word = "No target yet";
  if (t !== null) {
    const gap = sl.weight - sl.target;
    word = Math.abs(gap) <= (m.split_band || 0.03) ? "On target" : gap > 0 ? `${pct(gap, 1)} over target` : `${pct(-gap, 1)} under target`;
  }
  return h("div", { class: "sleeve" },
    h("div", { class: "sleeve-h" }, h("span", { class: "sleeve-n" }, sl.label),
      h("span", { class: "sleeve-v num" }, cash(sl.equity, m.currency), h("span", { class: "muted" }, ` · ${pct(sl.weight, 0)}`))),
    h("div", { class: "sleeve-bar", role: "img", "aria-label": `${sl.label}: ${pct(sl.weight, 0)} now${t !== null ? `, target ${pct(t, 0)}` : ""}` },
      h("div", { class: ["sleeve-fill", "sl-" + sl.key], style: { width: (w * 100).toFixed(1) + "%" } }),
      t !== null ? h("span", { class: "sleeve-target", style: { left: (t * 100).toFixed(1) + "%" }, title: `target ${pct(t, 0)}` }) : null),
    h("p", { class: "small muted" }, word, sl.key === "trading" && sl.lab_equity > 0 ? ` · includes ${cash(sl.lab_equity, m.currency)} in the Lab` : ""));
}

function splitText(m) {
  const cfg = m.config || {};
  if (cfg.mode === "off") return "You switched automatic steering off for this market. The split stays as it is.";
  if (cfg.mode === "custom") return `You chose your own split: ${pct(cfg.custom_trading_weight, 0)} for short-term trading. The fund moves spare cash toward it, a little each week.`;
  return "Automatic: the fund starts from your setup split and leans toward whichever side has been doing better, a little each week, using spare cash only. It never sells to rebalance.";
}

function settingsForm(k, m) {
  const cfg = { ...(m.config || {}) };
  const mode = h("select", { id: `fm-${k}` },
    [["auto", "Automatic (recommended)"], ["custom", "My own split"], ["off", "Off: keep the split as it is"]].map(([v, l]) => h("option", { value: v, selected: cfg.mode === v }, l)));
  const weight = h("input", { id: `fw-${k}`, type: "number", min: "10", max: "60", step: "1",
    value: String(Math.round((cfg.custom_trading_weight ?? m.sleeves.find((s) => s.key === "trading")?.weight ?? 0.3) * 100)) });
  const wrapW = h("div", { class: "field", hidden: cfg.mode !== "custom" }, h("label", { for: `fw-${k}` }, "Short-term trading share (%)"), weight,
    h("p", { class: "help" }, "Between 10% and 60%."));
  mode.addEventListener("change", () => { wrapW.hidden = mode.value !== "custom"; });
  const brake = h("select", { id: `fb-${k}` },
    [["auto", "On (recommended)"], ["off", "Off"]].map(([v, l]) => h("option", { value: v, selected: cfg.brake === v }, l)));
  const err = h("p", { class: "field-err", "aria-live": "polite" });
  const save = h("button", { type: "button", class: "btn btn-primary" }, "Save");
  save.addEventListener("click", async () => {
    const next = { ...cfg, mode: mode.value, brake: brake.value, custom_trading_weight: mode.value === "custom" ? Number(weight.value) / 100 : null };
    save.disabled = true;
    try {
      await api.post(`fund/${k}/config`, { config: next, note: "fund page" });
      editing[k] = false;
      toast(`${MARKET_LABEL[k]} fund settings saved.`);
      store.refresh();
    } catch (e) {
      err.textContent = e.message || "Could not save.";
      save.disabled = false;
    }
  });
  return h("div", { class: "fund-form" },
    h("div", { class: "field" }, h("label", { for: `fm-${k}` }, "How the split is steered"), mode), wrapW,
    h("div", { class: "field" }, h("label", { for: `fb-${k}` }, "Safety brake after a loss"), brake), err,
    h("p", { class: "fund-actions" }, save, h("button", { type: "button", class: "btn btn-ghost", onclick: () => { editing[k] = false; store.refresh(); } }, "Cancel")));
}

function splitPanel(k, m) {
  const both = m.sleeves.some((sl) => sl.key === "investing") && m.sleeves.some((sl) => sl.key === "trading");
  if (!both) {
    const only = m.sleeves[0];
    return panel(`${MARKET_LABEL[k]}: how the money is split`, { id: "fund-split-" + k, meta: chip(only && only.key === "trading" ? "Trading only" : "Investing only") },
      only ? sleeveRow(only, m) : null,
      h("p", { class: "small muted" }, only && only.key === "trading"
        ? "Only short-term trading here, so there is nothing to split. The safety brake still slows new trades after a loss."
        : "Only long-term investing here, so there is nothing to split. The safety brake only slows short-term trading, so it does not apply."),
      only && only.key === "trading" ? h("div", { class: "fund-brake-row" }, brakeMeter(m), h("p", { class: "small" }, brakeWords(m).text)) : null);
  }
  const b = brakeWords(m);
  return panel(`${MARKET_LABEL[k]}: how the money is split`, {
    id: "fund-split-" + k,
    meta: b.chip,
    actions: editing[k] ? null : h("button", { type: "button", class: "btn btn-ghost btn-sm", onclick: () => { editing[k] = true; store.refresh(); } }, "Change"),
  },
  m.sleeves.map((sl) => sleeveRow(sl, m)),
  h("p", { class: "small" }, splitText(m)),
  h("div", { class: "fund-brake-row" }, brakeMeter(m), h("p", { class: "small" }, b.text)),
  editing[k] ? settingsForm(k, m) : null);
}

function statsPanel(d) {
  const ms = MARKETS.filter((k) => d.markets[k]);
  const rows = ms.map((k) => {
    const m = d.markets[k], r = m.returns || {};
    const cell = (v) => {
      if (!isNum(v)) return "—";
      const t = tone(Math.abs(v) < 0.0005 ? 0 : v);
      return h("span", { class: ["pl", t && "pl-" + t] }, h("span", { class: "pl-arrow", "aria-hidden": "true" }, t === "up" ? "▲" : t === "down" ? "▼" : "•"),
        " ", t === "up" ? `Up ${pct(v, 1)}` : t === "down" ? `Down ${pct(-v, 1)}` : "No change");
    };
    return [MARKET_LABEL[k], cell(r.d7), cell(r.d30), cell(r.d90), isNum(m.vol_annual) ? pct(m.vol_annual, 0) : "—",
      isNum(m.sharpe) ? num(m.sharpe, 2) : h("span", { class: "muted", title: `Shown after ${m.sharpe_min_days} days of history` }, "—"),
      pct(m.gross, 0), pct(m.cash, 0)];
  });
  const notes = ms.map((k) => d.markets[k].history_note ? `${MARKET_LABEL[k]}: ${d.markets[k].history_note}` : null).filter(Boolean);
  return panel("Results and exposure", { id: "fund-stats" },
    table([{ label: "Market" }, { label: "7 days", num: true }, { label: "30 days", num: true }, { label: "90 days", num: true },
      { label: "Swings (a year)", num: true }, { label: "Return per risk", num: true }, { label: "Invested", num: true }, { label: "Cash", num: true }],
    rows, { rowHeader: true, caption: "Results and exposure by market" }),
    h("p", { class: "small muted" }, "Returns leave out money you added or took out. “Return per risk” (Sharpe) needs about two months of history before it means anything."),
    notes.map((n) => h("p", { class: "small hist-note" }, n)));
}

const ICON = { move: "M3 7h11m0 0l-3-3m3 3l-3 3M17 13H6m0 0l3-3m-3 3l3 3", brake: "M10 2.5a7.5 7.5 0 100 15 7.5 7.5 0 000-15zM6 10h8", hold: "M7 4v12M13 4v12" };

function decisionsPanel(d) {
  const list = (d.decisions || []).slice(0, 12);
  return panel("What the fund decided", { id: "fund-decisions" },
    list.length ? h("ul", { class: "feed" }, list.map((x) => {
      const kind = x.kind === "fund_brake" ? "brake" : x.moved ? "move" : "hold";
      const text = x.text || "No explanation stored.";
      return h("li", { class: "feed-fund-" + kind },
        h("span", { class: "feed-ic" }, s("svg", { viewBox: "0 0 20 20", class: "ic", "aria-hidden": "true" }, s("path", { d: ICON[kind] }))),
        h("a", { href: `#/decision/${x.id}`, class: "feed-body", "aria-label": `${text}. Open the full explanation.` },
          h("span", { class: "feed-x" }, text),
          h("span", { class: "feed-m" }, `${MARKET_LABEL[x.market] || x.market} · ${kind === "brake" ? "Safety brake" : kind === "move" ? "Moved money" : "Held"} · `,
            h("time", { datetime: isNum(x.at) ? new Date(x.at * 1000).toISOString() : null, title: utc(x.at) }, dayTime(x.at)))));
    }))
      : empty("No fund decisions yet", "The fund checks each market's split once a week and the safety brake every hour. Its decisions show up here."));
}

function chartPanel(d) {
  const c = d.consolidated;
  const series = (c.series || []).map((p) => [p.day, p.nav, null]);
  return panel("Fund value", { id: "fund-chart", meta: h("span", { class: "small muted" }, "one point a day") },
    equityChart(series, c.currency, { height: 220, lineLabel: "fund value" }));
}

export const fundView = {
  title: "Fund",
  load: () => api.get("fund"),
  render(d) {
    const root = h("div", { class: "view" });
    root.appendChild(pageHead());
    const ms = MARKETS.filter((k) => d.markets && d.markets[k]);
    if (!ms.length) {
      root.appendChild(empty("No money in the fund yet", "Set up a market first. The fund starts steering once both investing and trading have money."));
      return root;
    }
    root.appendChild(hero(d));
    root.appendChild(h("section", { class: "mcards", "aria-label": "Markets" }, ms.map((k) => marketCard(k, d.markets[k]))));
    for (const k of ms) root.appendChild(splitPanel(k, d.markets[k]));
    root.appendChild(decisionsPanel(d));
    root.appendChild(statsPanel(d));
    root.appendChild(chartPanel(d));
    return root;
  },
};

