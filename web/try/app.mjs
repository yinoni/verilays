// The try-it page: two files in, the guessed match as a form, the report out. Everything runs here.
import { Engine, PYODIDE_URL } from "./engine.mjs";

const $ = (id) => document.getElementById(id);
const files = { actions: null, records: null };
let engine = null;
let proposal = null;
let lastReport = null;

function show(el, on = true) { el.hidden = !on; }
function notice(el, text) { el.textContent = text || ""; show(el, Boolean(text)); }

async function start() {
  try {
    const manifest = await (await fetch("engine/manifest.json")).json();
    const py = await loadPyodide({ indexURL: PYODIDE_URL });
    engine = await Engine.start(py, manifest,
      async (name) => new Uint8Array(await (await fetch(`engine/lookback/${name}`)).arrayBuffer()));
    notice($("engine-status"), "");
    $("try-examples").disabled = false;
    maybePropose();
  } catch (error) {
    $("engine-status").classList.add("notice-error");
    notice($("engine-status"), `Python couldn't load in this browser (${error.message}). Try a recent Chrome, Firefox or Safari.`);
  }
}

// ---- Steps 1 and 2: the two files ----

for (const drop of document.querySelectorAll(".drop")) {
  const slot = drop.dataset.slot;
  const input = drop.querySelector("input");
  input.addEventListener("change", () => input.files[0] && take(slot, input.files[0]));
  drop.addEventListener("dragover", (event) => { event.preventDefault(); drop.classList.add("over"); });
  drop.addEventListener("dragleave", () => drop.classList.remove("over"));
  drop.addEventListener("drop", (event) => {
    event.preventDefault();
    drop.classList.remove("over");
    if (event.dataTransfer.files[0]) take(slot, event.dataTransfer.files[0]);
  });
}

async function take(slot, file) {
  files[slot] = { name: file.name, bytes: new Uint8Array(await file.arrayBuffer()) };
  document.querySelector(`.drop[data-slot=${slot}] .drop-name`).textContent = file.name;
  document.querySelector(`.drop[data-slot=${slot}]`).classList.add("has-file");
  maybePropose();
}

$("try-examples").addEventListener("click", async () => {
  const load = async (name) => new Uint8Array(await (await fetch(`examples/${name}`)).arrayBuffer());
  files.actions = { name: "calls.json", bytes: await load("calls.json") };
  files.records = { name: "calendar.ics", bytes: await load("calendar.ics") };
  for (const [slot, name] of [["actions", "calls.json"], ["records", "calendar.ics"]]) {
    document.querySelector(`.drop[data-slot=${slot}] .drop-name`).textContent = `${name} (example)`;
    document.querySelector(`.drop[data-slot=${slot}]`).classList.add("has-file");
  }
  maybePropose();
});

const paths = {};

async function maybePropose() {
  if (!engine || !files.actions || !files.records) return;
  notice($("file-error"), "");
  show($("report"), false);
  paths.actions = await engine.put("actions", files.actions.name, files.actions.bytes);
  paths.records = await engine.put("records", files.records.name, files.records.bytes);
  proposal = engine.propose(paths.actions, paths.records);
  if (!proposal.ok) {
    show($("step-match"), false);
    notice($("file-error"), `Couldn't read the files: ${proposal.error}.`);
    return;
  }
  renderForm(proposal);
  show($("step-match"));
  $("step-match").scrollIntoView({ behavior: "smooth", block: "start" });
}

// ---- Step 3: the match, as a form ----

function select(options, value, { blank } = {}) {
  const el = document.createElement("select");
  if (blank) el.append(new Option(blank, ""));
  for (const option of options) el.append(new Option(option, option));
  if (value && !options.includes(value)) el.append(new Option(value, value));
  el.value = value || "";
  return el;
}

function row(label, ...controls) {
  const el = document.createElement("div");
  el.className = "row";
  const text = document.createElement("span");
  text.className = "row-label";
  text.textContent = label;
  el.append(text, ...controls);
  return el;
}

function pair(columns, fields, column, field) {
  const el = document.createElement("div");
  el.className = "pair";
  const remove = document.createElement("button");
  remove.type = "button";
  remove.className = "remove";
  remove.setAttribute("aria-label", "Remove this field");
  remove.textContent = "×";
  remove.addEventListener("click", () => el.remove());
  const equals = document.createElement("span");
  equals.className = "equals";
  equals.textContent = "should equal the call's";
  el.append(select(columns, column, { blank: "record field…" }), equals, select(fields, field, { blank: "call field…" }), remove);
  return el;
}

