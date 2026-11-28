// Hand-written SVG charts. No libraries. Observed prices are drawn in neutral ink; paper fills in
// green (buy) / red (sell); forecasts only in the dashed violet FORECAST style, and only when fresh.
import { h, s, isNum, price, money, qty, utc, num } from "./dom.js";

const TF_LABEL = { 1: "1m", 5: "5m", 15: "15m", 60: "1h", 240: "4h", 1440: "1d" };
export const tfLabel = (min) => TF_LABEL[min] || `${min}m`;

/** Container that redraws its SVG whenever its width changes. */
function responsive(cls, draw, height) {
  const box = h("div", { class: ["chart", cls], style: height ? { height: height + "px" } : null });
  let last = 0;
  const paint = (w) => {
    if (w < 40 || Math.abs(w - last) < 2) return;
    last = w;
    while (box.firstChild) box.removeChild(box.firstChild);
    box.appendChild(draw(Math.floor(w)));
  };
  if (typeof ResizeObserver !== "undefined") {
    new ResizeObserver((entries) => paint(entries[0].contentRect.width)).observe(box);
  }
  requestAnimationFrame(() => paint(box.clientWidth || 600));
  return box;
}

function niceStep(range, target) {
  const raw = range / Math.max(1, target);
  const mag = Math.pow(10, Math.floor(Math.log10(raw)));
  const r = raw / mag;
  return (r < 1.5 ? 1 : r < 3 ? 2 : r < 7 ? 5 : 10) * mag;
}

function yTicks(lo, hi, n) {
  const step = niceStep(hi - lo || Math.abs(hi) || 1, n);
  const out = [];
  for (let v = Math.ceil(lo / step) * step; v <= hi + 1e-9; v += step) out.push(v);
  return out;
}

const TIME_STEPS = [900, 1800, 3600, 7200, 3 * 3600, 6 * 3600, 12 * 3600, 86400, 2 * 86400, 7 * 86400, 14 * 86400, 30 * 86400];
const p2 = (n) => String(n).padStart(2, "0");

function xTicks(t0, t1, n) {
  const span = Math.max(1, t1 - t0);
  const step = TIME_STEPS.find((st) => span / st <= n) || 60 * 86400;
  const out = [];
  for (let t = Math.ceil(t0 / step) * step; t <= t1; t += step) {
    const d = new Date(t * 1000);
    const midnight = d.getUTCHours() === 0 && d.getUTCMinutes() === 0;
    const label = step >= 86400 || midnight ? `${p2(d.getUTCMonth() + 1)}-${p2(d.getUTCDate())}` : `${p2(d.getUTCHours())}:${p2(d.getUTCMinutes())}`;
    out.push([t, label]);
  }
  return out;
}

function axisPrice(v, span) {
  const d = span >= 100 ? 0 : span >= 1 ? 2 : 4;
  return num(v, d, d);
}

/**
 * Price chart.
 * data = {observed: [[ts,o,h,l,c,v]], interval_min, observed_until, currency, forecast, fills}
 * opts = {onOpen(decision_id), height, allowStaleForecast(false), title}
 */
