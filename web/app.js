"use strict";
/* Talks to dashboard.py:
     /live       the signals from OpenPLC, sent again after every change
     /api/...    answers from the SQL file warehouse.db                       */

const STEPS = { 10: "Drive to pallet", 20: "Fork out", 30: "Lift", 40: "Fork in",
                50: "Drive with pallet", 60: "Fork out", 70: "Put down", 80: "Fork in" };
const MODES = ["Stopped", "Manual", "Auto", "Alarm"];
const PLACES = { here: "In the warehouse", shipped: "Shipped", lost: "Lost", removed: "Removed", all: "All",
                 rack: "In the rack", crane: "On the crane", infeed: "At the infeed" };
const HELP = {
  "E-stop": "The emergency stop is pressed. Release it (key E in the simulation), then press RESET and START.",
  "Simulation lost": "OpenPLC gets no signals from the simulation. Start simulation.py, keep its window open and press START.",
  "Infeed jam": "A pallet is stuck on the infeed conveyor. Clear it (key J in the simulation), then press RESET and START.",
  "Outfeed jam": "A pallet is stuck on the outfeed conveyor. Clear it (key K in the simulation), then press RESET and START.",
  "Crane too slow": "One crane step took longer than 20 seconds. Check what blocks the crane, then press RESET and START.",
  "Drive fault": "A crane motor reported a fault. Press RESET and START. If it comes back, press R in the simulation.",
  "Bin already full": "There was already a pallet in the target bin. Press RESET and START, the crane takes another bin.",
  "Pallet lost": "The pallet fell off the crane on the way. Press RESET and START, the crane takes the next job.",
};

/* ---------------------------------------------------------------- helpers */
const $ = (query, from = document) => from.querySelector(query);

function make(tag, set = {}, ...inside) {
  const e = Object.assign(document.createElement(tag), set);
  e.append(...inside.filter(x => x !== null && x !== undefined));
  return e;
}

function draw(tag, set = {}, ...inside) {
  const e = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const name in set) e.setAttribute(name, set[name]);
  e.append(...inside);
  return e;
}

/** Puts new content into a box. A button or column that had the keyboard focus gets it back. */
function refill(box, ...inside) {
  const all = () => [...box.querySelectorAll("button, [tabindex]")];
  const at = all().findIndex(e => e === document.activeElement && e.matches(":focus-visible"));
  box.replaceChildren(...inside.filter(Boolean));
  all()[at]?.focus();
}

async function ask(question, values = {}) {
  const answer = await fetch(`/api/${question}?${new URLSearchParams(values)}`);
  if (!answer.ok) throw new Error(await answer.text());
  return answer.json();
}

const day = t => t.toLocaleDateString("en-GB", { day: "numeric", month: "short" });
const hour = t => t.toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" });

/** "2026-12-31 17:32:10" -> "17:32:10" today, "30 Dec 17:32" on other days */
function when(text) {
  if (!text) return "";
  const t = new Date(text.replace(" ", "T"));
  return day(t) === day(new Date()) ? text.slice(11) : `${day(t)} ${text.slice(11, 16)}`;
}

function long(seconds) {
  if (seconds < 60) return `${Math.round(seconds)} s`;
  const m = Math.floor(seconds / 60);
  return m < 60 ? `${m} min` : `${Math.floor(m / 60)} h ${String(m % 60).padStart(2, "0")} min`;
}
const since = (from, to) => long(((to ? new Date(to.replace(" ", "T")) : new Date()) - new Date(from.replace(" ", "T"))) / 1000);
const pallets = n => `${n} pallet${n === 1 ? "" : "s"}`;
const secs = s => s === null || s === undefined ? "–" : `${s.toFixed(1)} s`;

/* ------------------------------------------------------------------ state */
let live = {};            // last signals from OpenPLC
let data = null;          // last answer of /api/overview
let running = true;       // does dashboard.py answer?
let mark = 0;             // product that is highlighted in the rack
let opened = 0;           // bin that is open in the right column
let place = "here", period = "hour";
const page = () => location.hash.slice(1) in { pallets: 1, jobs: 1, alarms: 1 } ? location.hash.slice(1) : "rack";
const wanted = () => $("#find").value.trim().toLowerCase();

