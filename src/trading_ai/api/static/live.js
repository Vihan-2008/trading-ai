// Real money (Settings > Advanced > Real money, #/live). Read-only view of the real-money executor plus Halt, and Sell
// all / Remove for one portfolio with a one-time sell code that only the executor can check. Everything that could
// start or grow real-money trading is a command typed on the server, never a button here.
// Phase 1: the executor can only shadow (record what it would have ordered). Live figures are never added to paper ones.
import { h, api, chip, empty, errorBox, panel, meter, kv, table, keep, timeEl, cash, shortSym, num,
  bookName, MARKET_LABEL, BOOK_LABEL, isNum, focusHeading } from "./dom.js";
import { openModal, closeModal, toast, store } from "./store.js";
import { copyField } from "./grokbot.js";

// Server commands, typed by the owner over SSH (deploy/live/live.sh wraps the executor's compose project).
const CMD = "sudo sh /opt/trading-ai/deploy/live/live.sh";
const INSTALL_CMD = "sudo sh /opt/trading-ai/deploy/live/install.sh";
const LIMITS_FILE = "/etc/trading-ai/live/live_limits.yaml";
const TOKEN_CMD = "cd /opt/trading-ai && sudo docker compose exec app trading-ai jarvis-token new";

const STATE_CHIP = {
  shadow_logged: ["Recorded, not sent", "info"],
  rejected_by_gate: ["Blocked by a limit", "warn"],
  skipped_too_small: ["Too small to place", "muted"],
  stale: ["Too late to place", "muted"],
  not_mirrored: ["Not copied", "muted"],
};
const STEP_LABEL = { "shadow -> approve": "From shadow to approving each order" };

export const realTag = (big) => h("span", { class: ["tag", "tag-real", big && "tag-lg"], title: "Real-money trading, not the paper practice portfolios." }, "REAL MONEY");
const shadowTag = () => h("span", { class: "tag tag-shadow", title: "Worked out and recorded. Not sent to any broker." }, "SHADOW");

export function bookTitle(id) {
  const [, mode, market] = String(id).split(":");
  return `${MARKET_LABEL[market] || market} · ${BOOK_LABEL[mode] || mode}`;
}

/** True when the permanent "Real money" bar should show: at least one live book is not off. */
export function liveActive(live) {
  return !!(live && Array.isArray(live.books) && live.books.some((b) => b.stage !== "off"));
}

/** The slim bar under the top bar, on every page, while any live book is switched on. */
export function liveBar(el, live) {
  const on = liveActive(live);
  el.hidden = !on;
  if (!on) { el.replaceChildren(); return; }
  const halted = live.books.some((b) => b.stage !== "off" && b.halted_reason);
  const long = halted ? "Real money: halted. No real orders are sent." : "Real money: shadow only. No real orders are sent.";
  const short = halted ? "Real money: halted" : "Real money: shadow only";
  el.replaceChildren(h("a", { href: "#/live", class: "livebar-link", "aria-label": `${long} Open the Real money page.` },
    h("span", { class: "livebar-long" }, long, " ", h("span", { class: "livebar-open" }, "Open")),
    h("span", { class: "livebar-short", "aria-hidden": "true" }, short)));
}

function pendingHalt(live, scope) {
  return (live.halt_requests || []).some((r) => r.status === "pending" && (r.scope === scope || r.scope === "all"));
}

function haltDialog(live, scope) {
  const running = !!(live.executor && live.executor.running);
  const title = scope === "all" ? "Halt real-money trading" : `Halt ${bookTitle(scope)}`;
  const m = openModal(title);
  const err = h("div");
  const cancel = h("button", { type: "button", class: "btn btn-ghost" }, "Cancel");
  const go = h("button", { type: "button", class: "btn btn-primary" }, "Halt");
  cancel.addEventListener("click", () => closeModal());
  go.addEventListener("click", async () => {
    cancel.disabled = go.disabled = true;
    go.textContent = "Halting…";
    err.replaceChildren();
    try {
      await api.post("live/halt", { scope });
      closeModal();
      toast("Halt requested");
      await store.refresh();
      focusHeading();
    } catch (e) {
      cancel.disabled = go.disabled = false;
      go.textContent = "Halt";
      err.replaceChildren(errorBox([e.network ? "Cannot reach the app." : "The halt request did not go through. Try again.", ...(e.network ? [] : e.errors || [])]));
    }
  });
  m.setBody(
    h("p", null, "Stops new real-money orders and cancels open ones. Positions are kept."),
    h("p", null, "In this version no real orders exist, so this only stops shadow orders from being recorded."),
    h("p", null, "Resuming needs a command typed on the server. ", h("strong", null, "The dashboard cannot undo this.")),
    running ? null : h("div", { class: "alert alert-warn" }, "The executor is not running. The halt will apply when it starts."),
    err,
    h("div", { class: "modal-actions" }, cancel, go));
  cancel.focus();
}

