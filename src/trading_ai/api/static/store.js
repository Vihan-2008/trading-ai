// Shared app state and cross-module actions (set by app.js at start-up).
import { h, clear } from "./dom.js";

export const store = {
  overview: null,      // last good GET overview
  overviewAt: 0,       // ms timestamp of last good overview
  limits: null,        // GET limits (fetched once, refreshed on Settings)
  usage: null,
  offline: false,
  refresh: async () => {},  // re-fetch overview + current view
};

export function go(hash) {
  if (location.hash === hash) store.refresh();
  else location.hash = hash;
}

export function toast(text, kind = "ok") {
  const box = document.getElementById("toasts");
  if (!box) return;
  const glyph = kind === "bad" || kind === "error" ? "!" : kind === "warn" ? "!" : "✓";
  const t = h("div", { class: ["toast", "toast-" + kind], role: "status" }, h("span", { class: "toast-g", "aria-hidden": "true" }, glyph), h("span", null, text));
  box.appendChild(t);
  setTimeout(() => {
    t.classList.add("toast-out");
    setTimeout(() => t.remove(), 260);
  }, 6000);
}

// ------------------------------------------------------------------ modal
let current = null;

/** Opens a modal <dialog>. Returns {body, close, setBody}. Esc and the close button dismiss it. */
export function openModal(title, opts = {}) {
  closeModal();
  const body = h("div", { class: "modal-b" });
  const titleId = "m-title-" + Math.random().toString(36).slice(2, 8);
  const dlg = h("dialog", { class: ["modal", opts.wide && "modal-wide"], "aria-labelledby": titleId },
    h("header", { class: "modal-h" },
      h("h2", { id: titleId }, title),
      h("button", { type: "button", class: "btn btn-ghost btn-icon", "aria-label": "Close", onclick: () => closeModal() }, "✕")),
    body);
  // Closed by Esc (the browser closes the dialog itself): tidy up the same way closeModal does.
  dlg.addEventListener("close", () => { if (current && current.dlg === dlg) { current = null; dlg.remove(); opts.onClose && opts.onClose(); } });
  dlg.addEventListener("click", (e) => { if (e.target === dlg) closeModal(); });
  document.body.appendChild(dlg);
  dlg.showModal();
  current = { dlg, body, onClose: opts.onClose };
  return { body, close: closeModal, setBody: (...nodes) => { clear(body); nodes.forEach((n) => n && body.appendChild(n)); } };
}

export function closeModal() {
  if (current) {
    const { dlg: d, onClose } = current;
    current = null;
    // Remove it here rather than waiting for the "close" event, which a background tab may delay.
    if (d.open) d.close();
    d.remove();
    onClose && onClose();
    return true;
  }
  return false;
}

export const modalOpen = () => !!current;
