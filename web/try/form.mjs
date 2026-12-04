// The match form as plain data, and the setup it means: the rules the page applies before anything runs.
// No DOM here, so the engine test runs the same code under Node.
//
// One tool's form: {tool, on, lookup: [record field, call field], compare: [[record field, argument]],
//   expected: [[record field, value]], lastChanged, status, cancelled}; "" is an empty choice.

// The form's starting state for one tool of the proposal: the guessed match, or an empty unticked form.
export function stateFromProposal(tool) {
  const setup = tool.setup || {};
  const [lookupColumn, lookupField] = Object.entries(setup.lookup_field || {})[0] || ["", ""];
  return {
    tool: tool.tool,
    on: Boolean(tool.setup),
    lookup: [lookupColumn, lookupField],
    compare: Object.entries(setup.fields_to_compare || {}),
    expected: Object.entries(setup.expected || {}).map(([column, value]) => [column, String(value)]),
    lastChanged: setup.last_changed || "",
    status: setup.status_column || "",
    cancelled: setup.cancelled_value || "",
  };
}

const complete = (row) => row[0] !== "" && row[1] !== "";
const blank = (row) => row[0] === "" && row[1] === "";

// {tools: {tool: setup}} as the command line's setup reads it, or {error: what to fix, in words}.
export function setupFromState(states) {
  // Entries and Sets, not `in` on plain objects: a column may be named "constructor" or "__proto__".
  const tools = [];
  for (const state of states) {
    if (!state.on) continue;
    const name = state.tool;
    const compare = [];
    const seen = new Set();
    for (const row of state.compare) {
      if (blank(row)) continue;
      if (!complete(row)) return { error: `${name}: choose both sides of each field to compare, or remove the row` };
      if (seen.has(row[0])) return { error: `${name}: ${row[0]} is compared twice; keep one` };
      seen.add(row[0]);
      compare.push(row);
    }
    const expected = [];
    for (const row of state.expected || []) {
      if (blank(row)) continue;
      if (!complete(row)) return { error: `${name}: give both the record field and the value it should have, or remove the row` };
      if (seen.has(row[0])) return { error: `${name}: ${row[0]} is checked twice; keep one` };
      seen.add(row[0]);
      expected.push(row);
    }
    const [column, field] = state.lookup;
    if (!blank([column, field]) && !complete([column, field])) {
      return { error: `${name}: choose both sides of how its record is found` };
    }
    if (!column && !compare.length) {
      return { error: `${name}: choose how its record is found, or a field to compare` };
    }
    const setup = { fields_to_compare: Object.fromEntries(compare) };
    // No id to find the record by: find the one record whose compared fields all match the call.
    if (column) setup.lookup_field = { [column]: field };
    else setup.find_by_fields = true;
    if (expected.length) setup.expected = Object.fromEntries(expected);
    if (state.lastChanged) setup.last_changed = state.lastChanged;
    const cancelled = (state.cancelled || "").trim();
    if (state.status && !cancelled) return { error: `${name}: say which ${state.status} value means cancelled, or set it to none` };
    if (state.status) Object.assign(setup, { status_column: state.status, cancelled_value: cancelled });
    tools.push([name, setup]);
  }
  if (!tools.length) return { error: "Tick at least one tool to check" };
  return { tools: Object.fromEntries(tools) };
}
