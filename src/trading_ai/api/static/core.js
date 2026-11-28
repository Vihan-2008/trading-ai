// Depth layer: the Fund Core (a small gyroscope of three rings, one per market), the pointer lean and card tilt,
// and the shared idle / connection state the CSS floor reads. Decorative only: the canvas is aria-hidden and
// draws no amounts; every number it reflects is written out in words beside it.
//
// The page re-renders every 10 s (app.js replaces #main's children), so nothing here lives inside a view: the
// canvas is one module-level node that each render re-parents (a canvas keeps its bitmap when moved), and all
// motion state is kept in this module.

const MARKETS = ["crypto", "us", "in"];
const LABEL = { crypto: "CR", us: "US", in: "IN" };
// radius (share of R), tilt about X, roll about Z, spin direction
const RINGS = [[0.92, 64, -18, 1], [0.70, 48, 38, -1], [0.48, -62, 82, 1]];
const SEG = 60; // 6 degree segments
const STEP = (2 * Math.PI) / SEG;
const PRECESS = (5 * Math.PI) / 180; // per second
const SPIN = (16 * Math.PI) / 180; // per second, times the market's size multiplier
const FRAME_MS = 1000 / 30;
const IDLE_MS = 60000;
const WAKE_MS = 4000;
const PULSE_MS = 900;
const DEG = Math.PI / 180;

const root = document.documentElement;
const mq = (q) => matchMedia(q);
const reducedQ = mq("(prefers-reduced-motion: reduce)");
const darkQ = mq("(prefers-color-scheme: dark)");
const tiltQ = mq("(hover: hover) and (pointer: fine) and (prefers-reduced-motion: no-preference)");

const node = document.createElement("div");
node.className = "core";
node.setAttribute("aria-hidden", "true");
const canvas = document.createElement("canvas");
node.appendChild(canvas);
const ctx = canvas.getContext("2d");

// projected points per ring: x, y, depth (0 far .. 1 near), SEG + 1 entries; allocated once
const PX = RINGS.map(() => new Float32Array(SEG + 1));
const PY = RINGS.map(() => new Float32Array(SEG + 1));
const PZ = RINGS.map(() => new Float32Array(SEG + 1));

let data = { markets: [], pnlFrac: null };
let link = { offline: false, fresh: {}, halted: {} };
let tok = {};
let dark = true;
const spin = [0, 0.9, 2.1];
let precess = 0.3;
let leanX = 0, leanY = 0, leanTX = 0, leanTY = 0;
let pulseAt = -1e9, wakeUntil = 0, lastInput = performance.now(), idle = false;
let visible = !document.hidden, onScreen = false;
let raf = 0, lastFrame = 0, lastTick = 0;
let cssW = 0;

// ------------------------------------------------------------------ tokens and theme
function readTokens() {
  const cs = getComputedStyle(root);
  const v = (n) => cs.getPropertyValue(n).trim();
  tok = { accent: v("--accent"), warn: v("--warn"), down: v("--down"), up: v("--up"), muted: v("--muted"),
    line: v("--line-2"), text: v("--text"), mono: v("--mono") || "monospace" };
  const t = root.getAttribute("data-theme");
  dark = t === "system" ? darkQ.matches : t !== "light";
}

// ------------------------------------------------------------------ public API
/** Put the Core into a hero. `markets`: [{key, share, riskMult}] in any order; pnlFrac: profit / money put in. */
export function mountCore(host, d) {
  data = d || { markets: [], pnlFrac: null };
  host.classList.add("core-host");
  host.appendChild(node);
  requestAnimationFrame(() => { sizeCanvas(); draw(performance.now()); schedule(); });
}

/** Connection state from the overview, after every refresh. */
export function setCoreLink(l) {
  link = l;
  root.dataset.link = l.offline ? "down" : "up";
  draw(performance.now());
  schedule();
}

/** A refresh succeeded: send a pulse from the centre. `changed`: some number on the page moved. */
export function pulseCore(changed) {
  const now = performance.now();
  pulseAt = now;
  if (changed && idle) wakeUntil = now + WAKE_MS;
  schedule();
}