/** Pallet numbers in bins 1 to 24: live, or the last known stock from the SQL file. */
function rack() {
  if (live.sim) return live.bins;
  const bins = Array(24).fill(0);
  for (const p of data?.pallets ?? []) if (p.place === "rack") bins[p.bin - 1] = p.number;
  return bins;
}

function about(number) {
  const products = data?.products ?? [], p = data?.pallets.find(p => p.number === number);
  const product = p?.product ?? (products.length ? number % products.length + 1 : 1);
  return { ...p, number, product, name: products.find(x => x.id === product)?.name ?? "" };
}
const look = product => (product - 1) % 5 + 1;          // there are five pictures

/* ------------------------------------------------------------- the rack */
const cells = Array.from({ length: 24 }, (_, i) => {
  const e = make("button", { className: "bin", type: "button", onclick: () => openBin(opened === i + 1 ? 0 : i + 1) },
    make("i", { className: "goods" }), make("span", { className: "label" }),
    make("span", { className: "plate", textContent: i + 1 }));
  e.style.setProperty("--c", i % 6);
  e.style.setProperty("--l", Math.floor(i / 6));
  return e;
});
$("#scene").prepend(...cells);

function drawRack() {
  const text = wanted(), found = [];
  rack().forEach((number, i) => {
    const cell = cells[i], p = number ? about(number) : null;
    const content = p ? `${number} ${p.name}` : "Free";
    if (cell.dataset.content !== content) {
      cell.dataset.content = content;
      cell.setAttribute("aria-label", `Bin ${i + 1}, ${p ? "pallet " + content : "free"}`);
      cell.classList.toggle("full", !!p);
      if (p) $(".goods", cell).className = `goods p${look(p.product)}`;
      const label = $(".label", cell);
      label.classList.toggle("empty", !p);
      label.replaceChildren(...p ? [make("b", { textContent: number }), make("span", { textContent: p.name })] : ["Free"]);
    }
    const hit = p && (mark ? p.product === mark : text && content.toLowerCase().includes(text));
    if (hit) found.push(i + 1);
    cell.classList.toggle("hit", !!hit);
    cell.classList.toggle("dim", !!(mark || text) && !hit);
    cell.classList.toggle("work", !!live.sim && live.target === i + 1);
    cell.classList.toggle("open", opened === i + 1);
  });
  $("#scene").classList.toggle("old", !live.sim);
  const name = mark ? data?.products.find(p => p.id === mark)?.name : `“${text}”`;
  $("#shown").textContent = !mark && !text ? "Click a product to see where it is in the rack."
    : found.length ? `${name}: ${pallets(found.length)} in bin${found.length > 1 ? "s" : ""} ${found.join(", ")}.`
      : `${name}: nothing in the rack.`;
}

/** Crane position in mm -> place in the picture in %. 0 = infeed, 1000 to 6000 = columns, 7000 = outfeed */
function across(mm) {
  const stop = k => k < 1 ? 3.4 : k > 6 ? 97.6 : ((k - 1 + 0.715) * 1.9 + 0.3) / 12 * 100;
  const k = Math.max(0, Math.min(6, Math.floor(mm / 1000)));
  return stop(k) + (stop(k + 1) - stop(k)) * (mm / 1000 - k);
}

