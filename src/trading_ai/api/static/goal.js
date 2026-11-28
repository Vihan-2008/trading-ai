// Monthly goal: a yardstick the owner sets. It only measures; nothing in the app trades differently because of it.
import { h, api, cash, pct, isNum, keep, chip, errorBox, clear, meter, upDown } from "./dom.js";
import { store, openModal, closeModal, toast } from "./store.js";

const MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"];
const monthName = (key) => (key ? `${MONTHS[Number(key.slice(5, 7)) - 1]} ${key.slice(0, 4)}` : "");
const monthOnly = (key) => (key ? MONTHS[Number(key.slice(5, 7)) - 1] : "");
/** +$12.30 / −$4.10 / $0.00: a zero gets no sign. */
const signedCash = (v, cur) => (!isNum(v) ? "—" : Math.abs(v) < 0.005 ? cash(0, cur) : `${v > 0 ? "+" : "−"}${cash(Math.abs(v), cur)}`);
const FOOT = "A goal is a yardstick, not a promise. The app does not guarantee any profit and never takes more risk to reach it.";

/** [label, chip kind, sentence]. "Realistic so far" is info, never green: a paper record is not a promise. */
function verdictText(f) {
  const need = f.need_monthly, got = f.got_monthly;
  switch (f.verdict) {
    case "no_capital": return ["Cannot be judged", "muted", "No money has been put in yet, so there is nothing to compare the goal with."];
    case "too_early": return ["Too early to tell", "muted", `The goal needs ${pct(need)} a month on the money you have put in. The paper portfolios need at least 30 days of results before the app compares them with it.`];
    case "not_realistic_now": return ["Not realistic at present", "warn", `The goal needs ${pct(need)} a month, and the paper portfolios have not made money so far.`];
    case "realistic": return ["Realistic so far", "info", `The goal needs ${pct(need)} a month; the paper portfolios have made about ${pct(got)} a month. Past results do not predict future returns.`];
    case "stretch": return ["A stretch", "warn", `The goal needs ${pct(need)} a month; the paper portfolios have made about ${pct(got)} a month. Reaching it would take results well above the record so far.`];
    default: return ["Not realistic with this capital", "bad", `The goal needs ${pct(need)} a month on the money you have put in (about ${pct(f.need_yearly, 0)} a year). Very few investors make that for long.`];
  }
}

function itemsList(goal) {
  const items = goal.items || [];
  if (!items.length) return null;
  return keep("goal-items", `What it adds up to (${items.length} item${items.length > 1 ? "s" : ""})`,
    h("ul", { class: "goal-items" }, items.map((i) => h("li", null, h("span", null, i.name), h("span", { class: "num" }, cash(i.amount, goal.currency))))));
}

