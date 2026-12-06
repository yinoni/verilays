// The try-it page: two files in, the guessed match as a form, the report out. Everything runs here.
import { Engine, loadPython } from "./engine.mjs";
import { setupFromState, stateFromProposal } from "./form.mjs";

const $ = (id) => document.getElementById(id);
const files = { actions: null, records: null };
const paths = { actions: null, records: null };
let engine = null;
let lastReport = null;
// One file step at a time: a second drop waits for the first to finish.
let queue = Promise.resolve();

function show(el, on = true) { el.hidden = !on; }
function notice(el, text) { el.textContent = text || ""; show(el, Boolean(text)); }
// An error the person must see: put it on screen, wherever the page is scrolled to.
function problem(el, text) {
  notice(el, text);
  el.scrollIntoView({ behavior: "smooth", block: "nearest" });
}
function clearReport() { lastReport = null; show($("report"), false); }

async function start() {
  try {
    const manifest = await (await fetch("engine/manifest.json")).json();
    const py = await loadPython();
    engine = await Engine.start(py, manifest,
      async (name) => new Uint8Array(await (await fetch(`engine/lookback/${name}`)).arrayBuffer()));
    notice($("engine-status"), "");
    $("try-examples").disabled = false;
    propose();
    // A link to ?example opens on the example's report: what a post or the README can point to.
    if (new URLSearchParams(location.search).has("example")) showExample();
  } catch (error) {
    $("engine-status").classList.add("notice-error");
    notice($("engine-status"), `Python couldn't load in this browser (${error.message}). Try a recent Chrome, Firefox or Safari.`);
  }
}

// ---- Steps 1 and 2: the two files ----

function label(slot, text) {
  document.querySelector(`.drop[data-slot=${slot}] .drop-name`).textContent = text;
  document.querySelector(`.drop[data-slot=${slot}]`).classList.add("has-file");
}

for (const drop of document.querySelectorAll(".drop")) {
  const slot = drop.dataset.slot;
  const input = drop.querySelector("input");
  input.addEventListener("change", () => {
    if (input.files[0]) take(slot, input.files[0]);
    input.value = ""; // so picking the same file again, after editing it, is read again
  });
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
  label(slot, file.name);
  propose();
}

// The example: the clinic's week and its calendar, checked with the guessed match, and the report shown.
async function showExample() {
  try {
    const load = async (name) => new Uint8Array(await (await fetch(`examples/${name}`)).arrayBuffer());
    files.actions = { name: "calls.json", bytes: await load("calls.json") };
    files.records = { name: "calendar.ics", bytes: await load("calendar.ics") };
  } catch (error) {
    return problem($("file-error"), `Couldn't load the example files (${error.message}).`);
  }
  label("actions", "calls.json (example)");
  label("records", "calendar.ics (example)");
  await propose(false);
  if (!$("step-match").hidden) runCheck();
}

$("try-examples").addEventListener("click", showExample);

function propose(scroll = true) {
  const run = () => proposeNow(scroll);
  queue = queue.then(run, run);
  return queue;
}

async function proposeNow(scroll = true) {
  if (!engine || !files.actions || !files.records) return;
  notice($("file-error"), "");
  clearReport();
  show($("step-match"), false);
  try {
    paths.actions = await engine.put("actions", files.actions.name, files.actions.bytes);
    paths.records = await engine.put("records", files.records.name, files.records.bytes);
  } catch (error) {
    paths.actions = paths.records = null;
    const last = String(error.message || error).trim().split("\n").pop(); // a Python error's last line
    problem($("file-error"), `Couldn't open the files: ${last}.`);
    return;
  }
  const proposal = engine.propose(paths.actions, paths.records);
  if (!proposal.ok) return problem($("file-error"), `Couldn't read the files: ${proposal.error}.`);
  renderForm(proposal);
  show($("step-match"));
  if (scroll) $("step-match").scrollIntoView({ behavior: "smooth", block: "start" });
}

// ---- Step 3: the match, as a form ----

function el(tag, props = {}, ...children) {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children);
  return node;
}

function select(options, value, blank) {
  const node = el("select");
  node.append(new Option(blank, ""));
  for (const option of options) node.append(new Option(option, option));
  if (value && !options.includes(value)) node.append(new Option(value, value));
  node.value = value || "";
  return node;
}

function removable(className, ...controls) {
  const node = el("div", { className: `pair ${className}` }, ...controls);
  const remove = el("button", { type: "button", className: "remove", textContent: "×" });
  remove.setAttribute("aria-label", "Remove this row");
  remove.addEventListener("click", () => node.remove());
  node.append(remove);
  return node;
}

const compareRow = (columns, args, [column, argument]) => removable("compare",
  select(columns, column, "record field…"), el("span", { className: "equals", textContent: "should equal the call's" }),
  select(args, argument, "argument…"));

const expectedRow = (columns, [column, value]) => removable("expected",
  select(columns, column, "record field…"), el("span", { className: "equals", textContent: "should be" }),
  el("input", { type: "text", value, placeholder: "e.g. confirmed" }));