function drawCrane() {
  const { step, target, fork, alarms = [] } = live, mover = $("#mover");
  mover.hidden = !live.sim;
  if (live.sim) {
    const up = (live.y / 800 * 0.95 + 0.82) / 4.8 * 100;
    mover.style.left = `clamp(28px, ${across(live.x)}%, 100% - 28px)`;
    $(".needle", mover).style.height = `${Math.max(0, up - 10.2)}%`;
    $(".fork", mover).style.bottom = `${up}%`;
    $("span", mover).textContent = fork || "Crane";
  }
  const badge = $("#mode");
  badge.textContent = !live.plc ? "No signal" : alarms.length ? "Alarm" : MODES[live.mode] ?? "Stopped";
  badge.className = "badge " + (!live.plc || alarms.length ? "bad" : live.mode === 2 ? "ok" : "");

  let title = "Waiting", text = live.mode === 2 ? "for the next pallet" : "for START on the control panel";
  if (!live.sim) [title, text] = ["No signals", live.plc ? "The simulation is closed" : "OpenPLC does not answer"];
  else if (!live.homed) [title, text] = ["Drive to start position", "START works when the crane is there"];
  else if (step) {
    const spot = typeof target === "number" ? `bin ${target}` : `the ${target}`;
    const number = fork || (typeof target === "number" ? live.bins[target - 1] : target === "infeed" && live.infeed);
    title = STEPS[step];
    text = `${step < 50 ? "Taking" : "Bringing"} ${number ? "pallet " + number : "a pallet"} ${step < 50 ? "from" : "to"} ${spot}`;
  }
  $("#now").replaceChildren(make("b", { textContent: title }), text);
  const done = live.sim && step ? step / 10 - 1 : -1;
  $("#steps").replaceChildren(...Array.from({ length: 8 }, (_, i) => make("li", { className: i < done ? "done" : i === done ? "is" : "" })));
  $("#c-x").textContent = live.sim ? `${(live.x / 1000).toFixed(2)} m` : "–";
  $("#c-y").textContent = live.sim ? `${(live.y / 1000).toFixed(2)} m` : "–";
  $("#c-z").textContent = !live.sim ? "–" : live.z < 3 ? "In" : live.z > 597 ? "Out" : `${live.z} mm`;

  const say = (id, name, number, words) => $(id).replaceChildren(name, " ", make("b", { textContent: number || words }));
  say("#infeed", "Infeed", live.sim && live.infeed, live.sim && live.arriving ? "arriving" : "empty");
  say("#outfeed", "Outfeed", 0, live.sim && live.leaving ? "leaving" : "empty");
}

/** The four machine faults, from left to right as in the picture: infeed, crane, crane, outfeed. */
const lamps = new Map(["Infeed jam", "Drive fault", "Pallet lost", "Outfeed jam"].map(name =>
  [name, make("a", { href: "#alarms" }, make("i"), make("b", { textContent: name }), make("span"))]));
$("#faults").append(...lamps.values());

function drawFaults() {
  for (const [name, lamp] of lamps) {
    const on = live.plc && live.alarms.includes(name), last = data?.last_alarm[name], text = $("span", lamp);
    const now = on ? "Alarm now" : !live.sim ? "No signal" : last ? `OK, last time ${when(last)}` : "OK, none so far";
    if (text.textContent === now) continue;
    text.textContent = now;
    lamp.className = on ? "on" : live.sim ? "ok" : "";
  }
}

/** One message at a time, the most important first. */
function message() {
  if (!running) return ["bad", "Dashboard stopped", "Start it again in VS Code: python dashboard.py"];
  if (live.plc === undefined) return null;
  if (!live.plc) return ["bad", "No answer from OpenPLC", "Start the warehouse program in OpenPLC."];
  if (!live.sim) return ["warn", "The simulation is closed", "This is the last known stock. Start simulation.py and keep its window open."];
  if (live.alarms.length) return ["bad", live.alarms.join(", "), HELP[live.alarms[0]] ?? ""];
  if (!live.hmi) return ["warn", "CODESYS is not connected", "Start the PLC in CODESYS, then press START on the control panel."];
  if (!live.homed) return ["", "The crane drives to its start position", "Wait until it is there, then press START on the control panel."];
  if (live.mode !== 2) return ["", "The warehouse is stopped", "Press START on the control panel."];
  return null;
}

function drawStatus() {
  const m = message(), strip = $("#strip"), text = m ? m.join("|") : "";
  strip.hidden = !m;
  if (m && strip.dataset.text !== text) {
    strip.className = "strip " + m[0];
    strip.replaceChildren(make("b", { textContent: m[1] }), m[2]);
  }
  strip.dataset.text = text;

  const link = (name, ok, good, bad) => {
    const icon = draw("svg", { viewBox: "0 0 16 16", "aria-hidden": "true" }, draw("path", { d: ok ? "M3 8.5 6.5 12 13 4.5" : "M4 4l8 8M12 4l-8 8" }));
    return make("div", { className: ok ? "" : "off" }, make("dt", { textContent: name }), make("dd", {}, icon, ok ? good : bad));
  };
  const on = running && live.plc, key = [running, live.plc, live.sim, live.hmi, live.data != null].join();
  if ($("#links").dataset.key !== key) {
    $("#links").dataset.key = key;
    $("#links").replaceChildren(
      link("Simulation", on && live.sim, "Running", on ? "Closed" : "No signal"), link("OpenPLC", on, "Running", "No answer"),
      link("CODESYS", on && live.hmi, "Connected", on ? "Not connected" : "No signal"), link("SQL database", running && live.data != null, live.plc ? "Recording" : "Ready", running ? "No file yet" : "No signal"));
  }
  const n = live.alarms?.length ?? 0;
  $("#bell").classList.toggle("on", n > 0);
  $("#bell").setAttribute("aria-label", n ? `${n} alarm${n > 1 ? "s" : ""} now` : "No alarm");
  $("#bell b").hidden = !n;
  $("#bell b").textContent = n;
  document.title = (n ? `Alarm: ${live.alarms[0]}` : "Automated warehouse");
  $("#alarm-now").textContent = n ? `Now: ${live.alarms.join(", ")}` : "No alarm at the moment.";
}