// ------------------------------------------------------------------ geometry
function project(R, cx, cy, tNow) {
  const prec = reducedQ.matches ? 25 * DEG : precess;
  const cy1 = Math.cos(prec + leanY), sy1 = Math.sin(prec + leanY);
  const cx1 = Math.cos(leanX), sx1 = Math.sin(leanX);
  const d = 3.4 * R;
  for (let i = 0; i < RINGS.length; i++) {
    const [rk, tiltD, rollD, dir] = RINGS[i];
    const r = rk * R, ca = Math.cos(tiltD * DEG), sa = Math.sin(tiltD * DEG), cb = Math.cos(rollD * DEG), sb = Math.sin(rollD * DEG);
    const s0 = spin[i] * dir;
    for (let j = 0; j <= SEG; j++) {
      const th = s0 + dir * j * STEP;
      const x = r * Math.cos(th), y0 = r * Math.sin(th);
      // tilt about X (z starts at 0)
      const y1 = y0 * ca, z1 = y0 * sa;
      // roll about Z
      const x2 = x * cb - y1 * sb, y2 = x * sb + y1 * cb;
      // precess (plus pointer lean) about Y, then lean about X
      const x3 = x2 * cy1 + z1 * sy1, z3 = -x2 * sy1 + z1 * cy1;
      const y4 = y2 * cx1 - z3 * sx1, z4 = y2 * sx1 + z3 * cx1;
      const k = d / (d - z4);
      PX[i][j] = cx + x3 * k;
      PY[i][j] = cy - y4 * k;
      PZ[i][j] = Math.max(0, Math.min(1, (z4 / r + 1) / 2));
    }
  }
  return tNow;
}

// a point on ring i at segment position f (0..SEG), interpolated
function at(i, f) {
  const j = Math.max(0, Math.min(SEG - 1, Math.floor(f))), u = f - j;
  return [PX[i][j] + (PX[i][j + 1] - PX[i][j]) * u, PY[i][j] + (PY[i][j + 1] - PY[i][j]) * u, PZ[i][j] + (PZ[i][j + 1] - PZ[i][j]) * u];
}

// ------------------------------------------------------------------ drawing
function sizeCanvas() {
  const w = canvas.clientWidth;
  if (!w) return;
  cssW = w;
  const dpr = Math.min(window.devicePixelRatio || 1, 2);
  const px = Math.round(w * dpr);
  if (canvas.width !== px) { canvas.width = px; canvas.height = px; }
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
}

function marketState(k) {
  const m = data.markets.find((x) => x.key === k);
  const share = m && typeof m.share === "number" && Number.isFinite(m.share) ? Math.max(0, Math.min(1, m.share)) : null;
  const mult = m && typeof m.riskMult === "number" && Number.isFinite(m.riskMult) ? m.riskMult : 1;
  return { share, mult, halted: !!(link.halted && link.halted[k]), fresh: !link.offline && !!(link.fresh && link.fresh[k]) };
}

function draw(now) {
  if (!cssW) return;
  const W = cssW, R = 0.46 * W, cx = W / 2, cy = W / 2;
  const still = reducedQ.matches;
  ctx.clearRect(0, 0, W, W);
  project(R, cx, cy, now);
  ctx.lineCap = "round";
  const small = W < 150;
  for (let i = 0; i < RINGS.length; i++) {
    const k = MARKETS[i], st = marketState(k);
    // track
    ctx.globalAlpha = 0.45;
    ctx.strokeStyle = tok.line;
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(PX[i][0], PY[i][0]);
    for (let j = 1; j <= SEG; j++) ctx.lineTo(PX[i][j], PY[i][j]);
    ctx.stroke();
    if (st.share === null) continue;
    const color = st.halted ? tok.down : st.mult < 0.999 ? tok.warn : tok.accent;
    const lit = st.share * SEG;
    const dim = (st.fresh ? 1 : 0.75) * (st.halted ? 0.8 : 1);
    for (let j = 0; j < Math.ceil(lit); j++) {
      if (!st.fresh && j % 2) continue; // old prices or market closed: dashed
      const f1 = Math.min(lit, j + 1), z = (PZ[i][j] + PZ[i][Math.min(SEG, j + 1)]) / 2;
      const [x0, y0] = at(i, j), [x1, y1] = at(i, f1);
      if (dark) { // soft glow under the lit arc (no shadowBlur)
        ctx.globalAlpha = 0.16 * dim;
        ctx.strokeStyle = color;
        ctx.lineWidth = 7;
        ctx.beginPath(); ctx.moveTo(x0, y0); ctx.lineTo(x1, y1); ctx.stroke();
      }
      ctx.globalAlpha = (0.35 + 0.65 * z) * dim;
      ctx.strokeStyle = color;
      ctx.lineWidth = 1.5 + 1.5 * z;
      ctx.beginPath(); ctx.moveTo(x0, y0); ctx.lineTo(x1, y1); ctx.stroke();
    }
    // brake caliper: a short radial tick just behind the arc's tail
    if (st.mult < 0.999 && !st.halted) caliper(i, R, cx, cy);
    // market code at the arc's leading end, pushed 10 px outward from the centre
    if (!small) {
      const [lx, ly, lz] = at(i, Math.min(SEG, lit));
      const dx = lx - cx, dy = ly - cy, len = Math.hypot(dx, dy) || 1;
      LBL[i][0] = lx + (dx / len) * 10; LBL[i][1] = ly + (dy / len) * 10; LBL[i][2] = lz; LBL[i][3] = 1;
    }
    // fresh prices: a dot travels the ring once every 4 s
    if (st.fresh && !st.halted && !still) {
      const f = ((now / 4000) % 1) * SEG;
      const [dx, dy, dz] = at(i, f);
      ctx.globalAlpha = 0.5 + 0.5 * dz;
      ctx.fillStyle = tok.text;
      ctx.beginPath(); ctx.arc(dx, dy, 2.2, 0, 2 * Math.PI); ctx.fill();
    }
  }
  if (!small) labels();
  // nucleus
  const p = data.pnlFrac;
  const nc = typeof p !== "number" || !Number.isFinite(p) || Math.abs(p) < 0.001 ? tok.muted : p > 0 ? tok.up : tok.down;
  ctx.globalAlpha = 0.35; ctx.strokeStyle = tok.muted; ctx.lineWidth = 1;
  ctx.beginPath(); ctx.arc(cx, cy, 7, 0, 2 * Math.PI); ctx.stroke();
  ctx.globalAlpha = 1; ctx.fillStyle = nc;
  ctx.beginPath(); ctx.arc(cx, cy, 3, 0, 2 * Math.PI); ctx.fill();
  // heartbeat pulse after a refresh
  const pk = (now - pulseAt) / PULSE_MS;
  if (!still && pk >= 0 && pk < 1) {
    const e = 1 - Math.pow(1 - pk, 3);
    ctx.globalAlpha = 0.6 * (1 - pk); ctx.strokeStyle = tok.accent; ctx.lineWidth = 1;
    ctx.beginPath(); ctx.arc(cx, cy, 5 + 21 * e, 0, 2 * Math.PI); ctx.stroke();
  }
  ctx.globalAlpha = 1;
}