function haltButton(live, scope, small) {
  if (pendingHalt(live, scope)) {
    return h("span", { class: "halt-wait" }, chip("Halt requested, waiting for the executor", "warn"),
      live.executor && live.executor.running ? null : h("span", { class: "small muted" }, " It will apply when the executor starts."));
  }
  return h("button", { type: "button", class: ["btn", small && "btn-sm", !small && "live-halt-all"], "data-k": "halt:" + scope, onclick: () => haltDialog(live, scope) },
    scope === "all" ? "Halt real-money trading" : "Halt");
}

// ---------------------------------------------------------------- Sell all and Remove (design doc, section 5.6)
// The page sends the owner's 6-digit sell code once; only the executor can check it. The page computes nothing,
// keeps nothing, and never shows the code again.
const SELL_POLL_MS = 1500, SELL_WAIT_MS = 45000;
const sellOf = (b) => b.sell || {};
const ACTION_WORD = { sell_all: "Sell all", remove: "Remove" };

function requestKey() {
  if (window.crypto && crypto.randomUUID) return crypto.randomUUID();
  const b = crypto.getRandomValues(new Uint8Array(16));
  b[6] = (b[6] & 0x0f) | 0x40; b[8] = (b[8] & 0x3f) | 0x80;
  const x = [...b].map((v) => v.toString(16).padStart(2, "0")).join("");
  return `${x.slice(0, 8)}-${x.slice(8, 12)}-${x.slice(12, 16)}-${x.slice(16, 20)}-${x.slice(20)}`;
}

function sellCodeCmd(b) {
  return copyField("Set a sell code (on the server)", `${CMD} cli set-sell-code ${b.id}`,
    { wrap: true, note: `Ends with: set-sell-code ${b.id}`, id: "set-code-" + b.id.replace(/:/g, "-") });
}