/** Home: the "Monthly goal" card, or its empty state. */
export function goalSection(state, sectionFn) {
  const edit = (e) => openGoal(state, e.currentTarget);
  if (!state) return null;
  const g = state.goal;
  if (!g) {
    return sectionFn("Monthly goal", { id: "goal", cls: "goal-empty" },
      h("p", null, "No monthly goal. Set one to see how your results compare with it. A goal only measures; it never changes how the app trades."),
      h("p", null, h("button", { type: "button", class: "btn", onclick: edit }, "Set a goal")));
  }
  const cur = g.currency, m = state.month, f = state.feasibility;
  const reached = isNum(m.made) && m.made >= m.target;
  const [vLabel, vKind, vText] = verdictText(f);
  const progress = isNum(m.made)
    ? [h("p", { class: "goal-prog" }, `This month so far: ${signedCash(m.made, cur)} of ${cash(m.target, cur)}`,
        reached ? [" ", chip("Reached this month", "ok")] : null),
      h("div", { class: "goal-meter" }, meter(Math.max(0, m.made), m.target, { label: `Progress toward this month's goal: ${cash(m.made, cur)} of ${cash(m.target, cur)}`, warnAt: 2 })),
      h("p", { class: "goal-sub small muted" }, `Locked in by selling: ${signedCash(m.locked_in, cur)} · Still open: ${signedCash(m.open, cur)} · ${m.days_left ? `${m.days_left} day${m.days_left === 1 ? "" : "s"} left in ${monthOnly(m.key)} after today` : `Last day of ${monthOnly(m.key)}`} (UTC)`)]
    : [h("p", { class: "goal-prog" }, "No results for this month yet.")];
  const hist = state.history || [];
  return sectionFn("Monthly goal", { id: "goal", meta: h("button", { type: "button", class: "btn btn-sm", onclick: edit }, "Edit") },
    h("p", { class: "goal-amt" }, h("span", { class: "num" }, cash(m.target, cur)), h("span", { class: "muted" }, " a month")),
    m.raised_from ? h("p", { class: "small muted" }, `Raised from ${cash(m.raised_from.amount, cur)} after ${monthName(m.raised_from.month)} reached its goal.`) : null,
    g.raise_on && !m.raised_from ? h("p", { class: "small muted" }, `Rises by ${g.raise_pct}% after each month that reaches it.`) : null,
    itemsList(g),
    progress,
    m.left_out && m.left_out.length ? h("p", { class: "small muted" }, "Rupee portfolios are left out of this total because no exchange rate is stored yet.") : null,
    h("div", { class: "goal-verdict" }, chip(vLabel, vKind), h("p", null, vText)),
    keep("goal-how", "How this is worked out",
      h("ul", { class: "goal-how" },
        f.verdict === "too_early" ? null : h("li", null, isNum(f.need_monthly) ? `The goal is ${pct(f.need_monthly)} a month of the ${cash(f.capital, cur)} you have put in, about ${pct(f.need_yearly, 0)} a year (not compounded).` : "No money has been put in yet, so there is nothing to measure against."),
        state.record.left_out && state.record.left_out.length ? h("li", null, "Rupee portfolios are left out because no exchange rate is stored yet.") : null,
        h("li", null, state.record.days >= 30
          ? `The paper portfolios made ${upDown(state.record.profit, cur)} on ${cash(state.record.contributed, cur)} put in over ${Math.round(state.record.days)} days${isNum(f.got_monthly) ? `, about ${pct(f.got_monthly)} a month` : ""}.`
          : `The paper portfolios have ${Math.round(state.record.days)} days of results; the comparison starts at 30.`),
        isNum(f.need_monthly_trading) ? h("li", null, `On the short-term trading portfolios alone (${cash(f.trading_capital, cur)} put in), it would need ${pct(f.need_monthly_trading)} a month.`) : null,
        h("li", null, `"Realistic" needs no more than ${pct(f.ceilings.realistic, 0)} a month and a record that already covers it; "a stretch" no more than ${pct(f.ceilings.stretch, 0)} and up to twice the record.`))),
    h("p", { class: "goal-take" }, h("strong", null, "What it would take: "), isNum(f.capital_needed)
      ? `at the rate the paper portfolios have made so far, about ${cash(f.capital_needed, cur, 0)} in the portfolios. Past results do not predict future returns.`
      : "there is not enough of a positive record yet to estimate it."),
    hist.length ? keep("goal-hist", "Past months", h("ul", { class: "goal-hist" }, hist.map((x) => h("li", null,
      h("span", null, monthName(x.month)),
      h("span", { class: "num" }, isNum(x.made) ? `${upDown(x.made, cur)} of ${cash(x.goal, cur)}` : "no results"),
      x.met ? chip("Reached", "ok") : chip("Not reached", "muted"))))) : null,
    h("p", { class: "help goal-foot" }, FOOT));
}

/** Settings: one row that shows the goal and opens the same dialog. */
export function goalSettings(state, sectionFn) {
  const g = state && state.goal;
  return sectionFn("Monthly goal", { id: "set-goal", meta: h("button", { type: "button", class: "btn btn-sm", onclick: (e) => openGoal(state, e.currentTarget) }, g ? "Edit" : "Set a goal") },
    h("p", { class: "help" }, g
      ? `${cash(g.monthly, g.currency)} a month${g.raise_on ? `, rising by ${g.raise_pct}% after each month that reaches it` : ""}. Shown on Home. A goal only measures; it never changes how the app trades.`
      : "No monthly goal. Set one to see how your results compare with it. A goal only measures; it never changes how the app trades."));
}