// label positions per ring: x, y, depth, shown; reused every frame
const LBL = RINGS.map(() => new Float32Array(4));

function labels() {
  // an inner ring's label that sits on an outer one's moves down a line
  for (let i = 1; i < RINGS.length; i++) {
    for (let o = 0; o < i; o++) {
      if (LBL[i][3] && LBL[o][3] && Math.abs(LBL[i][0] - LBL[o][0]) < 22 && Math.abs(LBL[i][1] - LBL[o][1]) < 14) LBL[i][1] = LBL[o][1] + 14;
    }
  }
  ctx.font = `600 11px ${tok.mono}`;
  ctx.textAlign = "center"; ctx.textBaseline = "middle";
  ctx.fillStyle = tok.text;
  for (let i = 0; i < RINGS.length; i++) {
    if (!LBL[i][3]) continue;
    ctx.globalAlpha = LBL[i][2] < 0.5 ? 0.5 : 0.85;
    ctx.fillText(LABEL[MARKETS[i]], LBL[i][0], LBL[i][1]);
    LBL[i][3] = 0;
  }
}

function caliper(i, R, cx, cy) {
  // the tail is segment 0; place the tick one segment behind it, radially in the ring's plane
  const [rk, tiltD, rollD, dir] = RINGS[i];
  const th = spin[i] * dir - dir * STEP;
  const prec = reducedQ.matches ? 25 * DEG : precess;
  const pt = (r) => {
    const x = r * Math.cos(th), y0 = r * Math.sin(th);
    const ca = Math.cos(tiltD * DEG), sa = Math.sin(tiltD * DEG), cb = Math.cos(rollD * DEG), sb = Math.sin(rollD * DEG);
    const y1 = y0 * ca, z1 = y0 * sa;
    const x2 = x * cb - y1 * sb, y2 = x * sb + y1 * cb;
    const cy1 = Math.cos(prec + leanY), sy1 = Math.sin(prec + leanY), cx1 = Math.cos(leanX), sx1 = Math.sin(leanX);
    const x3 = x2 * cy1 + z1 * sy1, z3 = -x2 * sy1 + z1 * cy1;
    const y4 = y2 * cx1 - z3 * sx1, z4 = y2 * sx1 + z3 * cx1;
    const k = (3.4 * R) / (3.4 * R - z4);
    return [cx + x3 * k, cy - y4 * k];
  };
  const [a0, b0] = pt(rk * R - 0.08 * R), [a1, b1] = pt(rk * R + 0.08 * R);
  ctx.globalAlpha = 0.9; ctx.strokeStyle = tok.warn; ctx.lineWidth = 2;
  ctx.beginPath(); ctx.moveTo(a0, b0); ctx.lineTo(a1, b1); ctx.stroke();
}

// ------------------------------------------------------------------ loop
function shouldRun() {
  return node.isConnected && visible && onScreen && !reducedQ.matches && !link.offline
    && (!idle || performance.now() < wakeUntil);
}

