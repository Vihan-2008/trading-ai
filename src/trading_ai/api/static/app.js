// Paper Desk GUI: hash router, navigation, status pill, polling and keyboard shortcuts.
import { h, s, api, clear, clock, errorBox, skeleton, ticks } from "./dom.js";
import { store, go, closeModal, modalOpen } from "./store.js";
import { homeView, marketView, activityView, settingsView, setTheme } from "./views.js";
import { decisionView, deskView, systemView } from "./advanced.js";
import { renderSetup, setupApplying } from "./setup.js";
import { startTour, tourSeen, tourOpen, endTour } from "./tour.js";
import { popOpen } from "./glossary.js";
import { buildAttention, needsUser } from "./explain.js";
import { labView } from "./lab.js";
import { fundView } from "./fund.js";
import { setCoreLink, pulseCore, afterRender } from "./core.js";
import { liveView, liveBar } from "./live.js";

const POLL_MS = 10000;
const main = document.getElementById("main");
const tabsEl = document.getElementById("tabs");
const statusEl = document.getElementById("status");
const connEl = document.getElementById("conn");
const liveBarEl = document.getElementById("livebar");

// ------------------------------------------------------------------ theme
(function initTheme() {
  let t = null;
  try { t = localStorage.getItem("theme"); } catch { /* storage blocked */ }
  // Night Desk is dark first; "system" follows the device.
  document.documentElement.setAttribute("data-theme", t === "light" || t === "system" ? t : "dark");
  document.getElementById("theme-btn").addEventListener("click", () => {
    const cur = document.documentElement.getAttribute("data-theme");
    const dark = cur === "system" ? matchMedia("(prefers-color-scheme: dark)").matches : cur !== "light";
    setTheme(dark ? "light" : "dark");
  });
})();