function drawLive() {
  drawRack();
  drawCrane();
  drawFaults();
  drawStatus();
  const used = rack().filter(Boolean).length, share = Math.round(used / 24 * 100);
  $("#t-used").textContent = used;
  $("#t-share").textContent = `${share}%`;
  $("#t-meter").style.width = `${share}%`;
  drawProducts();
}

/* ------------------------------------------------- products and activity */
function drawProducts() {
  const bins = rack(), key = `${bins}|${mark}|${data?.products.map(p => p.name)}`, box = $("#products");
  if (!data || box.dataset.key === key) return;
  box.dataset.key = key;
  refill(box, ...data.products.map(product => {
    const where = bins.flatMap((n, i) => n && about(n).product === product.id ? [i + 1] : []);
    const card = make("button", { className: "product", type: "button", onclick: () => { mark = mark === product.id ? 0 : product.id; $("#find").value = ""; drawLive(); } },
      make("img", { src: `img/pallet-${look(product.id)}.webp`, alt: "" }), make("b", { textContent: product.name }),
      make("span", { textContent: where.length ? `${where.length} in the rack` : "None in the rack" }),
      make("span", { textContent: where.length ? `Bin${where.length > 1 ? "s" : ""} ${where.join(", ")}` : "" }));
    card.setAttribute("aria-pressed", mark === product.id);
    return card;
  }));
}

function drawActivity() {
  $("#t-stored").textContent = data.today.stored;
  $("#t-shipped").textContent = data.today.shipped;
  $("#t-seconds").textContent = secs(data.today.seconds);
  $("#activity").replaceChildren(...data.activity.map(a => {
    const [title, text] = {
      store: [`Pallet ${a.pallet} stored in bin ${a.bin}`, `${a.product}, ${secs(a.seconds)}`],
      ship: [`Pallet ${a.pallet} shipped${a.bin ? ` from bin ${a.bin}` : ""}`, `${a.product}, ${secs(a.seconds)}`],
      move: [`Pallet ${a.pallet} moved to bin ${a.bin}`, `${a.product}, ${secs(a.seconds)}`],
      arrive: [`Pallet ${a.pallet} arrived`, a.product],
      alarm: [a.product, a.bin ? "Alarm, still on" : `Alarm, lasted ${long(a.seconds)}`],
    }[a.kind];
    return make("li", { className: a.kind }, make("span", { textContent: when(a.time) }), make("b", { textContent: title }), make("span", { textContent: text }));
  }));
  if (!data.activity.length) $("#activity").append(make("li", {}, make("b", { textContent: "Nothing yet" }), make("span", { textContent: "Press START on the control panel." })));
}

async function openBin(bin) {
  opened = bin;
  drawRack();
  const card = $("#bincard");
  card.hidden = !bin;
  if (!bin) return;
  const answer = await ask("bin", { bin });
  if (opened !== bin) return;
  const number = rack()[bin - 1], p = number ? about(number) : null;
  refill(card,
    make("div", { className: "bar" }, make("h2", { textContent: `Bin ${bin}` }), make("button", { type: "button", textContent: "Close", onclick: () => openBin(0) })),
    p ? make("img", { src: `img/pallet-${look(p.product)}.webp`, alt: "" }) : null,
    make("p", {}, p ? make("b", { textContent: `Pallet ${number}, ${p.name}` }) : "This bin is free."),
    p?.stored ? make("p", { textContent: `Stored ${when(p.stored)}, here for ${since(p.stored)}.` }) : null,
    make("p", { textContent: answer.jobs ? `${answer.jobs} job${answer.jobs > 1 ? "s" : ""} in this bin so far.` : "No crane job in this bin yet." }),
    answer.history.length ? make("ul", {}, ...answer.history.map(j => make("li", {},
      `${{ store: "Stored", ship: "Shipped", move: "Moved" }[j.job]} ${j.pallet}`, make("span", { textContent: when(j.time) })))) : null);
}