function sellDialog(live, b, action) {
  const title = bookTitle(b.id), n = (b.positions || []).length, sell = sellOf(b);
  const running = !!(live.executor && live.executor.running);
  const shadow = b.stage === "shadow";
  const opener = `[data-k="${action === "remove" ? "remove" : "sell"}:${b.id}"]`;
  const m = openModal(action === "remove" ? `Remove ${title}` : `Sell all: ${title}`, {
    // Back to the button that opened it (found again: the panel may have re-rendered), unless a sale moved focus on.
    onClose: () => setTimeout(() => { const o = document.querySelector(opener); if (o && !accepted && !document.querySelector("dialog[open]")) o.focus(); }, 50),
  });
  const tag = h("p", null, realTag(false), shadow ? [" ", shadowTag()] : null);
  let accepted = false;
  const what = action === "remove" && n === 0
    ? h("p", null, "This portfolio holds nothing, so nothing is sold. It is halted as removed. Using it again needs a command typed on the server; switching it off completely is done in the limits file.")
    : action === "remove"
    ? h("p", null, `Sells everything this portfolio holds (${n} ${n === 1 ? "holding" : "holdings"}) and halts it as removed. The cash stays in your broker account. Using it again needs a command typed on the server; switching it off completely is done in the limits file.`)
    : h("p", null, `Sells everything this portfolio holds (${n} ${n === 1 ? "holding" : "holdings"}) with limit orders and halts it, so it does not buy again. Resuming needs a command typed on the server.`);
  const shadowNote = shadow && n > 0 ? h("div", { class: "alert alert-info" }, "Shadow: this portfolio holds no real money. This records the sale it would make and halts it.") : null;
  const cancel = h("button", { type: "button", class: "btn btn-ghost" }, "Cancel");
  cancel.addEventListener("click", () => closeModal());
  if (sell.locked) {
    m.setBody(tag, h("div", { class: "alert alert-bad" }, h("p", null, h("strong", null, "Selling from the dashboard is locked. "), "Five wrong codes were entered in 24 hours, so all real money was halted."),
      h("p", null, "To unlock it, run this on the server:"),
      copyField("Unlock selling", `${CMD} cli unlock-sell`, { wrap: true, note: "Ends with: unlock-sell", id: "unlock-sell-dlg" })),
      h("div", { class: "modal-actions" }, cancel));
    cancel.focus();
    return;
  }
  if (!sell.code_set) {
    m.setBody(tag, what, shadowNote, h("div", { class: "alert alert-warn" }, h("p", null, h("strong", null, "No sell code is set for this portfolio. "),
      "Selling from the dashboard needs a code from an authenticator app on your phone. Set one up on the server first; it shows a key to add to the app."),
      sellCodeCmd(b)), h("div", { class: "modal-actions" }, cancel));
    cancel.focus();
    return;
  }
  const inputId = "sell-code-" + Math.random().toString(36).slice(2, 8);
  const hintId = inputId + "-hint";
  const input = h("input", { id: inputId, class: "sell-code mono", type: "text", inputmode: "numeric", autocomplete: "one-time-code",
    maxlength: "6", pattern: "[0-9]{6}", spellcheck: "false", "aria-describedby": hintId, required: true });
  const status = h("div", { "aria-live": "polite" });
  const goLabel = action === "remove" ? (n === 0 ? "Remove" : shadow ? "Record and remove" : "Sell and remove") : shadow ? "Record the sale" : `Sell ${n} ${n === 1 ? "holding" : "holdings"}`;
  const go = h("button", { type: "button", class: "btn btn-danger", disabled: true }, goLabel);
  const valid = () => /^[0-9]{6}$/.test(input.value);
  input.addEventListener("input", () => {
    const digits = input.value.replace(/[^0-9]/g, "").slice(0, 6);
    if (digits !== input.value) input.value = digits;
    input.removeAttribute("aria-invalid");
    go.disabled = !valid() || !running;
  });
  input.addEventListener("keydown", (e) => { if (e.key === "Enter" && !go.disabled) go.click(); });
  const tries = isNum(sell.tries_left) && sell.tries_left < 5
    ? h("p", { class: "small" }, `${sell.tries_left} ${sell.tries_left === 1 ? "try" : "tries"} left before selling from the dashboard locks.`) : null;
  const say = (kind, ...msg) => status.replaceChildren(h("div", { class: `alert alert-${kind}` }, ...msg));
  let key = requestKey();
  let busy = false;
  const ready = (label) => { busy = false; cancel.disabled = false; input.disabled = false; go.textContent = label || goLabel; go.disabled = !valid() || !running; };
  go.addEventListener("click", async () => {
    if (busy || !valid()) return;
    busy = true; cancel.disabled = go.disabled = input.disabled = true;
    go.textContent = "Checking the code…";
    status.replaceChildren();
    const body = { request_key: key, book: b.id, action, code: input.value };
    try {
      await api.post("live/sell", body);
    } catch (e) {
      ready();
      say("bad", e.network ? "Cannot reach the app. Nothing was sent; you can try again."
        : e.status === 409 ? "The executor is not running, so the code cannot be checked. Nothing was sent. Try again when it runs."
        : "The request did not go through. Try again.");
      return;
    }
    const until = Date.now() + SELL_WAIT_MS;
    let answer = null;
    while (Date.now() < until && !answer) {
      await new Promise((r) => setTimeout(r, SELL_POLL_MS));
      if (!document.body.contains(go)) {  // the dialog was closed: the answer still shows on the page
        toast("The code is still being checked. This page shows the result.", "warn");
        return;
      }
      try {
        const v = await api.get("live");
        answer = (v.sell_requests || []).find((q) => q.request_key === key && q.status !== "pending") || null;
      } catch { /* keep waiting */ }
    }
    if (!answer) {
      ready("Waiting…");
      input.disabled = go.disabled = true;
      cancel.focus();
      say("warn", h("strong", null, "No answer from the executor yet. "), "Do not enter the code again. Close this and check this page in a minute: the portfolio shows Selling once the code is accepted.");
      return;
    }
    input.value = "";
    key = requestKey();  // a new attempt is a new request
    if (answer.status === "accepted") {
      accepted = true;
      closeModal();
      toast(shadow ? (action === "remove" ? "Code accepted. Sale recorded and portfolio removed." : "Code accepted. Sale recorded.")
        : (action === "remove" ? "Code accepted. Selling and removing." : "Code accepted. Selling now."));
      await store.refresh();
      focusHeading();
      return;
    }
    ready();
    if (answer.status === "expired") {
      say("warn", "That code had expired or was already used. Enter the code your app shows now.");
    } else if (/^wrong code;/.test(answer.reason || "")) {
      say("bad", h("strong", null, "Wrong code. "), "Selling from the dashboard is now locked and all real money is halted. Unlock it on the server with ", h("span", { class: "mono" }, "unlock-sell"), ".");
      input.disabled = go.disabled = true;
      cancel.focus();
      return;
    } else if (/locked/.test(answer.reason || "")) {
      say("bad", "Selling from the dashboard is locked. Unlock it on the server with ", h("span", { class: "mono" }, "unlock-sell"), ".");
      input.disabled = go.disabled = true;
      cancel.focus();
      return;
    } else if (answer.reason === "wrong code") {
      input.setAttribute("aria-invalid", "true");
      const left = await api.get("live").then((x) => { const bb = (x.books || []).find((y) => y.id === b.id); return bb && bb.sell ? bb.sell.tries_left : null; }).catch(() => null);
      say("bad", h("strong", null, "Wrong code. "), isNum(left) ? `${left} ${left === 1 ? "try" : "tries"} left before selling from the dashboard locks.` : "Check the code for this portfolio in your app.");
    } else {
      say("bad", cap(answer.reason || "The sale was refused."));
    }
    input.focus();
  });
  m.setBody(tag, what, shadowNote,
    running ? null : h("div", { class: "alert alert-warn" }, "The executor is not running, so the code cannot be checked. Try again when it runs."),
    h("div", { class: "field" }, h("label", { for: inputId }, "Sell code"),
      h("div", { id: hintId, class: "small muted" }, `The 6-digit code for ${title} in your authenticator app. It changes every 30 seconds.`),
      input),
    tries, status,
    h("div", { class: "modal-actions" }, cancel, go));
  input.focus();
}

