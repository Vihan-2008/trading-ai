// DOM, formatting and API helpers. All untrusted text goes through textContent or setAttribute;
// nothing here (or anywhere in the GUI) assigns to innerHTML.

const SVG_NS = "http://www.w3.org/2000/svg";

function append(el, children) {
  for (const c of children) {
    if (c === null || c === undefined || c === false || c === true) continue;
    if (Array.isArray(c)) append(el, c);
    else if (c instanceof Node) el.appendChild(c);
    else el.appendChild(document.createTextNode(String(c)));
  }
}

function setAttrs(el, attrs) {
  if (!attrs) return;
  for (const [k, v] of Object.entries(attrs)) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") el.setAttribute("class", Array.isArray(v) ? v.filter(Boolean).join(" ") : v);
    else if (k === "style" && typeof v === "object") Object.assign(el.style, v);
    else if (k === "dataset") Object.assign(el.dataset, v);
    else if (k.startsWith("on") && typeof v === "function") el.addEventListener(k.slice(2), v);
    else if (k === "value" && "value" in el && !(el instanceof SVGElement)) el.value = v;
    else if (k === "checked" || k === "selected" || k === "disabled" || k === "open") {
      el[k] = !!v;
      if (v) el.setAttribute(k, "");
    } else el.setAttribute(k, v === true ? "" : String(v));
  }
}

/** h(tag, attrs, ...children): HTML element builder. */
export function h(tag, attrs, ...children) {
  const el = document.createElement(tag);
  setAttrs(el, attrs);
  append(el, children);
  return el;
}

/** s(tag, attrs, ...children): SVG element builder. */
export function s(tag, attrs, ...children) {
  const el = document.createElementNS(SVG_NS, tag);
  setAttrs(el, attrs);
  append(el, children);
  return el;
}

// ------------------------------------------------------------------ motion
const reduceMotion = () => matchMedia("(prefers-reduced-motion: reduce)").matches;
const lastShown = new Map();

/**
 * A number that animates: counts up once when its page opens (html[data-enter], see app.js) and
 * flashes an underline when a later refresh changes it. The text always ends on fmt(value).
 */
export function tickEl(key, value, fmtFn, cls) {
  const el = h("span", { class: ["num", cls] }, fmtFn(value));
  if (!isNum(value)) return el;
  const prev = lastShown.get(key);
  lastShown.set(key, value);
  requestAnimationFrame(() => {
    if (!el.isConnected || reduceMotion()) return;
    if (document.documentElement.hasAttribute("data-enter")) {
      const t0 = performance.now(), D = 700, from = isNum(prev) && prev !== value ? prev : 0;
      const step = (t) => {
        const k = Math.min(1, (t - t0) / D), e = 1 - Math.pow(1 - k, 3);
        el.textContent = fmtFn(k < 1 ? from + (value - from) * e : value);
        if (k < 1) requestAnimationFrame(step);
      };
      requestAnimationFrame(step);
    } else if (isNum(prev) && prev !== value) {
      el.classList.add("ticked", value > prev ? "ticked-up" : "ticked-down");
      roll(el, fmtFn(prev), fmtFn(value));
    }
  });
  if (isNum(prev) && prev !== value) ticks.changed += 1;
  return el;
}

/** How many tickEl numbers changed since app.js last reset it (wakes an idle Fund Core). */
export const ticks = { changed: 0 };

// The characters that changed roll in (up for a rise, down for a fall); the rest stay still. Screen readers get
// the whole number once, and after the roll the element goes back to plain text.
function roll(el, before, after) {
  const off = before.length - after.length;
  const vis = h("span", { "aria-hidden": "true" });
  let n = 0;
  for (let i = 0; i < after.length; i++) {
    const j = i + off;
    if (j < 0 || before[j] !== after[i]) {
      const d = h("span", { class: "dg" }, after[i]);
      d.style.setProperty("--i", String(Math.min(n++, 6)));
      vis.appendChild(d);
    } else vis.appendChild(document.createTextNode(after[i]));
  }
  el.replaceChildren(h("span", { class: "sr-only" }, after), vis);
  setTimeout(() => { if (el.isConnected) el.textContent = after; }, 1300);
}