/* ----------------------------------------------------------- the tooltip */
function tip(target, title, lines) {
  const box = $("#tip");
  const show = (x, y) => {
    box.replaceChildren(title, ...lines.map(([kind, value, name]) =>
      make("p", {}, kind ? make("i", { className: kind }) : null, make("b", { textContent: value }), name)));
    box.hidden = false;
    box.style.left = `${Math.min(x + 14, innerWidth - box.offsetWidth - 8)}px`;
    box.style.top = `${y - box.offsetHeight - 10 < 8 ? y + 18 : y - box.offsetHeight - 10}px`;
  };
  target.addEventListener("pointermove", e => show(e.clientX, e.clientY));
  target.addEventListener("focus", () => { const r = target.getBoundingClientRect(); show(r.x + r.width / 2, r.y + 20); });
  for (const gone of ["pointerleave", "blur"]) target.addEventListener(gone, () => { box.hidden = true; });
}

/* ------------------------------------------------------------- the charts */
/** Columns on a common base line. x goes from 0 to 1, right = free space beside the plot in pixels */
function chart(box, top, columns, marks, labels, right = 0) {
  const W = box.clientWidth - 32, H = box.clientHeight - 16, L = 34, B = 22, T = 10, w = W - L - right, h = H - T - B;
  const step = [1, 2, 5, 10, 20, 50, 100, 200, 500].find(s => top / s <= 4) ?? 1000, max = Math.max(1, Math.ceil(top / step)) * step;
  const y = v => T + h - v / max * h, svg = draw("svg", { width: W, height: H, role: "img" });
  for (let v = 0; v <= max; v += step)
    svg.append(draw("line", { class: v ? "grid" : "base", x1: L, x2: L + w, y1: y(v) + 0.5, y2: y(v) + 0.5 }),
      draw("text", { x: L - 8, y: y(v) + 4, "text-anchor": "end" }, String(v)));
  for (const c of columns) {
    if (!c.value) continue;
    const x = L + c.x * w, cw = c.w, t = y(c.value), r = Math.min(4, cw / 2, y(0) - t);
    svg.append(draw("path", { class: c.kind, d: `M${x} ${y(0)}V${t + r}Q${x} ${t} ${x + r} ${t}H${x + cw - r}Q${x + cw} ${t} ${x + cw} ${t + r}V${y(0)}Z` }));
  }
  for (const [at, text, anchor = "middle"] of labels) svg.append(draw("text", { x: L + at * w, y: H - 4, "text-anchor": anchor }, text));
  for (const m of marks) {
    const hot = draw("rect", { class: "hot", x: L + m.x * w, y: T, width: m.w * w, height: h, tabindex: 0, "aria-label": `${m.title}: ${m.lines.map(l => `${l[1]} ${l[2]}`).join(", ")}` });
    tip(hot, m.title, m.lines);
    svg.append(hot);
  }
  refill(box, svg);
  return { svg, y, from: L, to: L + w };
}

function drawFlow(answer) {
  const { slots, size } = answer, n = slots.length, box = $("#flow");
  const w = Math.min(24, ((box.clientWidth - 66) / n - 8) / 2), share = 1 / (box.clientWidth - 66);
  const label = t => size === 86400 ? t.toLocaleDateString("en-GB", { weekday: "short", day: "numeric" }) : hour(t);
  const columns = [], marks = [], labels = [], every = { 300: 2, 3600: 3, 86400: 1 }[size];
  slots.forEach((s, i) => {
    const from = new Date(s.time.replace(" ", "T")), middle = (i + 0.5) / n;
    columns.push({ kind: "store", value: s.store, x: middle - (w + 1) * share, w }, { kind: "ship", value: s.ship, x: middle + share, w });
    marks.push({ x: i / n, w: 1 / n, title: size === 86400 ? label(from) : `${hour(from)} to ${hour(new Date(+from + size * 1000))}`,
                 lines: [["store", s.store, "stored"], ["ship", s.ship, "shipped"]] });
    if (i % every === 0) labels.push([middle, label(from)]);
  });
  $("#flow-title").textContent = { 300: "Pallets per 5 minutes", 3600: "Pallets per hour", 86400: "Pallets per day" }[size];
  chart(box, Math.max(4, ...slots.flatMap(s => [s.store, s.ship])), columns, marks, labels);
}