export function priceChart(data, opts = {}) {
  const obs = (data.observed || []).filter((c) => c.slice(1, 5).every(isNum));
  const iv = (data.interval_min || 60) * 60;
  const fc = data.forecast;
  const fcOk = !!(fc && fc.status === "ok" && (!fc.stale || opts.allowStaleForecast) && Array.isArray(fc.path) && fc.path.length);
  const fills = data.fills || [];
  const cur = data.currency || "";
  const wrap = h("figure", { class: "pchart" });
  const top = h("figcaption", { class: "pchart-cap" },
    h("span", { class: "cap-tf" }, `${tfLabel(data.interval_min)} candles, UTC`),
    h("span", { class: "muted" }, `${data.symbol || ""} · prices in ${cur}`));
  wrap.appendChild(top);
  if (!obs.length) {
    wrap.appendChild(h("div", { class: "empty chart-empty" },
      h("p", { class: "empty-title" }, "No candles yet"),
      h("p", null, `Candles for ${data.symbol || "this symbol"} appear once the market-data service has stored them.`)));
    return wrap;
  }
  const H = opts.height || 300;
  const until = isNum(data.observed_until) ? data.observed_until : obs[obs.length - 1][0] + iv;
  const lastClose = obs[obs.length - 1][4];

  wrap.appendChild(responsive("pchart-svg", (W) => {
    const m = { l: 6, r: 64, t: 18, b: 22 };
    const pw = W - m.l - m.r, ph = H - m.t - m.b;
    const t0 = obs[0][0];
    const t1 = fcOk ? Math.max(until, fc.path[fc.path.length - 1][0]) : Math.max(until, ...fills.map((f) => f.ts || 0));
    let lo = Infinity, hi = -Infinity;
    for (const c of obs) { lo = Math.min(lo, c[3]); hi = Math.max(hi, c[2]); }
    for (const f of fills) if (isNum(f.price)) { lo = Math.min(lo, f.price); hi = Math.max(hi, f.price); }
    if (fcOk) for (const p of fc.path) for (const v of p.slice(1)) if (isNum(v)) { lo = Math.min(lo, v); hi = Math.max(hi, v); }
    const padY = (hi - lo) * 0.08 || Math.abs(hi) * 0.01 || 1;
    lo -= padY; hi += padY;
    const x = (t) => m.l + ((t - t0) / Math.max(1, t1 - t0)) * pw;
    const y = (v) => m.t + (1 - (v - lo) / (hi - lo)) * ph;
    const svg = s("svg", { width: W, height: H, viewBox: `0 0 ${W} ${H}`, role: "img",
      "aria-label": `${data.symbol || ""} ${tfLabel(data.interval_min)} price chart, last close ${price(lastClose)} ${cur}` });

    // grid + price axis (right)
    const g = s("g", { class: "grid" });
    for (const v of yTicks(lo, hi, Math.max(3, Math.floor(ph / 48)))) {
      g.appendChild(s("line", { x1: m.l, x2: m.l + pw, y1: y(v), y2: y(v) }));
      g.appendChild(s("text", { x: W - m.r + 6, y: y(v) + 4, class: "ax" }, axisPrice(v, hi - lo)));
    }
    for (const [t, label] of xTicks(t0, t1, Math.max(2, Math.floor(pw / 90)))) {
      g.appendChild(s("line", { x1: x(t), x2: x(t), y1: m.t, y2: m.t + ph, class: "v" }));
      g.appendChild(s("text", { x: x(t), y: H - 6, class: "ax", "text-anchor": "middle" }, label));
    }
    g.appendChild(s("text", { x: W - 4, y: 11, class: "ax ax-cur", "text-anchor": "end" }, cur));
    svg.appendChild(g);

    // observed: candlesticks when there is room, otherwise a close line
    const cw = (pw * iv) / Math.max(1, t1 - t0);
    const og = s("g", { class: "observed" });
    if (cw >= 3) {
      const bw = Math.max(1, Math.min(14, cw * 0.66));
      for (const [ts, o, hh, l, c] of obs) {
        const cx = x(ts + iv / 2);
        const upc = c >= o;
        og.appendChild(s("line", { x1: cx, x2: cx, y1: y(hh), y2: y(l), class: "wick" }));
        og.appendChild(s("rect", { x: cx - bw / 2, width: bw, y: y(Math.max(o, c)), height: Math.max(1, Math.abs(y(o) - y(c))),
          class: upc ? "c-up" : "c-dn" }));
      }
    } else {
      og.appendChild(s("path", { class: "close-line", d: obs.map((c, i) => `${i ? "L" : "M"}${x(c[0] + iv).toFixed(1)},${y(c[4]).toFixed(1)}`).join("") }));
    }
    svg.appendChild(og);

    // last close
    svg.appendChild(s("line", { x1: m.l, x2: m.l + pw, y1: y(lastClose), y2: y(lastClose), class: "last-line" }));
    svg.appendChild(s("rect", { x: W - m.r + 2, y: y(lastClose) - 8, width: m.r - 4, height: 16, class: "last-box" }));
    svg.appendChild(s("text", { x: W - m.r + 6, y: y(lastClose) + 4, class: "ax last-t" }, axisPrice(lastClose, hi - lo)));

    // forecast (fresh only): boundary, band, mean path
    if (fcOk) {
      const bx = x(until);
      const fg = s("g", { class: "forecast" });
      const pts = fc.path.filter((p) => p.every(isNum));
      const startV = isNum(fc.last_close) ? fc.last_close : lastClose;
      const band = [[until, startV], ...pts.map((p) => [p[0], p[3]])]
        .concat([...pts].reverse().map((p) => [p[0], p[2]]), [[until, startV]]);
      fg.appendChild(s("path", { class: "fc-band", d: band.map((p, i) => `${i ? "L" : "M"}${x(p[0]).toFixed(1)},${y(p[1]).toFixed(1)}`).join("") + "Z" }));
      fg.appendChild(s("path", { class: "fc-mean", d: [[until, startV], ...pts.map((p) => [p[0], p[1]])]
        .map((p, i) => `${i ? "L" : "M"}${x(p[0]).toFixed(1)},${y(p[1]).toFixed(1)}`).join("") }));
      svg.appendChild(fg);
      svg.appendChild(s("line", { x1: bx, x2: bx, y1: m.t - 14, y2: m.t + ph, class: "boundary" }));
      svg.appendChild(s("text", { x: bx, y: m.t - 5, class: "ax boundary-t", "text-anchor": "middle" }, "observed | forecast"));
    }

    // paper fills: focusable markers that open the decision
    const stack = new Map();
    for (const f of fills) {
      if (!isNum(f.price) || !isNum(f.ts)) continue;
      const buy = f.side === "buy";
      const fx = Math.min(m.l + pw, Math.max(m.l, x(f.ts)));
      const key = Math.round(fx / 6) + f.side;
      const n = stack.get(key) || 0;
      stack.set(key, n + 1);
      const fy = y(f.price) + (buy ? 1 : -1) * (6 + n * 11);
      const d = buy ? `M${fx},${fy - 6}L${fx + 6},${fy + 5}L${fx - 6},${fy + 5}Z` : `M${fx},${fy + 6}L${fx + 6},${fy - 5}L${fx - 6},${fy - 5}Z`;
      const label = `Paper ${f.side}${f.side === "sell" && f.effect === "open" ? " short" : f.side === "buy" && f.effect === "close" ? " back" : ""} ${qty(f.qty)} at ${price(f.price)} ${cur}, ${utc(f.ts)}${f.decision_id ? ", open decision " + f.decision_id : ""}`;
      const mk = s("g", { class: ["marker", buy ? "m-buy" : "m-sell"] },
        s("title", null, label),
        s("circle", { cx: fx, cy: fy, r: 11, class: "hit" }),
        s("path", { d }));
      if (f.decision_id && opts.onOpen) {
        mk.setAttribute("tabindex", "0");
        mk.setAttribute("role", "button");
        mk.setAttribute("aria-label", label);
        const go = () => opts.onOpen(f.decision_id);
        mk.addEventListener("click", go);
        mk.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); go(); } });
      }
      svg.appendChild(mk);
    }
    return svg;
  }, H));

  // legend / forecast note, as text so it wraps on small screens
  const legend = h("div", { class: "pchart-legend" },
    h("span", { class: "lg lg-obs" }, "observed"),
    fills.length ? [h("span", { class: "lg lg-buy" }, fills.some((f) => f.effect === "close" && f.side === "buy") ? "paper buy / buy back" : "paper buy"),
      h("span", { class: "lg lg-sell" }, fills.some((f) => f.effect === "open" && f.side === "sell") ? "paper sell / sell short" : "paper sell")] : null);
  if (fcOk) {
    legend.appendChild(h("span", { class: "lg lg-fc" },
      h("span", { class: "tag tag-fc" }, "FORECAST"), ` Kronos ${fc.model} · band: ${fc.range_method || "unspecified"}`));
  }
  wrap.appendChild(legend);
  if (fc && !fcOk) {
    const why = fc.stale ? `the latest forecast was made for the candle closing ${utc(fc.cutoff_ts)}, and newer candles exist`
      : fc.status !== "ok" ? `the forecast run reported “${fc.status}”${fc.error ? ": " + fc.error : ""}` : "it has no path";
    wrap.appendChild(h("p", { class: "note note-fc" }, h("span", { class: "tag tag-fc" }, "FORECAST"), ` unavailable: ${why}. Stale forecasts are never drawn.`));
  }
  return wrap;
}