export function clear(el) {
  while (el.firstChild) el.removeChild(el.firstChild);
  return el;
}

/** External link, only for http(s) URLs. Anything else renders as plain text. */
export function extLink(url, text) {
  if (typeof url === "string" && /^https?:\/\//i.test(url)) {
    return h("a", { href: url, target: "_blank", rel: "noopener noreferrer nofollow", class: "ext" }, text || url);
  }
  return h("span", null, text || "");
}

// ------------------------------------------------------------------ formatting
const nf = new Map();
function fmt(min, max) {
  const k = min + ":" + max;
  if (!nf.has(k)) nf.set(k, new Intl.NumberFormat("en-US", { minimumFractionDigits: min, maximumFractionDigits: max }));
  return nf.get(k);
}

export const isNum = (v) => typeof v === "number" && Number.isFinite(v);

export function num(v, d = 2, dmin = d) {
  return isNum(v) ? fmt(dmin, d).format(v) : "—";
}

/** Price with sensible precision for its magnitude. */
export function price(v) {
  if (!isNum(v)) return "—";
  const a = Math.abs(v);
  return a >= 1000 ? num(v, 2) : a >= 1 ? num(v, 4, 2) : num(v, 6, 2);
}

export function qty(v) {
  if (!isNum(v)) return "—";
  return num(v, Math.abs(v) >= 100 ? 2 : 6, 0);
}

export function money(v, cur, d = 2) {
  if (!isNum(v)) return "—";
  return num(v, d) + (cur ? " " + cur : "");
}

export function signed(v, d = 2) {
  if (!isNum(v)) return "—";
  return (v > 0 ? "+" : v < 0 ? "−" : "") + num(Math.abs(v), d);
}

/** Fraction → percent string. */
export function pct(v, d = 2) {
  return isNum(v) ? num(v * 100, d) + "%" : "—";
}

export function signedPct(v, d = 2) {
  return isNum(v) ? signed(v * 100, d) + "%" : "—";
}

export function tone(v) {
  return !isNum(v) || Math.abs(v) < 1e-9 ? "" : v > 0 ? "up" : "down";
}

const pad = (n) => String(n).padStart(2, "0");

