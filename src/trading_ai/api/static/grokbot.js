// Grok Bot connection: status and the 3-step setup wizard (Settings), plus helpers for the Desk page.
import { h, api, clear, chip, errorBox, timeEl, ago, dt, isNum, kv, meter } from "./dom.js";
import { grokRuns, grokRunsText } from "./explain.js";
import { term } from "./glossary.js";
import { toast } from "./store.js";

export const loadGrok = () => api.get("grok-bot").catch(() => null);

async function copy(text, statusEl) {
  let ok = false;
  try { await navigator.clipboard.writeText(text); ok = true; } catch { /* clipboard blocked: fall back */ }
  if (!ok) {
    const ta = h("textarea", { style: { position: "fixed", opacity: "0" } }, text);
    document.body.appendChild(ta);
    ta.select();
    try { ok = document.execCommand("copy"); } catch { ok = false; }
    ta.remove();
  }
  statusEl.textContent = ok ? "Copied." : "Copy failed: select the text and copy it by hand.";
}

export function copyField(label, value, { multiline = false, wrap = false, note = null, id, ariaLabel } = {}) {
  const st = h("span", { class: "copy-status small muted", "aria-live": "polite" });
  const field = wrap
    ? h("textarea", { id, readonly: true, rows: String(Math.min(4, Math.max(2, Math.ceil(String(value).length / 28)))), wrap: "soft", "aria-label": ariaLabel, class: "copy-text copy-wrap mono", onfocus: (e) => e.target.select() }, value)
    : multiline
    ? h("textarea", { id, readonly: true, rows: "7", class: "copy-text" }, value)
    : h("input", { id, type: "text", readonly: true, value, class: "copy-text mono", onfocus: (e) => e.target.select() });
  return h("div", { class: "field" }, h("label", { for: id }, label),
    note ? h("div", { class: "small muted" }, note) : null,
    h("div", { class: "copy-row" }, field, h("button", { type: "button", id: id ? id + "-copy" : undefined, class: "btn btn-sm", onclick: () => copy(value, st) }, "Copy")), st);
}

/** The run limits in words, built from the numbers the server reports (never hard-coded). */
export function usageNote(g) {
  const r = grokRuns(g);
  const caps = [];
  if (isNum(g.batch_minutes)) caps.push(`at most one run every ${g.batch_minutes} minutes (one run reviews everything waiting)`);
  if (r.maxDay !== null) caps.push(`at most ${r.maxDay} run${r.maxDay === 1 ? "" : "s"} a day`);
  if (r.maxWeek !== null) caps.push(r.maxWeek === 0 ? "a weekly cap of 0 (no runs allowed)" : `at most ${r.maxWeek} a week`);
  return "Runs use your Grok plan, shared with your own Grok work, so the app asks only when it matters: never when markets are quiet, " +
    "never when its own rules already say skip" + (g.review_investing === false ? ", never for investing (it follows your rules)" : "") +
    (caps.length ? `, and ${caps.join(", ")}` : "") + (r.maxWeek === null ? ". There is no weekly limit" : "") +
    ". When a limit is reached, new trades wait and stop-losses keep working.";
}

export function grokStatus(g) {
  if (!g) return h("p", { class: "muted" }, "Connection status is not available from this server.");
  const r = grokRuns(g);
  return h("div", { class: "grok-status" },
    h("p", null, g.webhook_connected ? chip("Connected ✓", "ok") : chip("Not connected yet", "warn"),
      g.webhook_connected ? h("span", { class: "muted small" }, ` routine at ${g.webhook_host}, set ${isNum(g.webhook_set_at) ? ago(g.webhook_set_at) : ""}`) : null),
    h("p", { class: "strong" }, grokRunsText(g)),
    r.maxDay ? meter(r.today, r.maxDay, { label: "Grok Bot runs used today" }) : null,
    kv([g.review_investing === undefined ? null : ["Reviews investing purchases", g.review_investing ? "yes" : "no"],
      g.only_when_rules_act === undefined ? null : ["Asks only when the rules would act", g.only_when_rules_act ? "yes" : "no"],
      ["Last review", g.last_review_at ? timeEl(g.last_review_at) : "none yet"],
      ["Connection token", g.token_created_at ? `created ${dt(g.token_created_at)}` : "not created yet"]]),
    h("p", { class: "help" }, usageNote(g)));
}