function saleNote(live, b) {
  const sale = sellOf(b).sale;
  if (!sale) return null;
  const word = ACTION_WORD[sale.action] || "Sale";
  const unsold = (sale.unsold || []).map(shortSym);
  if (sale.state === "selling") {
    return h("div", { class: "alert alert-info" }, h("strong", null, `${word}: selling. `),
      unsold.length ? `Waiting for a usable price for ${unsold.join(", ")}. ` : "", "Stops trying ", timeEl(sale.deadline, true), ".");
  }
  if (sale.state === "partly_sold") {
    return h("div", { class: "alert alert-warn" }, h("strong", null, "Partly sold. "),
      `${unsold.join(", ") || "Some holdings"} could not be sold before the deadline. Press Sell all again.`);
  }
  if (Date.now() / 1000 - Number(sale.finished_at || 0) > 86400) return null;
  const shadow = b.stage === "shadow";
  const label = sale.action === "remove" ? (shadow ? "Sale recorded, removed" : "Sold and removed") : (shadow ? "Sale recorded" : "Sold");
  return h("p", { class: "small" }, chip(label, "ok"), " ", timeEl(sale.finished_at, true));
}

function sellButtons(live, b) {
  if (b.stage === "off") return [];
  const n = (b.positions || []).length;
  const sale = sellOf(b).sale;
  if (sale && sale.state === "selling") return [chip("Selling…", "info")];
  const removed = sale && sale.action === "remove" && sale.state === "sold";
  return [
    n ? h("button", { type: "button", class: "btn btn-sm", "data-k": "sell:" + b.id, onclick: () => sellDialog(live, b, "sell_all") }, "Sell all…") : null,
    removed ? null : h("button", { type: "button", class: "btn btn-sm", "data-k": "remove:" + b.id, onclick: () => sellDialog(live, b, "remove") }, "Remove…"),
  ];
}

function executorPanel(live) {
  const ex = live.executor;
  return panel("Executor", null, kv([
    ["Status", h("span", null, ex.running ? chip("Running", "ok") : chip("Not running", "bad"), " ",
      h("span", { class: "small muted" }, ex.running ? "seen " : "last seen ", timeEl(ex.seen_at, true)))],
    ["Highest stage this version allows", live.max_supported_stage === "shadow" ? "Shadow (record only)" : live.max_supported_stage],
    ["Code version", h("span", { class: "mono" }, String(ex.image_commit || "").slice(0, 10))],
    ["Limits fingerprint", h("span", { class: "mono nowrap", title: `SHA-256 of live_limits.yaml as loaded: ${ex.limits_hash || ""}` }, `${String(ex.limits_hash || "").slice(0, 12)}…`)],
  ]));
}