// ------------------------------------------------------------------ routing
function parse() {
  const parts = location.hash.replace(/^#\/?/, "").split("/").filter(Boolean).map(decodeURIComponent);
  return { name: parts[0] || "", args: parts.slice(1) };
}

const defaultRoute = (ov) => (!ov || !ov.setup_done ? "#/setup" : "#/home");

function resolve(r, ov) {
  const setupFirst = !ov.setup_done;
  switch (r.name) {
    case "home": case "overview": return setupFirst ? { redirect: "#/setup" } : { view: homeView, params: {} };
    case "fund": return setupFirst ? { redirect: "#/setup" } : { view: fundView, params: {} };
    case "market": return ["crypto", "us", "in"].includes(r.args[0]) ? (setupFirst ? { redirect: "#/setup" } : { view: marketView, params: { market: r.args[0] } }) : null;
    case "decision": return /^\d+$/.test(r.args[0] || "") ? { view: decisionView, params: { id: r.args[0] } } : null;
    case "activity": return { view: activityView, params: {} };
    case "lab": return setupFirst ? { redirect: "#/setup" } : { view: labView, params: {} };
    case "settings": return { view: settingsView, params: { sub: r.args[0] || "" } };
    case "advanced": return { redirect: "#/settings/advanced" };
    case "desk": return { view: deskView, params: {} };      // AI reviewer details (Settings > Advanced)
    case "system": return { view: systemView, params: {} };  // System status (Settings > Advanced)
    case "live": return { view: liveView, params: {} };      // Real money (Settings > Advanced)
    case "setup": return { setup: true };
    case "book": { const m = String(r.args[0] || "").split(":")[1]; return m ? { redirect: `#/market/${m}` } : null; }
    default: return { redirect: defaultRoute(ov) };
  }
}

// ------------------------------------------------------------------ navigation
const NAV_ICON = {
  home: "M3 9.5L10 3l7 6.5V17h-4.5v-4.5h-5V17H3z", fund: "M10 3v7h7A7 7 0 1110 3zM12 2.5A5.5 5.5 0 0117.5 8H12z", crypto: "M10 2.5a7.5 7.5 0 100 15 7.5 7.5 0 000-15zM8 6.5h3a1.75 1.75 0 010 3.5H8zm0 3.5h3.5a1.75 1.75 0 010 3.5H8zM8 5v10",
  us: "M3 16V9m4.5 7V5m4.5 11v-5m4.5 5V3", in: "M3 16h14M4.5 16V8m3.5 8V8m4 8V8m3.5 8V8M3 8l7-4.5L17 8z",
  activity: "M4 5h12M4 10h12M4 15h8", lab: "M8 3h4M9 3v5l-4.5 7.5a1 1 0 00.9 1.5h9.2a1 1 0 00.9-1.5L11 8V3M6.5 12.5h7", settings: "M4 6h7m4 0h1M4 14h1m4 0h7M13 4v4M7 12v4", setup: "M10 3v14M3 10h14",
};
const navIcon = (k) => s("svg", { viewBox: "0 0 20 20", class: "nav-ic", "aria-hidden": "true" }, s("path", { d: NAV_ICON[k] }));

let lastDecisionMarket = null;

function renderTabs(ov) {
  const r = parse();
  const tabs = !ov || !ov.setup_done
    ? [["#/setup", "Get started", "setup", "setup", null], ["#/settings", "Settings", "settings", "settings", null]]
    : [["#/home", "Home", "home", "home", null], ["#/fund", "Fund", "fund", "fund", "Fund overview"],
      ["#/market/crypto", "Crypto", "market/crypto", "crypto", null, "g"], ["#/market/us", "US", "market/us", "us", "US stocks"],
      ["#/market/in", "India", "market/in", "in", "Indian stocks"], ["#/activity", "Activity", "activity", "activity", null, "g"], ["#/lab", "Lab", "lab", "lab", "Strategy Lab"],
      ["#/settings", "Settings", "settings", "settings", null, "g", "tab-settings"]];
  const cur = r.name === "market" ? "market/" + r.args[0] : r.name === "decision" ? (lastDecisionMarket ? "market/" + lastDecisionMarket : "activity")
    : r.name === "overview" || r.name === "" ? "home" : r.name === "desk" || r.name === "system" || r.name === "live" ? "settings" : r.name;
  clear(tabsEl).append(...tabs.map(([href, label, key, ic, aria, group, extra]) =>
    h("a", { href, class: ["tab", extra], "data-g": group ? "" : null, "aria-current": key === cur ? "page" : null, "aria-label": aria },
      navIcon(ic), h("span", null, label))));
}

function renderStatus(ov) {
  if (!ov) { clear(statusEl); return; }
  const x = store.extra || {};
  let cls = "st-ok", text = "All good";
  if (!ov.setup_done) { cls = "st-idle"; text = "Not set up yet"; }
  else {
    const att = buildAttention({ ov, grok: x.grok, status: x.status, strategies: x.strategies, legacyStrategies: x.legacy, live: x.live });
    if (att.some((a) => a.level === "problem")) { cls = "st-bad"; text = "Something is wrong"; }
    else if (needsUser(att)) { cls = "st-warn"; text = "Needs your attention"; }
  }
  const sig = cls + text;
  if (statusEl.dataset.sig === sig && statusEl.firstChild) return;
  clear(statusEl);
  statusEl.dataset.sig = sig;
  // All good: a live (pulsing) dot; a problem: a static "!" (the words carry the meaning, not the motion).
  const glyph = cls === "st-ok" || cls === "st-idle" ? "" : "!";
  statusEl.append(h("a", { href: ov.setup_done ? "#/home" : "#/setup", class: ["st", cls], title: `Updated ${clock(store.overviewAt)}. Opens Home, where anything that needs you is listed.` },
    glyph ? h("span", { class: "st-g", "aria-hidden": "true" }, glyph) : h("span", { class: ["dot", cls === "st-ok" ? "live" : null], "aria-hidden": "true" }), h("span", { class: "st-t" }, text)));
}

// What the Fund Core shows as live: a market is fresh while connected, its session is open and no book in it is
// valued at old prices; it is stopped while any of its books is halted.
function coreLink(ov) {
  const fresh = {}, halted = {};
  for (const k of ["crypto", "us", "in"]) {
    const books = ov ? ov.books.filter((b) => b.market === k) : [];
    halted[k] = books.some((b) => b.halted);
    fresh[k] = !store.offline && !!(ov && ov.markets && ov.markets[k] && ov.markets[k].session_open) && books.every((b) => !b.stale_marks);
  }
  return { offline: store.offline, fresh, halted };
}

function renderConn() {
  clear(connEl);
  connEl.hidden = !store.offline;
  if (store.offline) {
    connEl.append(h("span", null, `Cannot reach the app right now. Trying again every ${POLL_MS / 1000} seconds.`),
      store.overviewAt ? h("span", null, ` Showing what it looked like at ${clock(store.overviewAt)}.`) : null,
      h("button", { type: "button", class: "btn btn-sm", onclick: () => refresh() }, "Try now"));
  }
}

// ------------------------------------------------------------------ render
let routeKey = "";
let seq = 0;
let hasContent = false;
let tourStarted = false;
let tourWanted = false; // Help was pressed on another page: start the tour once Home has drawn

function restoreState(prevKey, prevId) {
  let el = null;
  if (prevKey) el = main.querySelector(`[data-k="${CSS.escape(prevKey)}"]`);
  if (!el && prevId) el = document.getElementById(prevId);
  if (el && main.contains(el)) el.focus({ preventScroll: true });
}

async function refresh() {
  const my = ++seq;
  const r = parse();
  const key = location.hash;
  const routeChanged = key !== routeKey;
  if (routeChanged) { routeKey = key; hasContent = false; }

  // The overview drives the navigation and the status pill on every screen; the small extras feed the
  // "Needs your attention" list (connection state, emergency stops, settings waiting for approval).
  try {
    const [ov, grok, status, strategies, legacy, provider, live] = await Promise.all([
      api.get("overview"), api.get("grok-bot").catch(() => null), api.getRaw("/api/status").catch(() => null),
      api.get("strategies").catch(() => null), api.getRaw("/api/strategies").catch(() => null), api.get("desk/provider").catch(() => null),
      api.get("live").catch(() => null)]);
    if (my !== seq) return;
    store.overview = ov;
    // Real money: keep the last answer when one poll fails, so the bar does not flicker away.
    store.extra = { grok, status, strategies, legacy, provider, live: live || (store.extra && store.extra.live) || null };
    store.overviewAt = Date.now();
    store.offline = false;
  } catch (e) {
    if (my !== seq) return;
    store.offline = true;
  }
  renderConn();
  liveBar(liveBarEl, store.extra && store.extra.live);
  setCoreLink(coreLink(store.overview));
  renderTabs(store.overview);
  renderStatus(store.overview);
  const ov = store.overview;
  if (!ov) {
    if (!hasContent) clear(main).appendChild(errorBox(["The app did not answer. Check that it is running on the computer that hosts it."], () => refresh()));
    return;
  }
  if (!store.limits) store.limits = await api.get("limits").catch(() => null);

  const route = resolve(r, ov);
  if (!route) { clear(main).appendChild(h("div", { class: "view" }, h("h1", null, "Page not found"), h("p", null, "This address does not match a page. "), h("a", { href: defaultRoute(ov), class: "btn" }, "Go to Home"))); return; }
  if (route.redirect) { location.replace(route.redirect); return; }
  if (route.setup) {
    document.title = "Get started · Paper Desk";
    if (routeChanged || setupApplying() || (ov.setup_done && !hasContent)) {
      if (!store.usage) store.usage = await api.get("usage").catch(() => null);
      renderSetup(main, ov);
      hasContent = true;
      if (routeChanged) focusHeading();
    }
    return;
  }
  const { view, params } = route;
  if (params.market) lastDecisionMarket = params.market;
  document.title = `${typeof view.title === "function" ? view.title(params) : view.title} · Paper Desk`;
  if (routeChanged) clear(main).appendChild(skeleton(6));
  let data;
  try {
    data = await view.load(params);
  } catch (e) {
    if (my !== seq) return;
    if (e.network) { store.offline = true; renderConn(); }
    if (!hasContent || e.status === 404) clear(main).appendChild(h("div", { class: "view" }, errorBox(e.status === 404 ? [`Not found: ${(e.errors || []).join("; ")}`] : e.errors || [String(e.message || e)], () => refresh())));
    return;
  }
  if (my !== seq) return;
  if (view === decisionView && data && data.d) lastDecisionMarket = String(data.d.book_id).split(":")[1];
  renderTabs(ov);
  // Do not re-render under a user who is typing in or choosing from a field in the page.
  const ae = document.activeElement;
  // A read-only field with an id (a command to copy) is not typing: re-render, and focus is restored by id.
  if (!routeChanged && ae && main.contains(ae) && /^(INPUT|SELECT|TEXTAREA)$/.test(ae.tagName) && !(ae.readOnly && ae.id)) return;
  if (!routeChanged && (tourOpen() || popOpen())) return;
  if (routeChanged && view !== homeView && tourOpen()) endTour({ seen: false });
  const prevKey = ae && main.contains(ae) ? ae.dataset.k : null;
  const prevId = ae && main.contains(ae) ? ae.id : null;
  let node;
  ticks.changed = 0;
  try { node = view.render(data, params); } catch (err) {
    console.error(err);
    node = h("div", { class: "view" }, errorBox([`This page could not be drawn: ${err.message}`], () => refresh()));
  }
  if (routeChanged) enterMotion();
  main.replaceChildren(node);
  afterRender();
  pulseCore(ticks.changed > 0);
  hasContent = true;
  if (routeChanged) {
    const target = node.dataset && node.dataset.scrollTo ? document.getElementById(node.dataset.scrollTo) : null;
    if (target) { target.scrollIntoView({ block: "start" }); const hd = target.querySelector("h2"); if (hd) { hd.setAttribute("tabindex", "-1"); hd.focus({ preventScroll: true }); } }
    else { window.scrollTo(0, 0); focusHeading(); }
  } else restoreState(prevKey, prevId);
  if (ov.setup_done && view === homeView && !tourOpen() && (tourWanted || (!tourSeen() && !tourStarted))) {
    tourStarted = true;
    tourWanted = false;
    setTimeout(() => { if (!modalOpen()) startTour(); }, 400);
  }
}

// Entrance motion (cards, charts, hero count) runs once per navigation, never on the 10 s poll re-render:
// everything it animates is scoped to html[data-enter], which is set here and cleared a second later.
let enterTimer = 0;
function enterMotion() {
  document.documentElement.dataset.enter = "";
  clearTimeout(enterTimer);
  enterTimer = setTimeout(() => { delete document.documentElement.dataset.enter; }, 1000);
}

function focusHeading() {
  const h1 = main.querySelector("h1");
  if (h1) { h1.setAttribute("tabindex", "-1"); h1.focus({ preventScroll: true }); }
}

store.refresh = refresh;

// ------------------------------------------------------------------ input
main.addEventListener("click", (e) => {
  const row = e.target.closest("tr.row-link");
  if (!row || e.target.closest("a,button,input,select,label,summary")) return;
  go(row.dataset.href);
});

let gPending = 0;
const SHORT = { h: "#/home", o: "#/home", f: "#/fund", a: "#/activity", l: "#/lab", c: "#/market/crypto", u: "#/market/us", i: "#/market/in", s: "#/settings", d: "#/desk", y: "#/system" };
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") { if (closeModal()) e.preventDefault(); else if (tourOpen()) endTour(); return; }
  if (e.ctrlKey || e.metaKey || e.altKey || modalOpen()) return;
  const t = e.target;
  if (t && (t.isContentEditable || /^(INPUT|SELECT|TEXTAREA)$/.test(t.tagName))) return;
  if (e.key === "Enter" && t && t.matches && t.matches("tr.row-link")) { e.preventDefault(); go(t.dataset.href); return; }
  if (gPending && Date.now() - gPending < 1500 && SHORT[e.key]) {
    gPending = 0;
    e.preventDefault();
    go(SHORT[e.key]);
    return;
  }
  gPending = e.key === "g" ? Date.now() : 0;
});

// The skip link must not change the hash: "#main" would be read as an unknown route and land on Home.
document.querySelector("a.skip").addEventListener("click", (e) => {
  e.preventDefault();
  document.getElementById("main").focus();
});
document.getElementById("help-btn").addEventListener("click", () => {
  if (location.hash === "#/home" && main.querySelector("#tour-total")) startTour();
  else { tourWanted = true; go("#/home"); }
});
window.addEventListener("hashchange", () => refresh());
document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
setInterval(() => { if (!document.hidden && !modalOpen()) refresh(); }, POLL_MS);
refresh();