/** Settings panel body: status + the three setup steps. */
export function grokSetup(g, rerender) {
  if (!g) return errorBox(["Could not read the Grok Bot connection. Restart the API service if it was just upgraded."], rerender);
  const steps = g.setup_steps || [];
  // ---- step 1: token
  const s1out = h("div", { "aria-live": "polite" });
  const s1err = h("div", { class: "form-errs" });
  const mk = h("button", { type: "button", class: "btn btn-primary btn-sm", onclick: async () => {
    if (g.token_created_at && !window.confirm("Creating a new token disconnects the connector that uses the old one. Continue?")) return;
    mk.disabled = true;
    clear(s1err);
    try {
      const r = await api.post("grok-bot/token", {});
      clear(s1out).append(
        h("p", { class: "alert alert-warn" }, "Shown once. Copy it now; it cannot be displayed again. ", r.note || ""),
        copyField("Connection token", r.token, { id: "gb-token" }));
      mk.textContent = "Create a new token";
    } catch (e) { s1err.appendChild(errorBox(e.errors)); }
    mk.disabled = false;
  } }, g.token_created_at ? "Create a new token" : "Create connection token");
  // ---- step 3: webhook
  const s3err = h("div", { class: "form-errs" });
  const url = h("input", { id: "gb-url", type: "url", inputmode: "url", placeholder: "https://…", autocomplete: "off", required: true });
  const key = h("input", { id: "gb-key", type: "password", autocomplete: "off", required: true });
  const save = h("button", { type: "submit", class: "btn btn-primary btn-sm" }, "Connect routine webhook");
  const form = h("form", { class: "modal-form", onsubmit: async (e) => {
    e.preventDefault();
    clear(s3err);
    if (!/^https:\/\//i.test(url.value.trim())) { s3err.appendChild(errorBox(["Paste the routine's 'POST to' address; it starts with https://."])); return; }
    save.disabled = true;
    try {
      await api.post("grok-bot/webhook", { url: url.value.trim(), key: key.value.trim() });
      key.value = "";
      url.value = "";
      toast("Routine webhook connected. Decisions now request reviews automatically.");
      rerender();
    } catch (er) { s3err.appendChild(errorBox(er.errors)); save.disabled = false; }
  } },
    h("div", { class: "field" }, h("label", { for: "gb-url" }, "POST to (webhook URL)"), url),
    h("div", { class: "field" }, h("label", { for: "gb-key" }, "Key"), key, h("p", { class: "help" }, "Stored on the server and never shown again here.")),
    s3err, save);

  return h("div", { class: "grok" },
    grokStatus(g),
    h("ol", { class: "grok-steps" },
      h("li", null, h("h3", null, "Create a connection token for the ", term("MCP connector", "mcp_connector")),
        h("p", null, steps[0] || ""),
        copyField("Server URL", g.mcp_url, { id: "gb-mcp" }),
        h("p", { class: "help" }, "Creating a new token disconnects the old one."),
        mk, s1err, s1out),
      h("li", null, h("h3", null, "Ask your Bot to create the review ", term("routine", "routine")),
        h("p", null, steps[1] || ""),
        copyField("Message to paste into your Grok Bot chat", g.bot_message || "", { multiline: true, id: "gb-msg" })),
      h("li", null, h("h3", null, "Connect the routine's ", term("webhook", "webhook")),
        h("p", null, steps[2] || ""),
        g.webhook_connected ? h("p", { class: "small" }, chip("Connected ✓", "ok"), ` to ${g.webhook_host}, set ${isNum(g.webhook_set_at) ? dt(g.webhook_set_at) : ""}. Save again to replace it.`) : null,
        form)));
}

// ------------------------------------------------------------------ AI desk provider
export const loadProvider = () => api.get("desk/provider").catch(() => null);

export const RULES_NOTE = "No AI: code decides; every decision is still explained.";

/**
 * Three radio cards. mode "live": a Save button posts the choice. mode "select": onPick(id) only (onboarding).
 */
export function providerPicker(p, { live = true, value = null, onPick = null, onSaved = null } = {}) {
  if (!p) return errorBox(["Could not read the reviewer setting from the server."]);
  let chosen = value || p.provider;
  const group = "prov-" + Math.random().toString(36).slice(2, 7);
  const note = h("p", { class: "note", "aria-live": "polite" });
  const out = h("div", { class: "form-errs" });
  const syncNote = () => { note.textContent = chosen === "rules" ? RULES_NOTE : ""; note.hidden = chosen !== "rules"; };
  const save = live ? h("button", { type: "button", class: "btn btn-primary btn-sm", onclick: async () => {
    save.disabled = true;
    clear(out);
    try {
      const r = await api.post("desk/provider", { provider: chosen });
      toast(`Reviewer set to ${(p.options.find((o) => o.id === chosen) || {}).label || chosen}. ${r.note || ""}`);
      onSaved && onSaved();
    } catch (e) { out.appendChild(errorBox(e.errors)); }
    save.disabled = false;
  } }, "Use this setting") : null;
  const sync = () => { if (save) save.disabled = chosen === p.provider; syncNote(); };
  const cards = h("fieldset", { class: "choices" }, h("legend", { class: "sr-only" }, "Who double-checks decisions"),
    p.options.map((o) => {
      const id = group + "-" + o.id;
      return h("label", { class: "choice", for: id },
        h("input", { id, type: "radio", name: group, value: o.id, checked: chosen === o.id, onchange: () => { chosen = o.id; onPick && onPick(o.id); sync(); } }),
        h("span", { class: "choice-t" }, o.label, live && o.id === p.provider ? h("span", { class: "muted small" }, " (current)") : null),
        h("span", { class: "choice-d" }, o.summary));
    }));
  sync();
  return h("div", { class: "provider" }, cards, note, out, save ? h("div", { class: "row-actions" }, save,
    p.changed_at ? h("span", { class: "muted small" }, ` changed ${dt(p.changed_at)}`) : null) : null);
}