function bookPanel(live, b) {
  const cur = b.currency, caps = b.caps || {}, use = b.usage || {}, title = bookTitle(b.id);
  const stage = b.stage === "shadow" ? chip("Shadow", "info") : chip(b.stage === "off" ? "Off" : b.stage, b.stage === "off" ? "muted" : "warn");
  const ready = b.readiness || { checks: [] };
  const passed = (ready.checks || []).filter((c) => c.pass).length, total = (ready.checks || []).length;
  const market = String(b.source_book).split(":")[1];
  return panel(title, {
    id: "live-" + b.id.replace(/:/g, "-"),
    meta: h("span", { class: "live-meta" }, stage, " ", realTag(false)),
    actions: h("span", { class: "live-book-act", role: "group", "aria-label": `Halt, sell or remove ${title}` },
      b.halted_reason || b.stage === "off" ? null : haltButton(live, b.id, true), ...sellButtons(live, b)),
  },
  h("p", { class: "small" }, "Copies paper portfolio ", h("a", { href: `#/market/${market}` }, bookName(b.source_book))),
  saleNote(live, b),
  sellOf(b).locked ? h("div", { class: "alert alert-bad" }, h("p", null, h("strong", null, "Selling from the dashboard is locked "), "after five wrong sell codes. All real money is halted."),
    copyField("Unlock selling", `${CMD} cli unlock-sell`, { wrap: true, note: "Ends with: unlock-sell", id: "unlock-" + b.id.replace(/:/g, "-") })) : null,
  b.enabled === false ? h("div", { class: "alert alert-warn" }, "Switched off in the limits file on the server. Nothing is recorded for this portfolio.") : null,
  b.halted_reason ? h("div", { class: "alert alert-bad" },
    h("p", null, h("strong", null, "Halted. "), cap(b.halted_reason)),
    h("p", null, "To resume, run this on the server:"),
    copyField("Resume command", `${CMD} cli resume ${b.id}`, { wrap: true, note: `Ends with: resume ${b.id}`, id: "resume-" + b.id.replace(/:/g, "-") })) : null,
  h("h3", null, "Limits and use today"),
  h("div", { class: "live-meters" },
    h("div", { class: "live-meter" }, h("span", { class: "live-ml" }, "Orders today"),
      meter(use.orders_today, caps.max_orders_per_day, { warnAt: 0.75, label: `Orders today for ${title}`, text: `${use.orders_today ?? 0} of ${caps.max_orders_per_day ?? 0}` })),
    h("div", { class: "live-meter" }, h("span", { class: "live-ml" }, "Bought today"),
      meter(use.buy_notional_today, caps.max_buy_notional_per_day, { warnAt: 0.75, label: `Bought today for ${title}`, text: `${cash(use.buy_notional_today ?? 0, cur)} of ${cash(caps.max_buy_notional_per_day ?? 0, cur)}` })),
    h("div", { class: "live-meter" }, h("span", { class: "live-ml" }, "Held in positions"),
      meter(use.deployed, caps.max_deployed, { warnAt: 0.75, label: `Held in positions for ${title}`, text: `${cash(use.deployed ?? 0, cur)} of ${cash(caps.max_deployed ?? 0, cur)}` }))),
  kv([
    ["Largest single order", cash(caps.max_order_notional, cur)],
    ["Most the bot may hold", cash(caps.max_allocated, cur)],
    ["Stop for the day after losing", cash(caps.max_daily_loss, cur)],
    ["Stop completely after losing", cash(caps.max_total_loss, cur)],
  ]),
  h("p", { class: "small muted live-limits-note" }, "Limits are set in live_limits.yaml on the server. The dashboard cannot change them."),
  h("h3", null, "Shadow positions ", shadowTag()),
  (b.positions || []).length
    ? table([{ label: "Symbol" }, { label: "Quantity", num: true }, { label: "Cost", num: true }],
      b.positions.map((p) => [shortSym(p.symbol), num(p.qty, 8, 0), cash(p.cost, cur)]), { caption: `Shadow positions of ${title}` })
    : empty("No shadow positions", "Nothing has been mirrored into this portfolio yet."),
  keep("live-ready-" + b.id, `Ready for the next stage: ${ready.ready ? "yes" : "no"} (${passed} of ${total} checks pass)`,
    h("p", { class: "small" }, STEP_LABEL[ready.step] || ready.step || ""),
    table([{ label: "Check" }, { label: "Needed" }, { label: "Now" }, { label: "Result" }],
      (ready.checks || []).map((c) => [c.name, c.need, c.have, c.pass ? chip("Pass", "ok") : chip("Not yet", "warn")]),
      { caption: `Readiness checks for ${title}`, cls: "live-ready stack-sm" }),
    h("ul", { class: "stack-list" }, (ready.checks || []).map((c) => h("li", null,
      h("div", { class: "stack-top" }, h("span", null, c.name), c.pass ? chip("Pass", "ok") : chip("Not yet", "warn")),
      h("div", { class: "small muted" }, `Needed ${c.need} · Now ${c.have}`)))),
    h("p", { class: "small muted" }, "Passing does not switch anything on. Moving past shadow needs a newer version and commands typed on the server."),
    h("p", { class: "small muted" }, "Passing these checks does not mean real money will make a profit.")),
  h("p", { class: "small muted" }, "Updated ", timeEl(b.updated_at, true)));
}