function row(text, ...controls) {
  return el("div", { className: "row" }, el("span", { className: "row-label", textContent: text }), ...controls);
}

function renderForm({ tools, columns, message }) {
  notice($("match-message"), message ? `No match found: ${message}` : "");
  notice($("match-error"), "");
  const box = $("tools");
  box.replaceChildren();
  for (const tool of tools) {
    const state = stateFromProposal(tool);
    const args = tool.arguments || [];
    const card = el("fieldset", { className: "tool" });
    card.dataset.tool = tool.tool;

    const on = el("input", { type: "checkbox", checked: state.on, className: "tool-on" });
    const meta = `${tool.count} ${tool.count === 1 ? "call" : "calls"}` +
      (tool.matched ? ` · found ${tool.matched[0]} of ${tool.matched[1]} in your records` : " · no match guessed (a read-only tool, usually)");
    card.append(el("legend", {}, el("label", {}, on, " Check ", el("strong", { textContent: tool.tool })),
      el("span", { className: "tool-meta", textContent: meta })));

    const body = el("div", { className: "tool-body" });
    // The record is found by the tool's answer (a new booking's id) or one of its arguments.
    body.append(row("Find its record where", select(columns, state.lookup[0], "record field…"),
      el("span", { className: "equals", textContent: "is the call's" }), select(tool.fields || [], state.lookup[1], "answer or argument…")));
    body.lastChild.classList.add("lookup");

    // Compared fields are what the agent sent: the tool's arguments.
    const pairs = el("div", { className: "pairs" }, ...state.compare.map((pair) => compareRow(columns, args, pair)));
    const addCompare = el("button", { type: "button", className: "link", textContent: "+ Add a field to compare" });
    addCompare.addEventListener("click", () => pairs.append(compareRow(columns, args, ["", ""])));
    body.append(el("p", { className: "sub", textContent: "Then check that each" }), pairs, addCompare);

    const expected = el("div", { className: "pairs" }, ...state.expected.map((pair) => expectedRow(columns, pair)));
    const addExpected = el("button", { type: "button", className: "link", textContent: "+ Add a value the tool sets" });
    addExpected.addEventListener("click", () => expected.append(expectedRow(columns, ["", ""])));

    const cancelled = el("input", { type: "text", value: state.cancelled, placeholder: "e.g. cancelled", className: "cancelled-value" });
    const more = el("details", { className: "more" },
      el("summary", { textContent: "More: values the tool sets, changes after the call" }),
      el("p", { className: "sub", textContent: "Values the tool sets that aren't arguments (a cancel tool: status should be cancelled)" }),
      expected, addExpected,
      row("When a record last changed", Object.assign(select(columns, state.lastChanged, "none"), { className: "last-changed" })),
      row("A record is cancelled when", Object.assign(select(columns, state.status, "none"), { className: "status-column" }),
        el("span", { className: "equals", textContent: "is" }), cancelled));
    body.append(more);

    card.append(body);
    const sync = () => card.classList.toggle("off", !on.checked);
    on.addEventListener("change", sync);
    sync();
    box.append(card);
  }
}

// What the form says, as plain data for form.mjs.
function readState() {
  return [...document.querySelectorAll(".tool")].map((card) => {
    const pairs = (selector) => [...card.querySelectorAll(selector)].map((node) =>
      [...node.querySelectorAll("select, input")].map((control) => control.value));
    return {
      tool: card.dataset.tool,
      on: card.querySelector(".tool-on").checked,
      lookup: [...card.querySelectorAll(".lookup select")].map((node) => node.value),
      compare: pairs(".pair.compare"),
      expected: pairs(".pair.expected"),
      lastChanged: card.querySelector(".last-changed").value,
      status: card.querySelector(".status-column").value,
      cancelled: card.querySelector(".cancelled-value").value,
    };
  });
}

$("run").addEventListener("click", runCheck);

function runCheck() {
  clearReport();
  const form = setupFromState(readState());
  if (form.error) return problem($("match-error"), `${form.error}.`);
  notice($("match-error"), "");
  const result = engine.check(paths.actions, paths.records, form.tools);
  if (!result.ok) return problem($("match-error"), `Couldn't run the check: ${result.error}.`);
  lastReport = result;
  $("report-body").innerHTML = result.html; // built by Python with every value escaped
  $("setup-yaml").textContent = result.setup;
  show($("report"));
  $("report").scrollIntoView({ behavior: "smooth", block: "start" });
}

$("download").addEventListener("click", async () => {
  if (!lastReport) return;
  const css = await (await fetch("style.css")).text();
  const page = `<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">` +
    `<title>Verilays report</title><style>${css}</style></head><body><main class="wrap report"><h2>Verilays report</h2>` +
    `<div class="report-body">${lastReport.html}</div></main></body></html>`;
  const link = el("a", { href: URL.createObjectURL(new Blob([page], { type: "text/html" })), download: "verilays-report.html" });
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(link.href), 10_000); // Safari cancels a download revoked at once
});

start();