/** Local date-time, e.g. 2026-11-13 14:05. */
export function dt(ts) {
  if (!isNum(ts)) return "—";
  const d = new Date(ts * 1000);
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

export function utc(ts) {
  if (!isNum(ts)) return "—";
  const d = new Date(ts * 1000);
  return `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())} ${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())} UTC`;
}

export function clock(ms) {
  const d = new Date(ms);
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

export function dur(sec) {
  if (!isNum(sec)) return "—";
  sec = Math.abs(sec);
  if (sec < 60) return `${Math.round(sec)} s`;
  if (sec < 3600) return `${Math.round(sec / 60)} min`;
  if (sec < 86400) {
    const hh = Math.floor(sec / 3600), mm = Math.round((sec % 3600) / 60);
    return mm ? `${hh} h ${mm} min` : `${hh} h`;
  }
  const dd = Math.floor(sec / 86400), hh = Math.round((sec % 86400) / 3600);
  return hh ? `${dd} d ${hh} h` : `${dd} d`;
}

export function ago(ts, now = Date.now() / 1000) {
  if (!isNum(ts)) return "—";
  const d = now - ts;
  return d >= 0 ? `${dur(d)} ago` : `in ${dur(-d)}`;
}

export function until(ts, now = Date.now() / 1000) {
  if (!isNum(ts)) return "—";
  const d = ts - now;
  return d >= 0 ? `in ${dur(d)}` : `${dur(-d)} ago`;
}

/** Element showing a local time, with the UTC time as a tooltip. */
export function timeEl(ts, rel = false) {
  if (!isNum(ts)) return h("span", { class: "muted" }, "—");
  return h("time", { datetime: new Date(ts * 1000).toISOString(), title: utc(ts), class: "num" }, rel ? ago(ts) : dt(ts));
}

export const humanize = (s) => String(s ?? "").replace(/_/g, " ");

export const BOOK_LABEL = { investing: "Investing", trading: "Trading" };
export const MARKET_LABEL = { crypto: "Crypto", us: "US stocks", in: "India" };
export const MODE_PLAIN = { investing: "Long-term investing", trading: "Short-term trading" };
const CUR_SIGN = { USD: "$", INR: "₹" };

/** Money with its currency sign: $1,234.56 / ₹346,902. Large rupee amounts drop the paise. */
export function cash(v, cur, d) {
  if (!isNum(v)) return "—";
  const digits = d ?? (cur === "INR" && Math.abs(v) >= 1000 ? 0 : 2);
  const sign = CUR_SIGN[cur];
  return (v < 0 ? "−" : "") + (sign ? sign + num(Math.abs(v), digits) : num(Math.abs(v), digits) + (cur ? " " + cur : ""));
}

/** BTC/USD -> BTC, US:AAPL -> AAPL, NSE:INFY -> INFY. */
export const shortSym = (sym) => String(sym ?? "").replace(/^US:|^NSE:/, "").replace(/\/USD$/, "");

/** "Up $12.30 (+0.4%)" / "Down $4.10 (−0.1%)" / "No change": direction in words, never colour alone. */
export function upDown(v, cur, frac) {
  if (!isNum(v)) return "—";
  const flat = Math.abs(v) < 0.005;
  const p = isNum(frac) ? ` (${signedPct(frac)})` : "";
  return flat ? "No change" : `${v > 0 ? "Up" : "Down"} ${cash(Math.abs(v), cur)}${p}`;
}

/** Element for a profit/loss figure: arrow + words + colour. */
export function plEl(v, cur, frac, cls) {
  const t = tone(v);
  return h("span", { class: ["pl", t && "pl-" + t, cls] },
    h("span", { class: "pl-arrow", "aria-hidden": "true" }, t === "up" ? "▲" : t === "down" ? "▼" : "•"), " ", upDown(v, cur, frac));
}

/** Friendly day + time: "Today 14:05", "Tomorrow 11:00", "Mon 23 Nov, 11:00". */
export function dayTime(ts) {
  if (!isNum(ts)) return "—";
  const d = new Date(ts * 1000), n = new Date();
  const day0 = (x) => new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime();
  const diff = Math.round((day0(d) - day0(n)) / 86400000);
  const hm = `${pad(d.getHours())}:${pad(d.getMinutes())}`;
  if (diff === 0) return `Today ${hm}`;
  if (diff === 1) return `Tomorrow ${hm}`;
  if (diff === -1) return `Yesterday ${hm}`;
  const wd = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"][d.getDay()];
  const mo = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"][d.getMonth()];
  return `${wd} ${d.getDate()} ${mo}, ${hm}`;
}
export const MARKET_TZ = { crypto: "UTC", us: "New York time", in: "India time" };
export const FILL_MODEL = {
  crypto: "Kraken order book (simulated walk)",
  us: "IEX quote (single venue) + slippage",
  in: "NSE official close, post-close session",
};
export const CURRENCY = { crypto: "USD", us: "USD", in: "INR" };

export function bookName(id) {
  const [mode, market] = String(id || "").split(":");
  return `${MARKET_LABEL[market] || market || "?"} ${(BOOK_LABEL[mode] || mode || "").toLowerCase()}`;
}

/** Remembers which <details> the user opened, so the 10 s refresh does not snap them shut. */
const openSet = new Set();
export function keep(key, summary, ...children) {
  return h("details", { class: "more", dataset: { k: key }, open: openSet.has(key),
    ontoggle: (e) => { if (e.target.open) openSet.add(key); else openSet.delete(key); } },
    h("summary", null, summary), h("div", { class: "more-b" }, children));
}

export function uuid() {
  try {
    if (crypto.randomUUID) return crypto.randomUUID();
  } catch { /* not a secure context */ }
  const b = new Uint8Array(16);
  crypto.getRandomValues(b);
  return Array.from(b, (x) => x.toString(16).padStart(2, "0")).join("");
}

// ------------------------------------------------------------------ API
export class ApiError extends Error {
  constructor(status, errors, network = false) {
    super(errors.join("; "));
    this.status = status;
    this.errors = errors;
    this.network = network;
  }
}

function errorsFrom(status, body) {
  const d = body && body.detail;
  if (d && Array.isArray(d.errors)) return d.errors.map((e) => String(e).replace(/^: (Value error, )?/, ""));
  if (typeof d === "string") return [d];
  if (Array.isArray(d)) return d.map((e) => `${(e.loc || []).slice(1).join(".")}: ${e.msg}`);
  return [`request failed (HTTP ${status})`];
}

async function request(url, opts = {}) {
  const ctl = new AbortController();
  const t = setTimeout(() => ctl.abort(), 15000);
  let r;
  try {
    r = await fetch(url, { ...opts, signal: ctl.signal, credentials: "same-origin", cache: "no-store" });
  } catch {
    throw new ApiError(0, ["the server did not answer"], true);
  } finally {
    clearTimeout(t);
  }
  let body = null;
  try {
    body = await r.json();
  } catch { /* not JSON */ }
  if (!r.ok) throw new ApiError(r.status, errorsFrom(r.status, body), r.status >= 500);
  return body;
}

/** Path segments may contain "/" or ":" (BTC/USD, US:AAPL); encode each one. */
export function encPath(sym) {
  return String(sym).split("/").map(encodeURIComponent).join("/");
}

export const api = {
  get: (path) => request("/api/v2/" + path),
  getRaw: (url) => request(url),
  post: (path, body) =>
    request("/api/v2/" + path, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Trading-AI": "1" },
      body: JSON.stringify(body ?? {}),
    }),
  put: (path, body) =>
    request("/api/v2/" + path, {
      method: "PUT",
      headers: { "Content-Type": "application/json", "X-Trading-AI": "1" },
      body: JSON.stringify(body ?? {}),
    }),
  del: (path) => request("/api/v2/" + path, { method: "DELETE", headers: { "X-Trading-AI": "1" } }),
};

// ------------------------------------------------------------------ small UI atoms
/** After a dialog closes and the view refreshes: focus the page heading (again, once the re-render replaced it). */
export function focusHeading() {
  const put = () => {
    const h1 = document.querySelector("#main h1");
    if (h1) { h1.setAttribute("tabindex", "-1"); h1.focus(); }
  };
  put();
  // The view re-renders after a refresh and replaces the heading: put focus back once it has.
  setTimeout(() => { if (document.activeElement === document.body) put(); }, 400);
}

export function chip(text, kind = "", title) {
  return h("span", { class: ["chip", kind && "chip-" + kind], title }, text);
}

export function statusChip(status) {
  const k = { active: "ok", ok: "ok", executed: "ok", filled: "ok", applied: "ok", decided: "info",
    paused: "warn", deferred: "warn", pending: "info", skipped: "muted", expired: "muted", cancelled: "muted",
    rejected: "bad", failed: "bad", running: "info", disabled: "muted", halted: "bad", error: "bad", degraded: "warn" }[status] || "";
  return chip(humanize(status || "unknown"), k);
}

export function paperBadge() {
  return h("span", { class: "tag tag-paper", title: "Simulated fill. No real order was placed." }, "PAPER");
}

export function skeleton(rows = 4) {
  return h("div", { class: "skeleton", "aria-busy": "true", "aria-label": "Loading" },
    Array.from({ length: rows }, () => h("div", { class: "sk-row" })));
}

export function empty(title, text) {
  return h("div", { class: "empty" }, h("p", { class: "empty-title" }, title), text ? h("p", null, text) : null);
}

export function errorBox(errors, retry) {
  return h("div", { class: "alert alert-bad", role: "alert" },
    h("ul", { class: "errs" }, (Array.isArray(errors) ? errors : [errors]).map((e) => h("li", null, String(e)))),
    retry ? h("button", { type: "button", class: "btn btn-sm", onclick: retry }, "Retry") : null);
}

export function staleBadge(ts, label = "stale") {
  return h("span", { class: "tag tag-stale", title: isNum(ts) ? `last price ${utc(ts)}` : "no price yet" },
    isNum(ts) ? `${label} · ${dur(Date.now() / 1000 - ts)}` : `${label} · no price`);
}

/** A table. cols: [{label, num?, cls?}], rows: arrays of cells; rowAttrs(i) adds per-row attributes. */
export function table(cols, rows, opts = {}) {
  return h("div", { class: "tbl-wrap" },
    h("table", { class: ["tbl", opts.cls] },
      opts.caption ? h("caption", { class: "sr-only" }, opts.caption) : null,
      h("thead", null, h("tr", null, cols.map((c) => h("th", { scope: "col", class: [c.num && "n", c.cls] }, c.label)))),
      h("tbody", null, rows.map((r, i) => r instanceof Node ? r : h("tr", opts.rowAttrs ? opts.rowAttrs(i) : null,
        r.map((cell, j) => h(j === 0 && opts.rowHeader ? "th" : "td",
          { class: [cols[j] && cols[j].num && "n", cols[j] && cols[j].cls], scope: j === 0 && opts.rowHeader ? "row" : null }, cell))))),
      opts.foot ? h("tfoot", null, opts.foot) : null));
}

/** A table row that navigates on click / Enter. */
export function linkRow(href, cells, cols, label) {
  return h("tr", { class: "row-link", tabindex: "0", dataset: { href, k: "row:" + href }, "aria-label": label || null },
    cells.map((cell, j) => h("td", { class: [cols[j] && cols[j].num && "n", cols[j] && cols[j].cls] }, cell)));
}

export function panel(title, opts, ...children) {
  opts = opts || {};
  return h("section", { class: ["panel", opts.cls], "aria-labelledby": opts.id ? opts.id + "-h" : null, id: opts.id || null },
    title ? h("header", { class: "panel-h" },
      h("h2", { id: opts.id ? opts.id + "-h" : null }, title),
      opts.meta ? h("div", { class: "panel-meta" }, opts.meta) : null,
      opts.actions ? h("div", { class: "panel-actions" }, opts.actions) : null) : null,
    h("div", { class: "panel-b" }, children));
}

export function meter(value, max, opts = {}) {
  const frac = isNum(value) && isNum(max) && max > 0 ? Math.max(0, Math.min(1, value / max)) : 0;
  const cls = frac >= 1 ? "full" : frac >= (opts.warnAt ?? 0.75) ? "warn" : "";
  return h("div", { class: "meter-wrap" },
    h("div", { class: ["meter", cls], role: "meter", "aria-valuemin": "0", "aria-valuemax": String(max ?? 0),
      "aria-valuenow": String(value ?? 0), "aria-label": opts.label || null },
      h("div", { class: "meter-fill", style: { width: (frac * 100).toFixed(1) + "%" } }),
      isNum(opts.reserved) && isNum(max) && max > 0
        ? h("div", { class: "meter-res", style: { left: (frac * 100).toFixed(1) + "%", width: (Math.min(1 - frac, opts.reserved / max) * 100).toFixed(1) + "%" } })
        : null),
    opts.text ? h("span", { class: "meter-t num" }, opts.text) : null);
}

export function kv(pairs) {
  return h("dl", { class: "kv" }, pairs.filter(Boolean).map(([k, v]) => [h("dt", null, k), h("dd", null, v)]));
}
