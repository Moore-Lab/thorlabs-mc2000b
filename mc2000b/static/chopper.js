/* xsphere-daq — Thorlabs MC2000B chopper page.
 *
 * Everything the page knows comes from GET /api/state, polled once a second
 * while the page is visible; every write goes through the matching /api
 * endpoint and the state it returns is adopted, so a second browser, or
 * somebody at the chopper's front panel, converges with this page instead of
 * fighting it. The rules it keeps (the Rigol page's, xsphere-rigol-dg822):
 *  - the API base comes from window.location, so the same files serve
 *    standalone and mounted at /chopper/ by the DAQ panel;
 *  - a poll never overwrites a field the operator is editing or has edited
 *    and not applied (watch/fill);
 *  - nothing is fetched from another host: the rig has no internet;
 *  - no native dialogs: a browser confirmation box freezes the iframe's
 *    polling and traps focus inside the panel's frame. Confirmations are
 *    inline checkboxes;
 *  - failures degrade: a missing chopper leaves the controls disabled and the
 *    server's reason on screen.
 */
"use strict";

const BASE = location.pathname.replace(/\/+$/, "");
const API = BASE + "/api";
const $ = id => document.getElementById(id);

const POLL_MS = 1000;
const REF_PROBE_MS = 10000;    // a reference that answered 503 at boot may come up later
const LOCK_WAIT_S = 15;        // the blade locks in a few seconds from standstill

const FIELDS = {
  frequency: "s-frequency", phase: "s-phase", reference: "s-reference", output: "s-output",
  nharmonic: "s-nharmonic", dharmonic: "s-dharmonic", intensity: "s-intensity",
  oncycle: "s-oncycle",
};
const LABELS = {
  frequency: "frequency", phase: "phase", reference: "reference", output: "REF OUT",
  nharmonic: "harmonic N", dharmonic: "divider D", intensity: "display intensity",
  oncycle: "on cycle",
};
// Client-side limits only spare the operator a round trip; the driver checks
// every value again before anything reaches the chopper.
const LIMITS = { phase: [0, 360], nharmonic: [1, 15], dharmonic: [1, 15],
                 intensity: [1, 10], oncycle: [1, 50] };

let S = null;                  // last /api/state
let R = null;                  // last /api/reference, while one is wired
let connected = false;
let pollFails = 0;
let refWired = null;           // null: not asked yet; true: 200; false: 404
let refProbeAt = 0;
let pollTimer = null;
let polling = false;
let connHold = 0;
let lockBusy = false;
let BLADES = [];

// ------------------------------------------------------------------ utils --
async function request(method, path, body) {
  const init = { method, headers: { "Accept": "application/json" } };
  if (body !== undefined) {
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(body);
  }
  let r;
  try { r = await fetch(API + path, init); }
  catch (e) { return { ok: false, status: 0, j: { detail: "service unreachable" } }; }
  let j = {};
  try { j = await r.json(); } catch (e) { }
  return { ok: r.ok, status: r.status, j: j || {} };
}
const getJSON = path => request("GET", path);
const post = (path, body) => request("POST", path, body === undefined ? {} : body);

function errOf(r) {
  if (r.j && r.j.detail) {
    const d = r.j.detail;
    // FastAPI's own body validation answers with a list of {loc, msg}.
    if (Array.isArray(d)) return d.map(x => (x && x.msg) || String(x)).join("; ");
    return String(d);
  }
  return r.status ? "error " + r.status : "no reply from the chopper service";
}

