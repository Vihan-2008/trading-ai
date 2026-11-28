// Short first-visit tour. Dismissible, remembered in localStorage, re-openable from the Help button.
import { h } from "./dom.js";

const KEY = "tourDone";
const STEPS = [
  { sel: ["#tour-total"], title: "Are you up or down?", text: "This is what all your paper money is worth right now, and whether you are up or down since you started. Money you add yourself never counts as profit." },
  { sel: ["#tour-attention"], title: "Does anything need you?", text: "If something needs a decision or a fix, it is listed here with a button that takes you to it. When it says nothing needs you, you can leave the app alone." },
  { sel: ["#tour-actions"], title: "What the app did, and why", text: "Every purchase, sale and skipped chance appears as one plain sentence. Tap a line to read the full reasoning." },
  { sel: ["#tabs"], title: "One page per market", text: "Crypto, US and India each have their own page with what you hold, what happens next, and buttons to pause, add money or change settings. Everything is automatic unless you choose your own." },
  { sel: ["#tour-note"], title: "Practice first. Nothing is guaranteed.", text: "The app does not guarantee any profit, and tests on past prices do not predict the future. Use paper money until you have seen a long record. The Real money page lists what has to be true before real money is possible." },
];

let card = null;
let i = 0;
let hl = null;

export function tourSeen() {
  try { return localStorage.getItem(KEY) === "1"; } catch { return true; }
}

function remember() {
  try { localStorage.setItem(KEY, "1"); } catch { /* storage blocked: the tour simply shows again next time */ }
}

export const tourOpen = () => !!card;

export function endTour({ seen = true } = {}) {
  if (hl) hl.classList.remove("tour-hl");
  hl = null;
  if (card) card.remove();
  card = null;
  if (!seen) return;  // left Home mid-tour: show it again next time
  remember();
  const help = document.getElementById("help-btn");
  if (help) help.focus();
}

function target(step) {
  for (const s of step.sel) {
    const el = document.querySelector(s);
    if (el && el.getClientRects().length) return el;
  }
  return null;
}

function show() {
  const steps = STEPS.filter((st) => target(st));
  if (!steps.length) { endTour(); return; }
  i = Math.max(0, Math.min(i, steps.length - 1));
  const step = steps[i];
  if (hl) hl.classList.remove("tour-hl");
  hl = target(step);
  hl.classList.add("tour-hl");
  hl.scrollIntoView({ block: "center", behavior: "auto" });
  const last = i === steps.length - 1;
  const title = h("h2", { id: "tour-title", tabindex: "-1" }, step.title);
  const body = h("div", { class: "tour-b" },
    h("p", { class: "tour-step muted small" }, `Step ${i + 1} of ${steps.length}`),
    title,
    h("p", { id: "tour-text" }, step.text),
    h("div", { class: "tour-actions" },
      h("button", { type: "button", class: "btn btn-ghost btn-sm", onclick: endTour }, "Skip tour"),
      i > 0 ? h("button", { type: "button", class: "btn btn-sm", onclick: () => { i--; show(); } }, "Back") : null,
      h("button", { type: "button", class: "btn btn-primary btn-sm", onclick: () => { if (last) endTour(); else { i++; show(); } } }, last ? "Done" : "Next")));
  if (!card) {
    card = h("div", { class: "tour", role: "dialog", "aria-modal": "false", "aria-labelledby": "tour-title", "aria-describedby": "tour-text" });
    card.addEventListener("keydown", (e) => { if (e.key === "Escape") { e.stopPropagation(); endTour(); } });
    document.body.appendChild(card);
  }
  card.replaceChildren(body);
  title.focus();
}

export function startTour() {
  i = 0;
  show();
}