/** Equity line, with capital additions marked. series = [[ts, equity, net_contributed]] */
export function equityChart(series, currency, opts = {}) {
  const pts = (series || []).filter((p) => isNum(p[0]) && isNum(p[1]));
  const distinct = pts.length ? pts[pts.length - 1][0] - pts[0][0] >= 60 : false;
  const wrap = h("figure", { class: "pchart" },
    h("figcaption", { class: "pchart-cap" }, h("span", { class: "cap-tf" }, "Equity"), h("span", { class: "muted" }, `in ${currency}`)));
  if (pts.length < 2 || !distinct) {
    wrap.appendChild(h("div", { class: "empty chart-empty" }, h("p", { class: "empty-title" }, "Not enough history yet"),
      h("p", null, "The ledger records an equity snapshot regularly; the line appears after the second one.")));
    return wrap;
  }
  const H = opts.height || 200;
  wrap.appendChild(responsive("pchart-svg", (W) => {
    const m = { l: 6, r: 64, t: 18, b: 22 };
    const pw = W - m.l - m.r, ph = H - m.t - m.b;
    const t0 = pts[0][0], t1 = pts[pts.length - 1][0];
    let lo = Infinity, hi = -Infinity;
    for (const p of pts) { lo = Math.min(lo, p[1], isNum(p[2]) ? p[2] : p[1]); hi = Math.max(hi, p[1], isNum(p[2]) ? p[2] : p[1]); }
    const pad = (hi - lo) * 0.1 || Math.abs(hi) * 0.005 || 1;
    lo -= pad; hi += pad;
    const x = (t) => m.l + ((t - t0) / (t1 - t0)) * pw;
    const y = (v) => m.t + (1 - (v - lo) / (hi - lo)) * ph;
    const svg = s("svg", { width: W, height: H, viewBox: `0 0 ${W} ${H}`, role: "img",
      "aria-label": `Equity from ${money(pts[0][1], currency)} to ${money(pts[pts.length - 1][1], currency)}` });
    const g = s("g", { class: "grid" });
    for (const v of yTicks(lo, hi, Math.max(3, Math.floor(ph / 44)))) {
      g.appendChild(s("line", { x1: m.l, x2: m.l + pw, y1: y(v), y2: y(v) }));
      g.appendChild(s("text", { x: W - m.r + 6, y: y(v) + 4, class: "ax" }, axisPrice(v, hi - lo)));
    }
    for (const [t, label] of xTicks(t0, t1, Math.max(2, Math.floor(pw / 90)))) {
      g.appendChild(s("text", { x: x(t), y: H - 6, class: "ax", "text-anchor": "middle" }, label));
    }
    g.appendChild(s("text", { x: W - 4, y: 11, class: "ax ax-cur", "text-anchor": "end" }, currency));
    svg.appendChild(g);
    const path = (idx) => pts.map((p, i) => `${i ? "L" : "M"}${x(p[0]).toFixed(1)},${y(p[idx]).toFixed(1)}`).join("");
    if (pts.every((p) => isNum(p[2]))) svg.appendChild(s("path", { d: path(2), class: "contrib-line" }));
    const base = (m.t + ph).toFixed(1);
    svg.appendChild(s("path", { d: `${path(1)}L${x(t1).toFixed(1)},${base}L${x(t0).toFixed(1)},${base}Z`, class: "eq-area" }));
    svg.appendChild(s("path", { d: path(1), class: "eq-line", pathLength: "1" }));
    for (let i = 1; i < pts.length; i++) {
      const dc = (pts[i][2] ?? 0) - (pts[i - 1][2] ?? 0);
      if (Math.abs(dc) > 1e-6) {
        const cx = x(pts[i][0]), cy = y(pts[i][1]);
        svg.appendChild(s("g", { class: "contrib-mk" }, s("title", null, `capital ${dc > 0 ? "added" : "removed"}: ${money(Math.abs(dc), currency)}`),
          s("path", { d: `M${cx},${cy - 5}L${cx + 5},${cy}L${cx},${cy + 5}L${cx - 5},${cy}Z` })));
      }
    }
    return svg;
  }, H));
  const flows = pts.every((p) => isNum(p[2]));
  wrap.appendChild(h("div", { class: "pchart-legend" }, h("span", { class: "lg lg-eq" }, opts.lineLabel || "equity"),
    flows ? h("span", { class: "lg lg-contrib" }, "capital added (not profit)") : null,
    flows ? h("span", { class: "lg lg-mk" }, "contribution or withdrawal") : null));
  return wrap;
}