function esc(s) {
  return String(s == null ? "" : s)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function line(el, msg, isErr) {
  el.textContent = msg || "";
  el.classList.toggle("err", !!isErr);
}
function connLine(msg, isErr, holdMs) {
  line($("conn-stat"), msg, isErr);
  connHold = Date.now() + (holdMs === undefined ? 4000 : holdMs);
}

function hz(v) {
  if (v == null || !isFinite(v)) return "—";
  return (Math.round(Number(v) * 100) / 100) + " Hz";
}
function num(v) {
  if (v == null || !isFinite(v)) return "—";
  const r = Math.round(Number(v) * 100) / 100;
  return String(r);
}
function span(lo, hi) { return num(lo) + "-" + num(hi) + " Hz"; }

// ------------------------------------------- fields the operator owns ----
/* A field being edited is never written by a poll, and a field changed but
   not applied stays changed until it is applied or reverted: without the
   second guard a value typed and left for a second is undone by the next poll. */
function watch(el) {
  const mark = () => { el.dataset.dirty = "1"; paintFormula(); };
  el.addEventListener("input", mark);
  el.addEventListener("change", mark);
}
function clean(el) { delete el.dataset.dirty; }
function fill(el, v) {
  if (el === document.activeElement || el.dataset.dirty) return;
  const s = (v === null || v === undefined) ? "" : String(v);
  if (el.value !== s) el.value = s;
}
function fillOptions(sel, names) {
  const want = names.join("\n");
  if (sel.dataset.options === want) return;
  if (sel === document.activeElement || sel.dataset.dirty) return;
  sel.innerHTML = names.map(n => '<option value="' + esc(n) + '">' + esc(n) + '</option>')
    .join("");
  sel.dataset.options = want;
}

// The value the operator sees in a field: their edit if there is one, else
// what the chopper holds. Used for the formula, which must follow the typing.
function shown(key) {
  const el = $(FIELDS[key]);
  if (el.dataset.dirty) return el.value;
  if (!S || !S.connected) return null;
  if (key === "reference") return S.reference.name;
  if (key === "output") return S.output.name;
  return S[key];
}

// ---------------------------------------------------------- blade maths ---
function ringOf(st, refName) {
  // The ring whose frequency freq (or f_ext x N / D) sets, as blades.py has it.
  const kind = st.blade.kind;
  if (kind === "single") return "single";
  if (kind === "dual") return "outer";
  return /INNER$/.test(refName) ? "inner" : "outer";
}
function ringRange(st, ring) {
  const r = st.blade.rings[ring];
  return r ? r.range : null;
}
function extFor(st) {
  const cur = st.reference.name;
  const choices = st.reference.choices || [];
  if (/^EXT/.test(cur)) return cur;
  const twin = cur.replace(/^INT/, "EXT");
  if (choices.indexOf(twin) >= 0) return twin;
  return choices.find(c => /^EXT/.test(c)) || null;
}
function extRange(st, refName, n, d) {
  const rr = ringRange(st, ringOf(st, refName));
  if (!rr || !(n > 0) || !(d > 0)) return null;
  return [rr[0] * d / n, rr[1] * d / n];
}
function whole(v) {
  return /^\s*-?\d+\s*$/.test(String(v)) ? parseInt(v, 10) : null;
}

// ------------------------------------------------------------- painting ---
function runState(st) {
  if (!st || !st.connected) return ["standby", "not connected"];
  if (!st.running) return ["standby", "standby"];
  return st.locked ? ["locked", "locked"] : ["spin", "spinning up"];
}

function paintPill(el, st) {
  const [cls, text] = runState(st);
  el.className = "statepill " + cls;
  el.textContent = text;
}

function paintRun(st) {
  const card = $("runcard");
  card.classList.toggle("running", !!(st.connected && st.running));
  card.classList.toggle("locked", !!(st.connected && st.locked));
  paintPill($("run-pill"), st);
  const runStat = $("run-stat");
  // "spinning up to lock" stays true only until the lock, or a stop.
  if (runStat.dataset.spinning && !(st.connected && st.running)) {
    runStat.dataset.spinning = "";
    line(runStat, "", false);
  } else if (runStat.dataset.spinning && st.locked) {
    runStat.dataset.spinning = "";
    line(runStat, "locked: REF OUT " + hz(st.refout_hz), false);
  }
  const dot = $("run-dot");
  dot.className = "dot " + (!st.connected ? "off" : !st.running ? "off" :
    st.locked ? "" : "warn");

  const btn = $("run");
  btn.disabled = !st.connected;
  if (st.connected && st.running) {
    btn.textContent = "stop";
    btn.className = "big warn on";
  } else {
    btn.textContent = "start";
    btn.className = "big";
  }

  // A nudge only means anything to a stopped blade; the controller refuses it
  // on a running one, so the button says so rather than offering a refusal.
  const nb = $("nudge");
  if (nb) {
    nb.disabled = !st.connected || !!st.running;
    nb.textContent = st.connected && st.running ? "nudge (running)" : "nudge";
  }

  if (!st.connected) {
    $("refout").textContent = "—";
    $("extrow").hidden = true;
    $("rings-body").innerHTML = "";
    $("rings-hint").textContent = "";
    $("run-head").textContent = "";
    $("run-warn").hidden = true;
    $("run-notice").hidden = false;
    $("run-notice").textContent = "not connected: " + (st.error || "connect a chopper above");
    return;
  }
  $("run-notice").hidden = true;
  $("run-head").textContent = st.blade.model;
  $("refout").textContent = hz(st.refout_hz) + "  (" + st.output.name + ")";
  $("extrow").hidden = !st.reference.external;
  $("extin").textContent = hz(st.ext_input_hz);

  const refRing = st.reference.ring;
  const beam = st.blade.beam_ring;
  const out = st.output.name;
  const rows = [];
  for (const name of Object.keys(st.chop_hz || {})) {
    const ring = st.blade.rings[name] || {};
    const tags = [];
    // A dual blade (beam_ring null) chops one beam per ring.
    if (name === beam || !beam) tags.push(beam ? "chops the beam" : "chops a beam");
    if (name === refRing) tags.push(st.reference.external ? "locked to EXT REF IN" :
      "set by the frequency");
    if (out.toLowerCase() === name || out === "ACTUAL" ||
        (out === "TARGET" && name === refRing)) tags.push("REF OUT");
    rows.push('<tr class="' + (name === refRing ? "refring" : "") + '">' +
      '<td>' + esc(name) + '</td>' +
      '<td>' + esc(ring.slots) + '</td>' +
      '<td class="hz">' + esc(hz(st.chop_hz[name])) + '</td>' +
      '<td>' + (ring.range ? esc(span(ring.range[0], ring.range[1])) : "") + '</td>' +
      '<td class="tags">' + esc(tags.join(", ")) + '</td></tr>');
  }
  $("rings-body").innerHTML = rows.join("");
  const hints = [];
  if (!st.running) hints.push("standby: these are the frequencies the blade will chop at");
  if (beam && beam !== "single" && beam !== refRing) {
    hints.push("the frequency sets the " + refRing + " ring; the beam goes through the " +
      beam + " ring and is chopped at " + hz(st.chop_hz[beam]));
  } else if (!beam) {
    hints.push("each ring chops the beam that passes through it");
  }
  if (out === "SUM" || out === "DIFF") hints.push("REF OUT is the " + out.toLowerCase() +
    " of the two rings");
  $("rings-hint").textContent = hints.join("; ");

  const ext = (st.notes || []).filter(n => /^EXT REF IN/.test(n));
  $("run-warn").hidden = !ext.length;
  $("run-warn").textContent = ext.join("\n");
}

function paintSettings(st) {
  const on = !!st.connected;
  for (const key of Object.keys(FIELDS)) $(FIELDS[key]).disabled = !on;
  $("apply").disabled = !on;
  $("revert").disabled = !on;
  $("blade-sel").disabled = !on;
  $("set-notice").hidden = on;
  $("set-notice").textContent = on ? "" :
    "not connected: the settings show once the chopper answers";
  if (!on) {
    $("restart-label").hidden = true;
    $("standby-why").hidden = true;
    $("standby-block").classList.remove("held");
    $("blade-apply").disabled = true;
    $("blade-now").textContent = "—";
    return;
  }

  fillOptions($("s-reference"), st.reference.choices || []);
  fillOptions($("s-output"), st.output.choices || []);
  fill($("s-frequency"), st.frequency);
  fill($("s-phase"), st.phase);
  fill($("s-reference"), st.reference.name);
  fill($("s-output"), st.output.name);
  fill($("s-nharmonic"), st.nharmonic);
  fill($("s-dharmonic"), st.dharmonic);
  fill($("s-intensity"), st.intensity);
  const duty = st.oncycle !== null && st.oncycle !== undefined;
  $("oncycle-row").hidden = !duty;
  if (duty) fill($("s-oncycle"), st.oncycle);

  // Run mode takes only frequency and phase (the user guide, and the driver
  // refuses the rest): held controls say why, and the restart box is the
  // operator's explicit consent to the blade stopping.
  const running = !!st.running;
  const restart = $("restart").checked;
  $("restart-label").hidden = !running;
  if (!running) $("restart").checked = false;
  const held = running && !restart;
  $("standby-block").classList.toggle("held", held);
  for (const key of (st.standby_only || [])) {
    if (FIELDS[key]) $(FIELDS[key]).disabled = held;
  }
  $("standby-why").hidden = !held;
  $("standby-why").textContent = "the blade is spinning: the MC2000B changes the reference, " +
    "REF OUT, N, D" + (duty ? ", the on cycle" : "") + " and the blade only in standby. " +
    "Stop it first, or tick the box below.";

  const b = st.blade;
  $("blade-now").textContent = b.index + "  " + b.model + "  (" + b.kind + ", " +
    Object.keys(b.rings).map(r => r + " " + b.rings[r].slots + " slots").join(", ") + ")";
  const bs = $("blade-sel");
  if (BLADES.length && bs.options.length !== BLADES.length) {
    bs.innerHTML = BLADES.map(x => '<option value="' + x.index + '">' + x.index + "  " +
      esc(x.model) + "  (" + esc(x.kind) + (x.duty ? ", " + esc(x.duty) + " duty" : "") +
      ")</option>").join("");
  }
  fill(bs, b.index);
  paintBladeConfirm();
  paintFormula();
}

function paintFormula() {
  const st = S;
  if (!st || !st.connected) {
    $("s-frequency-hint").textContent = "";
    $("s-harmonic-hint").textContent = "";
    $("s-reference-hint").textContent = "";
    return;
  }
  const refName = String(shown("reference") || st.reference.name);
  const ring = ringOf(st, refName);
  const rr = ringRange(st, ring);
  const external = /^EXT/.test(refName);
  const where = ring === "single" ? "" : " on the " + ring + " ring";
  $("s-frequency-hint").textContent = rr ? (external
    ? "the blade follows EXT REF IN; this applies in INT modes (" + span(rr[0], rr[1]) + ")"
    : span(rr[0], rr[1]) + where) : "";
  $("s-reference-hint").textContent = external ? "the blade follows EXT REF IN" + where
    : "internal synthesizer" + where;

  const n = whole(shown("nharmonic")), d = whole(shown("dharmonic"));
  if (!(n >= 1 && n <= 15 && d >= 1 && d <= 15)) {
    $("s-harmonic-hint").textContent = "N and D are whole numbers 1-15";
    return;
  }
  const extName = external ? refName : (extFor(st) || refName);
  const range = extRange(st, extName, n, d);
  const parts = [];
  if (external) {
    const fext = st.ext_input_hz || 0;
    parts.push("f_ref = f_ext · N / D = " + num(fext) + " · " + n + " / " + d + " = " +
      hz(fext * n / d));
  } else {
    parts.push("in EXT modes f_ref = f_ext · " + n + " / " + d);
  }
  if (range) parts.push("EXT REF IN " + span(range[0], range[1]) + " keeps the blade in range");
  $("s-harmonic-hint").textContent = parts.join("; ");
}

function paintBladeConfirm() {
  const idx = whole($("blade-sel").value);
  const b = BLADES.find(x => x.index === idx);
  $("blade-confirm-text").textContent = b
    ? "the blade on the optical head is the " + b.model
    : "the blade on the optical head is this one";
  const ok = !!(S && S.connected && !S.running && b && $("blade-confirm").checked);
  $("blade-apply").disabled = !ok;
  if (S && S.connected && S.running) {
    line($("blade-stat"), "the blade setting changes only in standby: stop the blade first", false);
  } else if ($("blade-stat").textContent.indexOf("only in standby") >= 0) {
    line($("blade-stat"), "", false);
  }
}

function adopt(st) {
  if (!st || typeof st !== "object") return;
  const wasConnected = connected;
  S = st;
  connected = !!st.connected;
  const sim = !!st.simulated;

  // The nudge's bounds and the ring geometry depend on the blade, so they are
  // only knowable once something is connected. Fetch them on the edge.
  if (connected && (!wasConnected || !NUDGE)) loadNudge();

  document.body.classList.toggle("sim", sim && connected);
  $("simbadge").hidden = !(sim && connected);
  $("headpill").hidden = !connected;
  paintPill($("headpill"), st);

  const info = $("info");
  if (connected) {
    info.textContent = (sim ? "SIMULATED · " : "") + st.port;
    info.className = "status " + (sim ? "" : "ok");
  } else {
    info.textContent = "not connected";
    info.className = "status err";
  }

  const det = [];
  if (st.idn) det.push(["", st.idn]);
  if (connected) det.push(["", st.port + " · " + st.backend + " · firmware " + st.firmware]);
  for (const n of (st.notes || [])) {
    if (/^EXT REF IN/.test(n)) continue;
    det.push(["warn", n]);
  }
  if (connected && st.error) det.push(["err", st.error]);
  $("conn-detail").innerHTML = det.map(d =>
    '<span' + (d[0] ? ' class="' + d[0] + '"' : "") + '>' + esc(d[1]) + '</span>').join("");

  $("connect").textContent = connected ? "reconnect" : "connect";
  $("disconnect").disabled = !connected;
  const ds = $("devsel");
  if (connected && !ds.dataset.dirty && ds !== document.activeElement) {
    const want = sim ? "sim" : st.port;
    if ([...ds.options].some(o => o.value === want)) ds.value = want;
  }
  if (Date.now() >= connHold) {
    if (!connected) line($("conn-stat"), st.error || "not connected", true);
    else if ($("conn-stat").classList.contains("err")) line($("conn-stat"), "connected", false);
  }

  paintRun(st);
  paintSettings(st);
  if (R) paintRef(R);
}

// ------------------------------------------------------------ connection --
async function scan() {
  const btn = $("scan");
  btn.disabled = true;
  connLine("looking for choppers on USB…", false, 10000);
  try {
    const r = await getJSON("/devices");
    if (!r.ok) { connLine("scan: " + errOf(r), true); return; }
    const devs = r.j.devices || [];
    const ds = $("devsel");
    const keep = ds.value;
    const opts = ['<option value="auto">auto (the one MC2000B on USB)</option>'];
    for (const d of devs) {
      const label = d.sim ? "sim: simulated MC2000B [SIMULATED, no hardware]"
        : d.port + ": " + (d.description || "MC2000B") + (d.serial ? " (" + d.serial + ")" : "");
      opts.push('<option value="' + esc(d.port) + '">' + esc(label) + '</option>');
    }
    ds.innerHTML = opts.join("");
    if ([...ds.options].some(o => o.value === keep)) ds.value = keep;
    const real = devs.filter(d => !d.sim).length;
    connLine(real ? "found " + real + " chopper" + (real === 1 ? "" : "s") + " on USB"
      : (r.j.reason || "no chopper found on USB"), !real);
  } finally { btn.disabled = false; }
}

async function doConnect() {
  const btn = $("connect");
  btn.disabled = true;
  connLine("connecting…", false, 30000);
  try {
    const r = await post("/connect", { port: $("devsel").value || "auto" });
    clean($("devsel"));
    if (!r.ok) { connLine("connect: " + errOf(r), true); poll(); return; }
    adopt(r.j);
    connLine("connected", false);
  } finally { btn.disabled = false; }
}

async function doDisconnect() {
  const btn = $("disconnect");
  btn.disabled = true;
  try {
    const r = await post("/disconnect");
    if (!r.ok) { connLine("disconnect: " + errOf(r), true); return; }
    adopt(r.j);
    connLine("disconnected: the port is free, the blade keeps doing what it was doing", false);
  } finally { btn.disabled = false; }
}

// ------------------------------------------------------------ run / stop --
async function toggleRun() {
  if (!S || !S.connected) return;
  const btn = $("run");
  btn.disabled = true;
  const stopping = !!S.running;
  line($("run-stat"), stopping ? "stopping…" : "starting…", false);
  try {
    const r = await post(stopping ? "/stop" : "/start", stopping ? {} : { wait_lock: 0 });
    if (!r.ok) { line($("run-stat"), (stopping ? "stop: " : "start: ") + errOf(r), true); return; }
    line($("run-stat"), stopping ? "stopped: the blade coasts down"
      : "started: the blade is spinning up to lock", false);
    $("run-stat").dataset.spinning = stopping ? "" : "1";
    adopt(r.j);
  } finally { btn.disabled = !(S && S.connected); }
}

// A stopped blade sits wherever it coasted to, which may be across the beam.
// There is no command to move it to an angle (this firmware has none), so the
// only lever is a short run. Nudge, look, nudge again.
// What a nudge can do here, fetched once a connection exists: the duration
// bounds, the ring's geometry (so "half a slot" is a real number) and whether
// anyone has measured a nudge yet.
let NUDGE = null;

async function loadNudge() {
  const r = await getJSON("/nudge");
  if (!r.ok) return;
  NUDGE = r.j;
  const sel = $("nudge-push");
  if (sel && sel.options.length <= 1 && NUDGE.slots) {
    // "How hard" is the speed the motor aims for during the pulse, in the
    // ring's chopping Hz. Gentlest is its minimum; the rest are multiples a
    // person can reason about rather than arbitrary numbers.
    const lo = Math.round(NUDGE.min_rev_per_s * NUDGE.slots);
    [[lo, "gentlest"], [lo * 2, "a bit harder"], [lo * 5, "harder"],
     [lo * 10, "hard"]].forEach(([hz, label], i) => {
      const o = document.createElement("option");
      o.value = i === 0 ? "" : String(hz);
      o.textContent = `${label} (${hz} Hz)`;
      if (i === 0) sel.options[0].replaceWith(o); else sel.appendChild(o);
    });
  }
  paintNudge();
}

function paintNudge() {
  const half = $("nudge-half");
  if (!half || !NUDGE) return;
  const cal = NUDGE.calibration;
  const step = NUDGE.degrees_blocked_to_clear;
  half.hidden = !(cal && step);
  if (cal && step) {
    half.textContent = `${step}°`;
    half.title = `Move about ${step}° — one slot is ${NUDGE.degrees_per_slot}° on `
      + `the ${NUDGE.ring} ring, so this is blocked to clear. Estimated from the `
      + `calibration (${cal.degrees}° measured at ${cal.seconds} s), not a `
      + `commanded angle.`;
  }
}

async function nudge(body) {
  if (!S || !S.connected || S.running) return;
  const btn = $("nudge");
  btn.disabled = true;
  line($("run-stat"), "nudging…", false);
  try {
    const r = await post("/nudge", body || {});
    if (!r.ok) { line($("run-stat"), "nudge: " + errOf(r), true); return; }
    // The controller's own note says what it did and what it does not know.
    const said = (r.j.notes || []).find(n => n.startsWith("nudged"));
    line($("run-stat"), said || "nudged — check the beam.", false);
    adopt(r.j);
  } finally { btn.disabled = !(S && S.connected) || !!(S && S.running); }
}

function nudgeByDuration() {
  const s = parseFloat($("nudge-s").value);
  const push = $("nudge-push").value;
  const body = {};
  if (isFinite(s)) body.seconds = s;
  if (push) body.freq = Number(push);
  return nudge(body);
}

// -------------------------------------------------------------- settings --
function collect(keys) {
  const changes = {};
  for (const key of keys) {
    const el = $(FIELDS[key]);
    if (el.closest("[hidden]")) continue;
    if (key === "reference" || key === "output") { changes[key] = el.value; continue; }
    const v = whole(el.value);
    if (v === null) {
      throw new Error(LABELS[key] + ": \"" + el.value + "\" is not a whole number" +
        (key === "frequency" ? " (firmware 4.16 takes whole hertz only)" : ""));
    }
    const lim = LIMITS[key];
    if (lim && (v < lim[0] || v > lim[1])) {
      throw new Error(LABELS[key] + " " + v + " is outside " + lim[0] + "-" + lim[1]);
    }
    changes[key] = v;
  }
  if ("frequency" in changes && S && S.connected) {
    const refName = changes.reference || S.reference.name;
    const rr = ringRange(S, ringOf(S, refName));
    if (rr && (changes.frequency < rr[0] || changes.frequency > rr[1])) {
      throw new Error(changes.frequency + " Hz is outside the " + S.blade.model + "'s " +
        span(rr[0], rr[1]) + " in " + refName);
    }
  }
  return changes;
}

function refuse(msg) {
  const box = $("set-refusal");
  box.textContent = msg;
  box.hidden = !msg;
}

async function applyKeys(keys) {
  if (!S || !S.connected) return;
  refuse("");
  let changes;
  try { changes = collect(keys); }
  catch (e) { refuse(e.message); return; }
  if (!Object.keys(changes).length) { line($("set-stat"), "nothing to apply", false); return; }
  const standby = Object.keys(changes).filter(k => (S.standby_only || []).indexOf(k) >= 0);
  const restart = !!(S.running && standby.length && $("restart").checked);
  const body = Object.assign({}, changes);
  if (restart) body.restart = true;
  $("apply").disabled = true;
  line($("set-stat"), restart ? "stopping the blade, applying, starting it again…" : "applying…",
    false);
  try {
    const r = await post("/settings", body);
    if (!r.ok) {
      refuse(errOf(r));
      line($("set-stat"), "", false);
      return;
    }
    for (const key of Object.keys(changes)) clean($(FIELDS[key]));
    if (restart) $("restart").checked = false;
    adopt(r.j);
    const said = Object.keys(changes).map(k => LABELS[k] + " " + changes[k] +
      (k === "frequency" ? " Hz" : ""));
    const notes = (r.j.notes || []).filter(n => /^stopped the blade|moved the frequency|could not/.test(n));
    line($("set-stat"), "applied " + said.join(", ") + (notes.length ? ". " + notes.join(". ") : ""),
      false);
  } finally { $("apply").disabled = !(S && S.connected); }
}

function dirtyKeys() {
  return Object.keys(FIELDS).filter(k => $(FIELDS[k]).dataset.dirty);
}

function revert() {
  for (const key of Object.keys(FIELDS)) clean($(FIELDS[key]));
  refuse("");
  line($("set-stat"), "showing what the chopper holds", false);
  if (S) adopt(S);
}

async function applyBlade() {
  if (!$("blade-confirm").checked) return;
  const idx = whole($("blade-sel").value);
  $("blade-apply").disabled = true;
  line($("blade-stat"), "setting the blade…", false);
  try {
    const r = await post("/blade", { blade: idx, confirm: true });
    if (!r.ok) { line($("blade-stat"), "blade: " + errOf(r), true); return; }
    clean($("blade-sel"));
    $("blade-confirm").checked = false;
    adopt(r.j);
    line($("blade-stat"), "the chopper is set to the " + r.j.blade.model, false);
  } finally { paintBladeConfirm(); }
}

// ---------------------------------------------------- external reference --
function paintRef(ref) {
  $("ref-label").textContent = ref.label || "external reference";
  const on = !!ref.on;
  $("ref-dot").className = "dot " + (!ref.available ? "err" : on ? "" : "off");
  $("ref-head").textContent = !ref.available ? "unavailable"
    : (on ? "on, " : "off, ") + hz(ref.frequency);
  if (ref.frequency != null) fill($("ref-freq"), num(ref.frequency));
  else if (S && S.connected && !$("ref-freq").value) {
    // No frequency to show yet: offer the one that keeps the blade where it is.
    fill($("ref-freq"), num(S.frequency * S.dharmonic / S.nharmonic));
  }
  const usable = !!ref.available && !lockBusy;
  for (const id of ["ref-setfreq", "ref-on", "ref-off"]) $(id).disabled = !usable;
  $("ref-on").className = on ? "ghost" : "";
  $("ref-off").className = on ? "warn" : "ghost";
  $("ref-lock").disabled = !usable || !(S && S.connected);

  let range = "";
  if (S && S.connected) {
    const ext = S.reference.external;
    const r = ext ? S.freq_range : extRange(S, extFor(S) || S.reference.name,
      S.nharmonic, S.dharmonic);
    if (r) range = (ext ? "the blade can follow " : "after the switch to EXT, ") +
      span(r[0], r[1]) + (ext ? "" : " keeps the blade in range") +
      " (N/D = " + S.nharmonic + "/" + S.dharmonic + ")";
  }
  $("ref-range").textContent = range;
  const det = [];
  if (ref.error) det.push('<span class="err">' + esc(ref.error) + '</span>');
  if (ref.note) det.push('<span>' + esc(ref.note) + '</span>');
  $("ref-detail").innerHTML = det.join("");
}

async function pollRef() {
  const r = await getJSON("/reference");
  if (r.status === 404) {
    refWired = false;
    R = null;
    $("refsection").hidden = true;
    return;
  }
  if (r.ok) {
    refWired = true;
    R = r.j;
    $("refsection").hidden = false;
    paintRef(R);
    return;
  }
  // Shown only once it has answered 200; after that a failure is news.
  if (refWired) line($("ref-stat"), "reference: " + errOf(r), true);
  else refProbeAt = Date.now() + REF_PROBE_MS;
}

function refFrequency() {
  const v = parseFloat($("ref-freq").value);
  if (!isFinite(v) || v <= 0) {
    throw new Error("frequency: \"" + $("ref-freq").value + "\" is not a frequency above 0 Hz");
  }
  return v;
}

async function refSet(body, what) {
  line($("ref-stat"), what + "…", false);
  const r = await post("/reference", body);
  if (!r.ok) { line($("ref-stat"), what + ": " + errOf(r), true); return false; }
  clean($("ref-freq"));
  R = r.j;
  paintRef(R);
  line($("ref-stat"), what + ": done", false);
  return true;
}

/* The one-click sequence. Each step is reported as it happens, and a failed
   step stops the sequence there, so the list always says where the chopper
   and the source were left. */
async function lockToReference() {
  if (lockBusy || !S || !S.connected) return;
  const steps = [];
  const report = (text, cls) => {
    steps.push('<span' + (cls ? ' class="' + cls + '"' : "") + '>' + esc(text) + '</span>');
    $("ref-steps").innerHTML = steps.join("");
  };
  const fail = (text, r) => {
    report(text + ": FAILED, " + errOf(r), "err");
    line($("ref-stat"), "stopped at: " + text, true);
  };
  lockBusy = true;
  if (R) paintRef(R);
  $("ref-steps").innerHTML = "";
  line($("ref-stat"), "", false);
  try {
    let f;
    try { f = refFrequency(); }
    catch (e) { report(e.message, "err"); return; }
    let r = await getJSON("/state");
    if (!r.ok || !r.j.connected) { fail("read the chopper", r.ok ? { j: { detail: r.j.error } } : r); return; }
    adopt(r.j);
    const target = extFor(r.j);
    if (!target) { report("the " + r.j.blade.model + " has no EXT reference mode", "err"); return; }
    // Checked before anything moves: refusing here costs nothing, refusing
    // after the stop leaves the blade stopped for no reason.
    const range = extRange(r.j, target, r.j.nharmonic, r.j.dharmonic);
    if (range && (f < range[0] * (1 - 1e-9) || f > range[1] * (1 + 1e-9))) {
      report(num(f) + " Hz is outside " + span(range[0], range[1]) + ", what the blade can " +
        "follow in " + target + " with N/D = " + r.j.nharmonic + "/" + r.j.dharmonic +
        ": nothing was changed", "err");
      return;
    }

    if (r.j.running) {
      report("1. stop the blade…");
      r = await post("/stop");
      if (!r.ok) { fail("1. stop the blade", r); return; }
      adopt(r.j);
      steps.pop();
      report("1. stopped the blade", "ok");
    } else {
      report("1. the blade is in standby already", "ok");
    }

    if (r.j.reference.name !== target) {
      r = await post("/settings", { reference: target });
      if (!r.ok) { fail("2. reference to " + target, r); return; }
      clean($("s-reference"));
      adopt(r.j);
      report("2. reference set to " + target, "ok");
    } else {
      report("2. reference is " + target + " already", "ok");
    }

    const label = (R && R.label) || "the source";
    r = await post("/reference", { frequency: f, on: true });
    if (!r.ok) { fail("3. " + label + " to " + num(f) + " Hz and on", r); return; }
    clean($("ref-freq"));
    R = r.j;
    paintRef(R);
    report("3. " + label + " at " + hz(R.frequency) + ", " + (R.on ? "on" : "NOT on"),
      R.on ? "ok" : "warn");

    report("4. start the blade and wait for the lock (up to " + LOCK_WAIT_S + " s)…");
    r = await post("/start", { wait_lock: LOCK_WAIT_S });
    steps.pop();
    if (!r.ok) { fail("4. start the blade", r); return; }
    adopt(r.j);
    if (r.j.locked) {
      report("4. LOCKED: " + r.j.reference.ring + " ring at " +
        hz(r.j.chop_hz[r.j.reference.ring]) + ", EXT REF IN " + hz(r.j.ext_input_hz), "ok");
      line($("ref-stat"), "the chopper is locked to " + label, false);
    } else {
      report("4. started, but not locked within " + LOCK_WAIT_S + " s (EXT REF IN reads " +
        hz(r.j.ext_input_hz) + ")", "warn");
      line($("ref-stat"), "running, not locked: check the source and its levels", true);
    }
  } finally {
    lockBusy = false;
    if (R) paintRef(R);
  }
}

// ------------------------------------------------------------------ poll ---
async function poll() {
  clearTimeout(pollTimer);
  // A poll asked for while one is in flight (a connect, the tab coming back)
  // leaves it to that one: two loops would double every request to the chopper.
  if (polling) return;
  polling = true;
  try {
    await pollOnce();
  } finally {
    polling = false;
    // setTimeout at the end, never setInterval: a slow reply on a busy serial
    // link must not let requests stack up.
    pollTimer = setTimeout(poll, POLL_MS);
  }
}

async function pollOnce() {
  if (!document.hidden) {
    const r = await getJSON("/state");
    if (r.ok && r.j && typeof r.j === "object") {
      pollFails = 0;
      document.body.classList.remove("stale");
      adopt(r.j);
    } else {
      pollFails += 1;
      // One failed poll is not news; three in a row is (the shell's threshold).
      if (pollFails >= 3) {
        document.body.classList.add("stale");
        // Not the last known LOCKED or spinning: nobody knows what the blade
        // does now, and a pill that says locked is a claim about the light.
        for (const pill of [$("headpill"), $("run-pill")]) {
          pill.className = "statepill unknown";
          pill.textContent = "no contact";
        }
        $("run-dot").className = "dot off";
        $("info").textContent = "lost contact with the chopper service";
        $("info").className = "status err";
        line($("conn-stat"), "no reply from " + API + "/state: the values below are last known. " +
          errOf(r), true);
      }
    }
    if (refWired || (refWired === null && Date.now() >= refProbeAt)) await pollRef();
  }
}

// ------------------------------------------------------------------ boot ---
function onEnter(el, fn) {
  el.addEventListener("keydown", ev => {
    if (ev.key !== "Enter" || el.disabled) return;
    ev.preventDefault();
    fn();
  });
}

async function loadBlades() {
  const r = await getJSON("/blades");
  if (r.ok) BLADES = r.j.blades || [];
  if (S) adopt(S);
}

function boot() {
  $("scan").onclick = scan;
  $("connect").onclick = doConnect;
  $("disconnect").onclick = doDisconnect;
  watch($("devsel"));
  onEnter($("devsel"), doConnect);

  $("run").onclick = toggleRun;
  $("nudge").onclick = nudgeByDuration;
  $("nudge-half").onclick = () =>
    nudge({ degrees: NUDGE && NUDGE.degrees_blocked_to_clear });

  for (const key of Object.keys(FIELDS)) {
    const el = $(FIELDS[key]);
    watch(el);
    // Enter applies the focused field on its own: the operator asked for that
    // one, not for every other half-edited field on the card.
    onEnter(el, () => applyKeys([key]));
  }
  $("apply").onclick = () => applyKeys(dirtyKeys());
  $("revert").onclick = revert;
  $("restart").addEventListener("change", () => { if (S) paintSettings(S); });

  watch($("blade-sel"));
  $("blade-sel").addEventListener("change", paintBladeConfirm);
  $("blade-confirm").addEventListener("change", paintBladeConfirm);
  $("blade-apply").onclick = applyBlade;

  watch($("ref-freq"));
  const setFreq = () => {
    let f;
    try { f = refFrequency(); } catch (e) { line($("ref-stat"), e.message, true); return; }
    refSet({ frequency: f }, "set " + num(f) + " Hz");
  };
  $("ref-setfreq").onclick = setFreq;
  onEnter($("ref-freq"), setFreq);
  $("ref-on").onclick = () => refSet({ on: true }, "switch on");
  $("ref-off").onclick = () => refSet({ on: false }, "switch off");
  $("ref-lock").onclick = lockToReference;

  // Hidden in a background tab or behind another panel pane: no polling, and a
  // fresh read the moment it is shown again, not up to a second later.
  document.addEventListener("visibilitychange", () => { if (!document.hidden) poll(); });

  poll();
  scan();
  loadBlades();
}

boot();
