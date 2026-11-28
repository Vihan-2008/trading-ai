// Plain-language glossary and the "?" popover. One object holds every definition so wording stays consistent.
import { h } from "./dom.js";

export const GLOSSARY = {
  equity: ["Equity", "Everything a book is worth right now: cash plus the current value of its holdings. Example: $1,000 cash + 0.01 BTC at $65,000 = $1,650 equity."],
  pnl: ["P&L (profit and loss)", "How much the book gained or lost, after fees. Money you added is not counted: add $1,000 and the book is worth $1,000 more, but P&L stays the same."],
  unrealized: ["Unrealized P&L", "Gain or loss on positions you still hold, at today's price. Bought 0.01 BTC at $60,000 and it is now $65,000: +$50 unrealized until you sell."],
  realized: ["Realized P&L", "Gain or loss locked in when a position is sold. Sell that 0.01 BTC at $65,000 and the $50 becomes realized."],
  contribution: ["Contribution vs profit", "A contribution is new paper money you put in; profit is what the market added. $5,000 in + $200 market gain = $5,200 equity, P&L +$200."],
  drift: ["Drift", "How far an asset's share has moved from its target. Target 60%, now 64%: drift is +4 points, so new cash goes to the other assets first."],
  rebalance: ["Rebalance", "Buying or selling to bring holdings back to their target shares. With a 5-point threshold, BTC at 66% against a 60% target would trigger it."],
  cash_reserve: ["Cash reserve", "A share of the book that always stays as cash. With $10,000 and a 5% reserve, $500 is never invested."],
  scheduled_purchase: ["Scheduled purchase (DCA)", "Investing spare cash on a fixed schedule instead of guessing the best day, also called dollar-cost averaging. Example: every Monday, invest whatever cash is above the reserve."],
  stop: ["Stop", "A price at which a trade is closed to cap the loss. Bought at $65,000 with a stop at $64,200: if price falls to $64,200 the position is sold."],
  target: ["Target", "A price at which a trade is closed to take the profit. Bought at $65,000 with a target at $66,700: reaching it sells the position."],
  time_exit: ["Time exit", "A trade is closed after a maximum holding time, win or lose. With 48 hours, a trade opened Monday 10:00 closes by Wednesday 10:00."],
  atr: ["ATR (average true range)", "The typical size of one candle's price move. If BTC's 1-hour ATR is $420, a 2× ATR stop sits $840 below the entry."],
  r_multiple: ["R multiple", "Profit measured in units of the amount risked. Risk $20 to the stop with a 2R target: hitting the target earns about $40."],
  open_risk: ["Open risk", "What you would lose if every open position hit its stop now. Two positions each $10 above their stops: open risk $20."],
  slippage: ["Slippage", "The difference between the quoted price and the simulated fill price. Mid $65,000 and fill $65,013: about 2 bps (0.02%) slippage."],
  fee: ["Fee", "What the exchange or broker would charge for the trade; the simulation charges it too. An 0.8% fee on a $500 buy is $4."],
  spread: ["Spread", "The gap between the best buy and sell price. Bid $64,990, ask $65,010: $20 spread, about 0.03%."],
  paper_fill: ["Paper fill", "A simulated execution: the app records a buy or sell at a realistic price, but no real order is sent. Labelled PAPER everywhere."],
  forecast_band: ["Forecast band", "The range a price model (Kronos) expects the price to stay in, drawn as a violet area. A band of $64,400–$65,900 means most sampled paths ended inside it; it is not a promise."],
  evidence_cutoff: ["Evidence cutoff", "The latest moment of data the desk was allowed to see for a decision. News or prices after 12:25 UTC could not influence a decision with a 12:25 cutoff."],
  deferred: ["Deferred / skipped", "Deferred means the decision waits and is retried (for example, the AI budget ran out). Skipped means the desk looked and chose not to trade, which is normal."],
  kill_switch: ["Kill switch", "A system-wide stop that blocks all new entries for every book. Exits still run so positions can be closed."],
  daily_loss: ["Daily loss limit", "The most a trading book may lose in one day before new entries stop. 2% of $4,000 is $80; after an $80 loss the book only manages exits until tomorrow."],
  reduce_only: ["Reduce-only", "An order that can only shrink a position, never open or enlarge one. Selling 0.01 BTC you hold is reduce-only; buying more is not."],
  official_close: ["Official close (NSE)", "The exchange's official closing price for the day, published after the session. Indian orders here fill at that price, after about 7 pm IST."],
  iex_quote: ["IEX quote", "The best bid and ask from the IEX exchange, one of many US venues. It is a good guide but can differ slightly from the national best price."],
  short_selling: ["Selling short", "Selling something first and buying it back later, hoping the price falls in between. Sell 1 ETH short at $3,000 and buy it back at $2,800: $200 gained before costs. If it rises to $3,200 instead, $200 is lost. Paper only, and only on trading books in markets where it is switched on."],
  short_owed: ["Owed back on short sales", "What it would cost right now to buy back everything the book has sold short. It goes up when those prices rise."],
  borrow_cost: ["Borrowing cost", "What is sold short has to be borrowed, and borrowing is charged every hour while the short sale is open. At 10% a year, a $1,000 short sale costs about $0.27 a day."],
  buying_power: ["Cash free to use", "Cash the book can spend or you can take out. Money received from a short sale is not included: it is owed back when the short sale is closed."],
  risk_per_trade: ["Risk per trade", "How much equity a trade loses if its stop is hit. 0.5% of $4,000 is $20, plus fees."],
  twr: ["Time-weighted return", "Return that ignores when money was added or removed, so contributions do not inflate it. Useful to compare books of different sizes."],
  webhook: ["Webhook", "A web address another service calls to start something. Here, the app calls your Grok Bot routine's webhook when a decision needs a review, about once per real decision."],
  mcp_connector: ["MCP connector", "A secure link that lets your Grok Bot use this app's review tools. The Bot can read a review pack and submit a review; it cannot move money or place orders."],
  routine: ["Routine", "A saved task in Grok Bot that runs when its webhook is called. Each run uses one review from your Grok plan's usage."],
  satellite: ["Satellite", "Up to 10% of an investing book may hold names your Grok Bot researched, such as politicians' disclosed trades, big funds' 13F moves or Indian bulk deals. Each has its own stop (e.g. sold at −15%) and time limit (e.g. 180 days), and rebalancing never sells it."],
  limits_mode: ["Auto order limits", "Order sizes follow the money in the book instead of fixed amounts. With $20 in a trading book, one order is at most $5 (25%); with $4,000 it is at most $1,000."],
  replay: ["Replay", "A historical simulation: settings are run over stored past candles, after costs. Results on held-out data that the settings were not tuned on count most."],
};