function ordersPanel(live) {
  const cur = Object.fromEntries((live.books || []).map((b) => [b.id, b.currency]));
  const many = (live.books || []).length > 1;
  const list = live.orders || [];
  const sized = (o) => o.state === "shadow_logged" || (Number(o.qty) > 0 && Number(o.notional) > 0);
  const what = (o) => `${o.side === "buy" ? "Buy" : "Sell"} ${shortSym(o.symbol)}`;
  const detail = (o) => sized(o)
    ? `${num(o.qty, 8, 0)}${isNum(o.limit_price) ? ` at limit ${num(o.limit_price, 2)}` : ""}${many ? ` · ${bookTitle(o.book)}` : ""}`
    : (many ? bookTitle(o.book) : "");
  const value = (o) => sized(o) ? cash(o.notional, cur[o.book] || "USD") : "—";
  const result = (o) => { const [label, kind] = STATE_CHIP[o.state] || [o.state, "muted"];
    return h("div", null, chip(label, kind), o.reason ? h("div", { class: "small muted" }, cap(o.reason)) : null); };
  const rows = list.map((o) => [timeEl(o.created_at, true),
    h("div", null, h("div", null, what(o)), detail(o) ? h("div", { class: "small muted" }, detail(o)) : null), value(o), result(o)]);
  return panel("Shadow orders", { meta: "latest 50" },
    rows.length ? [table([{ label: "When", cls: "w-when" }, { label: "Order" }, { label: "Value", num: true, cls: "w-value" }, { label: "Result" }], rows, { caption: "Shadow orders", cls: "live-orders stack-sm" }),
      h("ul", { class: "stack-list" }, list.map((o) => h("li", null,
        h("div", { class: "stack-top" }, h("span", null, what(o), " · ", value(o)), timeEl(o.created_at, true)),
        detail(o) ? h("div", { class: "small muted" }, detail(o)) : null, result(o))))]
      : empty("No shadow orders yet", "When the paper portfolio trades, the order that would have been sent appears here."));
}

function serverPanel() {
  return panel("Things only you can do on the server", null,
    h("p", null, "The dashboard can stop real-money trading, and sell one portfolio with your sell code. Everything else is typed on the server."),
    copyField("See status", `${CMD} cli status`, { wrap: true, note: "Ends with: status", id: "live-cmd-status" }),
    copyField("See the readiness report", `${CMD} cli readiness`, { wrap: true, note: "Ends with: readiness", id: "live-cmd-ready" }),
    copyField("Resume after a halt", `${CMD} cli resume all`, { wrap: true, note: "Ends with: resume all", id: "live-cmd-resume" }));
}

const cap = (s) => { const t = String(s || ""); return t ? t[0].toUpperCase() + t.slice(1) : t; };

/** The portfolios setup counts: switched on in the limits file. One rule for the checklist and the page. */
const activeBooks = (live) => (live.books || []).filter((b) => b.stage !== "off" && b.enabled !== false);

/** Setup, read only from what the server already reports. Each step ticks itself on the next poll; every action is a
 *  command the owner types on the server. There is no enable step: setup ends at "Shadow running, sell codes set". */