function renderForm({ tools, columns, message }) {
  notice($("match-message"), message ? `No match found: ${message}` : "");
  notice($("match-error"), "");
  const box = $("tools");
  box.replaceChildren();
  for (const tool of tools) {
    const setup = tool.setup || {};
    const card = document.createElement("fieldset");
    card.className = "tool";
    card.dataset.tool = tool.tool;

    const legend = document.createElement("legend");
    const on = document.createElement("input");
    on.type = "checkbox";
    on.checked = Boolean(tool.setup);
    on.className = "tool-on";
    const name = document.createElement("strong");
    name.textContent = tool.tool;
    const meta = document.createElement("span");
    meta.className = "tool-meta";
    meta.textContent = `${tool.count} ${tool.count === 1 ? "call" : "calls"}` +
      (tool.matched ? ` · found ${tool.matched[0]} of ${tool.matched[1]} in your records` : " · no match guessed (a read-only tool, usually)");
    const label = document.createElement("label");
    label.append(on, " Check ", name);
    legend.append(label, meta);
    card.append(legend);

    const body = document.createElement("div");
    body.className = "tool-body";
    const [lookupColumn, lookupField] = Object.entries(setup.lookup_field || {})[0] || ["", ""];
    body.append(row("Find its record where", select(columns, lookupColumn, { blank: "record field…" }),
      Object.assign(document.createElement("span"), { className: "equals", textContent: "is the call's" }),
      select(tool.fields, lookupField, { blank: "call field…" })));
    body.lastChild.classList.add("lookup");

    const pairs = document.createElement("div");
    pairs.className = "pairs";
    for (const [column, field] of Object.entries(setup.fields_to_compare || {})) pairs.append(pair(columns, tool.fields, column, field));
    const add = document.createElement("button");
    add.type = "button";
    add.className = "link";
    add.textContent = "+ Add a field to compare";
    add.addEventListener("click", () => pairs.append(pair(columns, tool.fields, "", "")));
    body.append(Object.assign(document.createElement("p"), { className: "sub", textContent: "Then check that each" }), pairs, add);

    const later = select(columns, setup.last_changed, { blank: "none" });
    later.className = "last-changed";
    const status = select(columns, setup.status_column, { blank: "none" });
    status.className = "status-column";
    const cancelled = Object.assign(document.createElement("input"), {
      type: "text", value: setup.cancelled_value || "", placeholder: "e.g. cancelled", className: "cancelled-value" });
    const more = document.createElement("details");
    more.className = "more";
    more.open = false;
    more.append(Object.assign(document.createElement("summary"), { textContent: "Changes made after the call" }),
      row("When a record last changed", later),
      row("A record is cancelled when", status, Object.assign(document.createElement("span"), { className: "equals", textContent: "is" }), cancelled));
    body.append(more);

    card.append(body);
    const sync = () => card.classList.toggle("off", !on.checked);
    on.addEventListener("change", sync);
    sync();
    box.append(card);
  }
}

// The form as the setup the command line reads; an error in words when a checked tool is incomplete.
function readForm() {
  const tools = {};
  for (const card of document.querySelectorAll(".tool")) {
    if (!card.querySelector(".tool-on").checked) continue;
    const tool = card.dataset.tool;
    const [column, field] = [...card.querySelectorAll(".lookup select")].map((el) => el.value);
    const compare = {};
    for (const el of card.querySelectorAll(".pair")) {
      const [c, f] = [...el.querySelectorAll("select")].map((s) => s.value);
      if (c && f) compare[c] = f;
      else if (c || f) return { error: `${tool}: choose both sides of each field to compare, or remove the row` };
    }
    if (Boolean(column) !== Boolean(field)) return { error: `${tool}: choose both sides of how its record is found` };
    if (!column && !Object.keys(compare).length) return { error: `${tool}: choose how its record is found, or a field to compare` };
    const setup = { fields_to_compare: compare };
    if (column) setup.lookup_field = { [column]: field };
    else setup.find_by_fields = true;
    const lastChanged = card.querySelector(".last-changed").value;
    if (lastChanged) setup.last_changed = lastChanged;
    const status = card.querySelector(".status-column").value;
    const cancelled = card.querySelector(".cancelled-value").value.trim();
    if (status && !cancelled) return { error: `${tool}: say which ${status} value means cancelled, or set it to none` };
    if (status) Object.assign(setup, { status_column: status, cancelled_value: cancelled });
    tools[tool] = setup;
  }
  if (!Object.keys(tools).length) return { error: "Tick at least one tool to check" };
  return { tools };
}

$("run").addEventListener("click", () => {
  const form = readForm();
  if (form.error) return notice($("match-error"), `${form.error}.`);
  notice($("match-error"), "");
  const result = engine.check(paths.actions, paths.records, form.tools);
  if (!result.ok) return notice($("match-error"), `Couldn't run the check: ${result.error}.`);
  lastReport = result;
  $("report-body").innerHTML = result.html; // built by Python with every value escaped
  $("setup-yaml").textContent = result.setup;
  show($("report"));
  $("report").scrollIntoView({ behavior: "smooth", block: "start" });
});

$("download").addEventListener("click", async () => {
  const css = await (await fetch("style.css")).text();
  const page = `<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">` +
    `<title>Verilays report</title><style>${css}</style></head><body><main class="wrap report"><h2>Verilays report</h2>` +
    `<div class="report-body">${lastReport.html}</div></main></body></html>`;
  const link = Object.assign(document.createElement("a"), {
    href: URL.createObjectURL(new Blob([page], { type: "text/html" })), download: "verilays-report.html" });
  link.click();
  URL.revokeObjectURL(link.href);
});

start();