function drawSpeed(answer) {
  const box = $("#speed"), list = answer.rows.filter(j => j.seconds !== null).slice(0, 40).reverse(), n = Math.max(list.length, 20);
  if (!list.length) return note(box);
  const right = 92, wide = box.clientWidth - 66 - right, w = Math.min(14, wide / n - 3), share = 1 / wide;
  const { svg, y, from, to } = chart(box, Math.max(4, ...list.map(j => j.seconds)),
    list.map((j, i) => ({ kind: j.job === "ship" ? "ship" : "store", value: j.seconds, x: (i + 0.5) / n - w / 2 * share, w })),
    list.map((j, i) => ({ x: i / n, w: 1 / n, title: `Pallet ${j.pallet}, ${j.product}`,
                          lines: [[j.job === "ship" ? "ship" : "store", secs(j.seconds), `${j.job === "ship" ? "from" : "to"} bin ${j.bin}`], ["", when(j.time), ""]] })),
    [[0, list[0].time.slice(11, 16), "start"], ...list.length > 8 ? [[list.length / n, list.at(-1).time.slice(11, 16), "end"]] : []], right);
  const mean = answer.total.seconds;
  svg.append(draw("line", { class: "mean", x1: from, x2: to, y1: y(mean), y2: y(mean) }),
    draw("text", { class: "mean-text", x: to + 8, y: y(mean) + 4 }, `Average ${secs(mean)}`));
}

function drawHeat(bins) {
  const most = Math.max(1, ...Object.values(bins));
  $("#heat").replaceChildren(...Array.from({ length: 24 }, (_, i) => {
    const bin = (3 - Math.floor(i / 6)) * 6 + i % 6 + 1, n = bins[bin] ?? 0, share = n / most;
    const e = make("div", {}, `Bin ${bin}`, make("b", { textContent: n }));
    e.style.background = `color-mix(in oklab, #5f93d6 ${Math.round(share * 100)}%, #eef3f9)`;
    return e;
  }));
}
const note = box => box.replaceChildren(make("p", { className: "empty-note", textContent: "No crane jobs in this period yet." }));

/* ------------------------------------------------------- tables and pages */
function table(id, head, lines, nothing) {
  const cell = v => v instanceof Node ? v : make("td", { textContent: v ?? "" });
  $(id).replaceChildren(make("thead", {}, make("tr", {}, ...head.map(h => make("th", { textContent: h, scope: "col" })))),
    make("tbody", {}, ...lines.length ? lines.map(l => make("tr", {}, ...l.map(cell)))
      : [make("tr", {}, make("td", { colSpan: head.length, className: "empty-note", textContent: nothing }))]));
}
const strong = text => make("td", {}, make("b", { textContent: text }));
const tag = (kind, text) => make("td", {}, make("span", { className: `tag ${kind}`, textContent: text }));

async function drawPallets() {
  const { count, rows } = await ask("pallets", { place, find: wanted() });
  const sum = keys => keys.reduce((n, k) => n + (count[k] ?? 0), 0);
  const total = { here: sum(["rack", "crane", "infeed"]), shipped: sum(["shipped"]), lost: sum(["lost"]), removed: sum(["removed"]), all: sum(Object.keys(count)) };
  refill($("#places"), ...Object.keys(total).filter(k => total[k] || k === place || k === "here").map(k => {
    const b = make("button", { type: "button", onclick: () => { place = k; drawPallets(); } }, PLACES[k], make("span", { textContent: total[k] }));
    b.setAttribute("aria-pressed", k === place);
    return b;
  }));
  table("#pallet-table", ["", "Pallet", "Product", "Where", "Arrived", "Stored", "Shipped", "Time in the rack"], rows.map(p => [
    make("td", { className: "pic" }, make("img", { src: `img/pallet-${look(p.product)}.webp`, alt: "" })), strong(p.number), p.name,
    tag(p.place, p.place === "rack" ? `Bin ${p.bin}` : PLACES[p.place] ?? p.place), when(p.arrived), when(p.stored), when(p.shipped),
    p.stored && (p.shipped || p.place === "rack") ? since(p.stored, p.shipped) : ""]),
    wanted() ? "No pallet matches your search." : "No pallets here.");
  $("#cut").hidden = rows.length < 200;
}