function schedule() {
  if (shouldRun()) {
    if (!raf) { lastTick = performance.now(); raf = requestAnimationFrame(frame); }
  } else if (raf) {
    cancelAnimationFrame(raf);
    raf = 0;
    draw(performance.now());
  }
}

function frame(t) {
  raf = 0;
  if (!shouldRun()) { draw(t); return; }
  if (t - lastFrame >= FRAME_MS - 1) {
    const dt = Math.min(0.1, (t - lastTick) / 1000);
    lastTick = t;
    lastFrame = t;
    precess += PRECESS * dt;
    for (let i = 0; i < RINGS.length; i++) {
      const st = marketState(MARKETS[i]);
      if (!st.halted) spin[i] += SPIN * Math.max(0, Math.min(1, st.mult)) * dt;
    }
    leanX += (leanTX - leanX) * 0.08;
    leanY += (leanTY - leanY) * 0.08;
    draw(t);
  }
  raf = requestAnimationFrame(frame);
}

// ------------------------------------------------------------------ observers
new IntersectionObserver((es) => { onScreen = es.some((e) => e.isIntersecting); schedule(); }).observe(canvas);
new ResizeObserver(() => { sizeCanvas(); draw(performance.now()); }).observe(canvas);
document.addEventListener("visibilitychange", () => { visible = !document.hidden; schedule(); });
new MutationObserver(() => { readTokens(); draw(performance.now()); }).observe(root, { attributes: true, attributeFilter: ["data-theme"] });
const retheme = () => { readTokens(); draw(performance.now()); schedule(); };
darkQ.addEventListener("change", retheme);
reducedQ.addEventListener("change", retheme);

// idle: after a minute without input the floor pauses and the Core rests on its current frame
function markInput() {
  lastInput = performance.now();
  if (idle) { idle = false; delete root.dataset.idle; schedule(); }
}
for (const ev of ["pointermove", "pointerdown", "keydown", "wheel", "touchstart"]) window.addEventListener(ev, markInput, { passive: true });
setInterval(() => {
  if (!idle && performance.now() - lastInput > IDLE_MS) { idle = true; root.dataset.idle = ""; schedule(); }
}, 5000);

// ------------------------------------------------------------------ pointer: Core lean and market-card tilt
const mainEl = document.getElementById("main");
let pointer = null, tiltRaf = 0, tilted = null;

function applyTilt(card, x, y, instant) {
  const r = card.getBoundingClientRect();
  const px = (x - r.left) / r.width, py = (y - r.top) / r.height;
  if (instant) card.style.transition = "none";
  card.style.setProperty("--ry", ((px - 0.5) * 7).toFixed(2) + "deg");
  card.style.setProperty("--rx", ((0.5 - py) * 7).toFixed(2) + "deg");
  card.style.setProperty("--mx", (px * 100).toFixed(1) + "%");
  card.style.setProperty("--my", (py * 100).toFixed(1) + "%");
  card.dataset.tilt = "";
  if (instant) requestAnimationFrame(() => { card.style.transition = ""; });
}

function clearTilt() {
  if (!tilted) return;
  delete tilted.dataset.tilt;
  for (const v of ["--rx", "--ry", "--mx", "--my"]) tilted.style.removeProperty(v);
  tilted = null;
}

function onPointer() {
  tiltRaf = 0;
  if (!pointer) return;
  const { x, y, target } = pointer;
  const t = target instanceof Element ? target : null;
  // Core lean while a fine pointer is over the hero that holds it
  const hero = t && t.closest(".hero");
  if (hero && hero.contains(node) && pointer.fine) {
    const r = hero.getBoundingClientRect();
    leanTX = (0.5 - (y - r.top) / r.height) * 10 * DEG;
    leanTY = ((x - r.left) / r.width - 0.5) * 14 * DEG;
  } else { leanTX = 0; leanTY = 0; }
  // card tilt
  const card = tiltQ.matches && t ? t.closest(".mcard") : null;
  if (card !== tilted) clearTilt();
  if (card) { tilted = card; applyTilt(card, x, y, false); }
}

if (mainEl) {
  mainEl.addEventListener("pointermove", (e) => {
    pointer = { x: e.clientX, y: e.clientY, target: e.target, fine: e.pointerType === "mouse" };
    if (!tiltRaf) tiltRaf = requestAnimationFrame(onPointer);
  }, { passive: true });
  mainEl.addEventListener("pointerleave", () => { pointer = null; leanTX = 0; leanTY = 0; clearTilt(); });
}

/** Call right after the page re-rendered: re-apply the tilt to the card under the pointer without a jump. */
export function afterRender() {
  tilted = null;
  if (!pointer || !tiltQ.matches) return;
  const el = document.elementFromPoint(pointer.x, pointer.y);
  const card = el && el.closest(".mcard");
  if (card) { tilted = card; applyTilt(card, pointer.x, pointer.y, true); }
}

readTokens();