function dateTicks(t0, t1, n) {
  const days = (t1 - t0) / 86400;
  if (days < 62) return xTicks(t0, t1, n);
  const every = [1, 2, 3, 6, 12].find((k) => days / (30.4 * k) <= n) || 12;
  const out = [];
  const d = new Date(t0 * 1000);
  let y = d.getUTCFullYear(), mo = d.getUTCMonth() + 1;
  for (;;) {
    if (mo > 11) { y += 1; mo -= 12; }
    const t = Date.UTC(y, mo, 1) / 1000;
    if (t > t1) break;
    if (mo % every === 0) out.push([t, every === 12 ? String(y) : `${y}-${p2(mo + 1)}`]);
    mo += 1;
  }
  return out;
}

/**
 * Lines on shared axes, with optional shaded bands.
 * series = [{label, cls, lg, pts: [[x, y]]}]; bands = [{cls, lo: [[x, y]], hi: [[x, y]]}]
 * opts = {title, sub, height, time (x are unix seconds), yFmt, xFmt, label, bands}
 */
export function lineChart(series, opts = {}) {
  const bands = opts.bands || [];
  const ok = (p) => isNum(p[0]) && isNum(p[1]);
  const all = series.flatMap((sr) => sr.pts).concat(bands.flatMap((b) => b.lo.concat(b.hi))).filter(ok);
  const wrap = h("figure", { class: "pchart" }, opts.title ? h("figcaption", { class: "pchart-cap" },
    h("span", { class: "cap-tf" }, opts.title), opts.sub ? h("span", { class: "muted" }, opts.sub) : null) : null);
  if (all.length < 2) {
    wrap.appendChild(h("div", { class: "empty chart-empty" }, h("p", { class: "empty-title" }, "Nothing to draw")));
    return wrap;
  }
  const H = opts.height || 220;
  const yFmt = opts.yFmt || ((v) => num(v, 2));
  const xFmt = opts.xFmt || ((v) => num(v, 0));
  wrap.appendChild(responsive("pchart-svg", (W) => {
    const m = { l: 6, r: 64, t: 14, b: 22 };
    const pw = W - m.l - m.r, ph = H - m.t - m.b;
    let x0 = Infinity, x1 = -Infinity, lo = Infinity, hi = -Infinity;
    for (const p of all) { x0 = Math.min(x0, p[0]); x1 = Math.max(x1, p[0]); lo = Math.min(lo, p[1]); hi = Math.max(hi, p[1]); }
    if (x1 === x0) x1 = x0 + 1;
    const pad = (hi - lo) * 0.08 || Math.abs(hi) * 0.01 || 1;
    lo -= pad; hi += pad;
    const x = (t) => m.l + ((t - x0) / (x1 - x0)) * pw;
    const y = (v) => m.t + (1 - (v - lo) / (hi - lo)) * ph;
    const svg = s("svg", { width: W, height: H, viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": opts.label || opts.title || "chart" });
    const g = s("g", { class: "grid" });
    for (const v of yTicks(lo, hi, Math.max(3, Math.floor(ph / 44)))) {
      g.appendChild(s("line", { x1: m.l, x2: m.l + pw, y1: y(v), y2: y(v) }));
      g.appendChild(s("text", { x: W - m.r + 6, y: y(v) + 4, class: "ax" }, yFmt(v)));
    }
    const nx = Math.max(2, Math.floor(pw / 90));
    const ticks = opts.time ? dateTicks(x0, x1, nx) : yTicks(x0, x1, nx).map((v) => [v, xFmt(v)]);
    for (const [t, label] of ticks) g.appendChild(s("text", { x: x(t), y: H - 6, class: "ax", "text-anchor": "middle" }, label));
    svg.appendChild(g);
    const line = (pts) => pts.filter(ok).map((p, i) => `${i ? "L" : "M"}${x(p[0]).toFixed(1)},${y(p[1]).toFixed(1)}`).join("");
    for (const b of bands) {
      const hiPts = b.hi.filter(ok), loPts = b.lo.filter(ok).slice().reverse();
      if (hiPts.length > 1 && loPts.length > 1) svg.appendChild(s("path", { d: line(hiPts) + line(loPts).replace(/^M/, "L") + "Z", class: b.cls || "lab-band" }));
    }
    for (const sr of series) if (sr.pts.filter(ok).length > 1) svg.appendChild(s("path", { d: line(sr.pts), class: sr.cls || "eq-line" }));
    return svg;
  }, H));
  const lg = series.filter((sr) => sr.label);
  if (lg.length) wrap.appendChild(h("div", { class: "pchart-legend" }, lg.map((sr) => h("span", { class: ["lg", sr.lg] }, sr.label))));
  return wrap;
}