async function drawJobs() {
  const answer = await ask("jobs", { period }), t = answer.total;
  for (const b of $("#periods").children) b.setAttribute("aria-pressed", b.value === period);
  const tile = (name, value, text) => make("div", { className: "tile" }, make("dt", { textContent: name }), make("dd", {}, make("b", { textContent: value })), make("small", { textContent: text }));
  $("#job-tiles").replaceChildren(tile("Stored", t.stored, "pallets"), tile("Shipped", t.shipped, "pallets"),
    tile("Average time", secs(t.seconds), "per job"), tile("Slowest job", secs(t.longest), ""));
  t.jobs ? drawFlow(answer) : note($("#flow"));
  drawSpeed(answer);
  drawHeat(answer.bins);
  table("#job-table", ["Time", "Job", "Pallet", "Product", "Bin", "Seconds"], answer.rows.map(j => [
    when(j.time), tag(j.job, { store: "Stored", ship: "Shipped", move: "Moved" }[j.job]), strong(j.pallet), j.product, j.bin, j.seconds?.toFixed(1)]),
    "No crane jobs in this period yet.");
}

async function drawAlarms() {
  const { names, types, rows } = await ask("alarms");
  table("#help-table", ["Alarm", "Times", "What to do"], names.map(n => [
    live.alarms?.includes(n) ? tag("on", n) : strong(n), types[n]?.times ?? 0, make("td", { className: "free", textContent: HELP[n] ?? "" })]), "");
  table("#alarm-table", ["Alarm", "Came", "Lasted"], rows.map(a => [
    a.ended ? strong(a.name) : tag("on", a.name), when(a.started), a.ended ? long(a.seconds) : `${long(a.seconds)}, still on`]), "No alarms so far.");
}

async function showPage() {
  const now = page();
  for (const p of document.querySelectorAll(".page")) p.hidden = p.id !== `page-${now}`;
  for (const a of document.querySelectorAll("nav a")) a.hash === `#${now}` ? a.setAttribute("aria-current", "page") : a.removeAttribute("aria-current");
  $("#tip").hidden = true;
  try {
    await { pallets: drawPallets, jobs: drawJobs, alarms: drawAlarms }[now]?.();
  } catch (error) { console.warn(error); }
}

/* --------------------------------------------------------------- start up */
async function refresh() {
  try { data = await ask("overview"); } catch { return setTimeout(refresh, 2000); }
  drawLive();
  drawActivity();
  if (opened) openBin(opened);
  showPage();
}

const stream = new EventSource("/live");
stream.onmessage = e => {
  const before = live.data;
  live = JSON.parse(e.data);
  running = true;
  if (live.data !== before) refresh();
  drawLive();
};
stream.onerror = () => { running = false; live = { ...live, plc: false, sim: false, hmi: false, data: null }; drawLive(); };

$("#find").addEventListener("input", () => { mark = 0; drawLive(); if (page() === "pallets") showPage(); });
$("#find").addEventListener("keydown", e => { if (e.key === "Enter") location.hash = "#pallets"; });
$("#periods").addEventListener("click", e => { if (e.target.value) { period = e.target.value; showPage(); } });
addEventListener("hashchange", () => { scrollTo(0, 0); showPage(); });
addEventListener("resize", () => page() === "jobs" && showPage());
const tick = () => { const t = new Date(); $("#clock").textContent = `${t.toLocaleDateString("en-GB", { weekday: "short", day: "numeric", month: "short", year: "numeric" })}, ${t.toLocaleTimeString("en-GB")}`; };
setInterval(tick, 1000);
setInterval(() => page() !== "rack" && showPage(), 20000);
tick();
showPage();