function setupSteps(live) {
  const ex = live.executor, active = activeBooks(live);
  const slug = (s) => String(s).replace(/[^a-z0-9]+/gi, "-").toLowerCase();
  const cmd = (aria, value, note, id) => copyField("Command", value, { wrap: true, note, id: "setup-" + id, ariaLabel: aria });
  const runIt = () => h("p", { class: "small" }, "Run this on the server. This page updates by itself.");
  const steps = [];
  steps.push(!ex
    ? { title: "Install and start the shadow executor", state: "todo", status: "Not started",
      body: [h("p", { class: "small" }, "Run these two commands on the server. The first sets everything up and is safe to run again; it never changes your limits file. The second starts the executor. This step ticks when it is running."),
        copyField("1. Install", INSTALL_CMD, { wrap: true, id: "setup-install", ariaLabel: "Install command" }),
        copyField("2. Start", `${CMD} up`, { wrap: true, note: "Ends with: up", id: "setup-start", ariaLabel: "Start command" })] }
    : !ex.running
      ? { title: "Start the shadow executor", state: "bad", status: "Stopped",
        body: [h("p", { class: "small" }, "The executor is installed but not running. Start it on the server."),
          runIt(), cmd("Start command", `${CMD} up`, "Ends with: up", "start")] }
      : { title: "Install and start the shadow executor", state: "done" });
  steps.push(!ex
    ? { title: "Choose what to copy", state: "wait" }
    : active.length
      ? { title: "Choose what to copy", state: "done", detail: active.map((b) => bookTitle(b.id)).join(", ") }
      : { title: "Choose what to copy", state: "todo", status: "To do",
        body: [h("p", { class: "small" }, "Every market is off. In the limits file, switch one market on at the shadow stage and set its caps. The runbook shows how. Then restart."),
          runIt(),
          copyField("Edit the limits file", `sudo nano ${LIMITS_FILE}`, { wrap: true, id: "setup-limits" }),
          copyField("Then restart", `${CMD} restart`, { wrap: true, note: "Ends with: restart", id: "setup-restart" })] });
  if (!active.length) steps.push({ title: "Set a sell code for each portfolio", state: "wait" });
  // The lock covers every portfolio at once (one unlock-sell), so it is one step, not one per portfolio.
  if (active.some((b) => sellOf(b).locked)) {
    steps.push({ title: "Unlock selling", state: "bad", status: "Locked",
      body: [h("p", { class: "small" }, "Selling is locked after five wrong codes. One unlock covers every portfolio. Afterwards, real-money portfolios stay halted until you resume them further down this page."),
        runIt(), cmd("Unlock selling command", `${CMD} cli unlock-sell`, "Ends with: unlock-sell", "unlock")] });
  }
  active.forEach((b) => {
    const sell = sellOf(b), name = bookTitle(b.id), title = `Sell code for ${name}`;
    steps.push(sell.code_set
        ? { title, state: "done" }
        : { title, state: "todo", status: "To do",
          body: [h("p", { class: "small" }, "Your phone scans a code shown only in the server terminal."),
            runIt(), cmd(`Sell code command for ${name}`, `${CMD} cli set-sell-code ${b.id}`, `Ends with: set-sell-code ${b.id}`, "code-" + slug(b.id))] });
  });
  const required = steps.every((s) => s.state === "done");
  return { steps, required, jarvis: !!(live.setup && live.setup.jarvis_token_set) };
}

/** Local HH:MM:SS, so each 10-second check is visible. */
const clock = (ts) => { const d = new Date(ts * 1000), p = (n) => String(n).padStart(2, "0");
  return h("time", { datetime: d.toISOString(), class: "num" }, `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`); };

const STEP_CHIP = { done: ["Done", "ok"], todo: [null, "warn"], bad: [null, "bad"], wait: ["Waiting for the step above", "muted"] };

/** Optional, apart from the required steps. Not shown until the executor exists. */
function jarvisBlock(live, connected) {
  if (!live.executor) return null;
  const local = /^(localhost|127\.0\.0\.1|\[::1\])$/.test(location.hostname);
  const shared = !!(live.setup && live.setup.jarvis_live_status);
  return h("div", { class: "setup-jarvis" },
    h("div", { class: "setup-top" }, h("h3", { class: "setup-t" }, "Optional: connect JARVIS"),
      connected ? chip("Connected", "ok") : chip("Not connected", "muted")),
    h("div", { class: "setup-b" },
      connected ? null : [
        h("p", { class: "small" }, h("strong", null, "1. "), "Run this on the server. It prints a token."),
        copyField("Command", TOKEN_CMD, { wrap: true, id: "setup-token", ariaLabel: "JARVIS token command" }),
        h("p", { class: "small" }, h("strong", null, "2. "), "In JARVIS, open Trading and paste the token and this address."),
        copyField("Address", location.origin, { id: "setup-address", ariaLabel: "This dashboard's address",
          note: local ? "This is a local address. Use the address JARVIS can reach, starting with https://." : null }),
        h("p", { class: "small muted" }, "The token can only read. Keep it out of chats.")],
      h("p", { class: "small" }, shared ? "Real-money status is shared with JARVIS."
        : ["Real-money status is not shared with JARVIS. To share it, set ", h("code", null, "jarvis_feed.live_status: true"),
          " in ", h("code", null, "config/app.yaml"), ", then deploy. The runbook has the steps."])));
}