let pop = null;
let owner = null;
let seq = 0;

function closePop(focusBack) {
  if (!pop) return;
  pop.remove();
  if (owner) {
    owner.setAttribute("aria-expanded", "false");
    if (focusBack) owner.focus();
  }
  pop = null;
  owner = null;
}

document.addEventListener("keydown", (e) => { if (e.key === "Escape" && pop) { e.stopPropagation(); closePop(true); } }, true);
document.addEventListener("click", (e) => { if (pop && !pop.contains(e.target) && e.target !== owner && !(owner && owner.contains(e.target))) closePop(false); });
window.addEventListener("hashchange", () => closePop(false));

function openPop(btn, key) {
  if (owner === btn) { closePop(true); return; }
  closePop(false);
  const [title, text] = GLOSSARY[key];
  const id = "gl-" + ++seq;
  pop = h("div", { class: "gloss-pop", id, role: "dialog", "aria-label": title },
    h("p", { class: "gloss-t" }, title), h("p", null, text),
    h("button", { type: "button", class: "btn btn-sm", onclick: () => closePop(true) }, "Close"));
  document.body.appendChild(pop);
  owner = btn;
  btn.setAttribute("aria-expanded", "true");
  btn.setAttribute("aria-controls", id);
  const r = btn.getBoundingClientRect();
  const w = Math.min(320, window.innerWidth - 24);
  pop.style.width = w + "px";
  pop.style.left = Math.max(12, Math.min(window.innerWidth - w - 12, r.left + window.scrollX - 12)) + "px";
  pop.style.top = (r.bottom + window.scrollY + 6) + "px";
  pop.querySelector("button").focus();
}

export const popOpen = () => !!pop;

/** "?" button explaining a term. */
export function q(key) {
  const g = GLOSSARY[key];
  if (!g) return null;
  return h("button", { type: "button", class: "gloss", "aria-label": `What is ${g[0]}?`, "aria-expanded": "false", "aria-haspopup": "dialog",
    onclick: (e) => { e.stopPropagation(); openPop(e.currentTarget, key); } }, "?");
}

/** Label text followed by its "?" button. */
export function term(text, key) {
  return h("span", { class: "term" }, text, q(key));
}