export function openGoal(state, opener) {
  const g = (state && state.goal) || null;
  // focus goes back to the button that opened it (a save re-renders the page, so only if it is still there)
  const m = openModal(g ? "Edit monthly goal" : "Set a monthly goal", { onClose: () => { if (opener && opener.isConnected) opener.focus(); } });
  const out = h("div", { class: "form-errs", "aria-live": "polite" });
  let useList = !!(g && g.items && g.items.length);
  const rc = (store.overview && store.overview.reporting_currency) || "USD";
  const curSel = h("select", { id: "goal-cur" }, ["USD", "INR"].map((c) => h("option", { value: c, selected: (g ? g.currency : rc) === c }, c === "USD" ? "US dollars" : "Indian rupees")));
  const amount = h("input", { id: "goal-amt", type: "number", min: "0.01", step: "any", inputmode: "decimal", value: g && !useList ? String(g.monthly) : "" });
  const rows = h("ul", { class: "goal-rows" });
  const total = h("p", { class: "goal-total", "aria-live": "polite" });
  const raiseOn = h("input", { id: "goal-raise", type: "checkbox", checked: !!(g && g.raise_on) });
  const raisePct = h("input", { id: "goal-pct", type: "number", min: "1", max: "100", step: "1", inputmode: "numeric", value: String(g ? g.raise_pct : 10), "aria-label": "Raise by, in percent", "aria-describedby": null });
  const one = h("div", { class: "goal-one" }, h("div", { class: "field" }, h("label", { for: "goal-amt" }, "Amount each month"), h("div", { class: "field-in" }, amount)));
  const list = h("div", { class: "goal-list" },
    h("div", { class: "goal-cols", "aria-hidden": "true" }, h("span", null, "Name"), h("span", null, "Price a month")), rows,
    h("button", { type: "button", class: "btn btn-sm", onclick: () => { addRow("", ""); rows.lastChild.querySelector("input").focus(); } }, "Add an item"), total);
  let n = 0;
  function addRow(name, amt) {
    const id = ++n;
    const nm = h("input", { type: "text", maxlength: "60", value: name, "aria-label": `Item ${id} name`, placeholder: "What it pays for", oninput: sum });
    const am = h("input", { type: "number", min: "0.01", step: "any", inputmode: "decimal", value: amt === "" ? "" : String(amt), "aria-label": `Item ${id} price`, placeholder: "Price", oninput: sum });
    const li = h("li", null, nm, am, h("button", { type: "button", class: "btn btn-ghost btn-icon goal-x", "aria-label": `Remove item ${id}`, title: "Remove", onclick: () => { li.remove(); sum(); } }, "×"));
    rows.appendChild(li);
    sum();
  }
  function sum() {
    const t = [...rows.querySelectorAll("li")].reduce((a, li) => a + (Number(li.children[1].value) || 0), 0);
    total.textContent = `Total: ${cash(t, curSel.value)} a month`;
  }
  (g && g.items && g.items.length ? g.items : [{ name: "", amount: "" }]).forEach((i) => addRow(i.name, i.amount));
  const show = () => { one.hidden = useList; list.hidden = !useList; raisePct.disabled = !raiseOn.checked; };
  raiseOn.addEventListener("change", show);
  curSel.addEventListener("change", sum);
  const kind = h("fieldset", { class: "choices choices-inline" }, h("legend", null, "How to set it"),
    [["one", "One amount"], ["list", "Add up a list"]].map(([v, t]) => h("label", { class: "choice choice-sm", for: "goal-k-" + v },
      h("input", { id: "goal-k-" + v, type: "radio", name: "goal-kind", value: v, checked: (v === "list") === useList, onchange: () => { useList = v === "list"; show(); } }),
      h("span", { class: "choice-t" }, t))));
  const actions = h("div", { class: "modal-actions" });
  const save = h("button", { type: "submit", class: "btn btn-primary" }, "Save goal");
  function normalActions() {
    clear(actions).append(...[
      g ? h("button", { type: "button", class: "btn btn-ghost goal-remove", onclick: confirmRemove }, "Remove goal") : null,
      h("button", { type: "button", class: "btn", onclick: closeModal }, "Cancel"), save].filter(Boolean));
  }
  function confirmRemove() {
    const rm = h("button", { type: "button", class: "btn btn-danger", onclick: async () => {
      rm.disabled = true;
      try { await api.del("goal"); closeModal(); toast("Goal removed"); store.refresh(); } catch (e) { clear(out).appendChild(errorBox(e.errors)); rm.disabled = false; }
    } }, "Remove");
    clear(actions).append(h("p", { class: "goal-confirm" }, "Remove the goal? Your results are not affected."), h("button", { type: "button", class: "btn", onclick: () => { normalActions(); } }, "Keep"), rm);
    rm.focus();
  }
  normalActions();
  m.setBody(h("form", { class: "modal-form", novalidate: true, onsubmit: async (e) => {
    e.preventDefault();
    clear(out);
    const body = { currency: curSel.value, raise_on: raiseOn.checked, raise_pct: Number(raisePct.value) || 10, items: [], monthly: null };
    if (useList) {
      const items = [...rows.querySelectorAll("li")].map((li) => ({ name: li.children[0].value.trim(), amount: Number(li.children[1].value) }))
        .filter((i) => i.name || i.amount);
      if (!items.length) { out.appendChild(errorBox(["Add at least one item."])); return; }
      if (items.some((i) => !i.name || !(i.amount > 0))) { out.appendChild(errorBox(["Give each item a name and a price above zero."])); return; }
      body.items = items;
    } else {
      const v = Number(amount.value);
      if (!(v > 0)) { out.appendChild(errorBox(["Enter an amount above zero."])); amount.focus(); return; }
      body.monthly = v;
    }
    if (body.raise_on && !(body.raise_pct >= 1 && body.raise_pct <= 100)) { out.appendChild(errorBox(["Choose a raise between 1% and 100%."])); return; }
    save.disabled = true;
    try { await api.put("goal", body); closeModal(); toast("Goal saved"); store.refresh(); }
    catch (er) { out.appendChild(errorBox(er.errors)); save.disabled = false; }
  } },
    h("p", null, "A goal is a yardstick. The app never makes trades bigger or takes more risk to reach it, and no profit is guaranteed."),
    kind, one, list,
    h("div", { class: "field" }, h("label", { for: "goal-cur" }, "Currency"), h("div", { class: "field-in" }, curSel)),
    h("div", { class: "goal-raise" },
      h("div", { class: "goal-raise-on" }, raiseOn, h("label", { for: "goal-raise" }, "Raise the goal after each month that reaches it")),
      h("p", { class: "goal-pct" }, h("label", { for: "goal-pct" }, "by"), raisePct, h("span", { "aria-hidden": "true" }, "%")),
      h("p", { class: "help" }, "Changing the amount starts the raises again.")),
    out, actions));
  show();
  (useList ? rows.querySelector("input") : amount).focus();
}