function setupPanel(live, checkedAt, top) {
  const { steps, required, jarvis } = setupSteps(live);
  const done = steps.filter((s) => s.state === "done").length;
  const item = (s, i) => {
    const [label, kind] = STEP_CHIP[s.state];
    return h("li", { class: ["setup-step", "setup-" + s.state] },
      h("div", { class: "setup-top" },
        h("span", { class: "setup-n", "aria-hidden": "true" }, s.state === "done" ? "\u2713" : s.state === "bad" ? "!" : String(i + 1)),
        h("h3", { class: "setup-t" }, s.title), chip(label || s.status, kind)),
      s.state === "done" && s.detail ? h("p", { class: "small muted" }, s.detail) : null,
      s.state === "todo" || s.state === "bad" ? h("div", { class: "setup-b" }, s.body) : null);
  };
  const body = [
    h("p", null, h("strong", null, "Real money setup."), " Shadow only: no real orders are placed."),
    h("ol", { class: "setup-list", role: "list" }, steps.map(item)),
    required ? h("p", { class: "setup-end", role: "status" }, chip("Shadow running, sell codes set", "ok"), " No real orders are placed.") : null,
    h("p", { class: "small muted" }, "Checked at ", clock(checkedAt), ". This page checks every 10 seconds."),
    jarvisBlock(live, jarvis),
  ];
  if (required && !top) return keep("live-setup", "Real money setup: shadow running, sell codes set", ...body);
  const node = panel("Set up", { id: "live-setup", meta: `${done} of ${steps.length} done` }, ...body);
  node.dataset.pos = top ? "top" : "end";
  return node;
}

/** Shown in every state: no profit is promised, and paper comes first. The gate is read from the readiness data. */
function beforePanel(books) {
  const withChecks = books.find((b) => b.readiness && (b.readiness.checks || []).length);
  const gate = withChecks
    ? h("div", null, h("p", null, `Real money stays locked for ${bookTitle(withChecks.id)} until all of these are true:`),
      h("ul", { class: "small" }, withChecks.readiness.checks.map((c) => h("li", null, `${c.name}: ${c.need}`))))
    : h("p", null, "Real money stays locked until the paper portfolio passes the readiness checks and a 30-day shadow test.");
  return panel("Before real money", { id: "live-before" },
    h("p", null, h("strong", null, "No profit is guaranteed."), " This app can lose money, on paper and with real money."),
    h("p", null, h("strong", null, "Test with paper money first."), " Move to real money only after a long paper record, and only with money you can afford to lose."),
    gate,
    h("p", { class: "small muted" }, "Passing these checks does not mean real money will make a profit."));
}

export const liveView = {
  title: "Real money",
  load: async () => {
    const live = await api.get("live");
    store.extra = { ...(store.extra || {}), live };
    return live;
  },
  render(live) {
    const books = live.books || [];
    const ex = live.executor;
    const active = books.filter((b) => b.stage !== "off");
    const allHalted = active.length > 0 && active.every((b) => b.halted_reason);
    const head = h("div", { class: "page-h live-head" },
      h("div", { class: "page-t" },
        h("h1", null, "Real money ", realTag(true)),
        h("p", { class: "subtitle" }, "A test run of real-money trading. This version can only record what it would have ordered.")),
      ex && books.length && !allHalted ? h("div", { class: "live-head-act" }, haltButton(live, "all", false)) : null);
    const checkedAt = Date.now() / 1000;
    // Setup sits at the top until it is done. If it finishes while this page is open it stays there (so the change is
    // seen where it happened) until the owner leaves the page; the old page is still in the DOM while this renders.
    const wasTop = !!document.querySelector('.view.live [data-pos="top"]');
    const setupTop = !setupSteps(live).required || wasTop;
    const setupDone = !setupTop;
    const root = h("div", { class: "view live" }, head);
    if (setupTop) root.append(setupPanel(live, checkedAt, true));
    root.append(beforePanel(books));
    if (!ex && !books.length) return root;
    if (ex && !ex.running && books.length) {
      root.append(h("div", { class: "alert alert-bad" }, h("strong", null, "The executor is not running."),
        " Shadow orders are not being recorded. Last seen ", timeEl(ex.seen_at, true), "."));
    }
    if (books.length) {
      root.append(h("div", { class: "alert alert-info" }, h("strong", null, "No real order has been sent."),
        " This version cannot send one: it has no broker connection. Everything below is a shadow copy of your paper trades."));
    }
    if (ex) root.append(executorPanel(live));
    if (!books.length) {
      root.append(empty("No portfolios switched on", "The limits file on the server has every market off."));
      if (setupDone) root.append(setupPanel(live, checkedAt, false));
      return root;
    }
    books.forEach((b) => root.append(bookPanel(live, b)));
    root.append(ordersPanel(live), serverPanel());
    if (setupDone) root.append(setupPanel(live, checkedAt, false));
    return root;
  },
};
