// The engine test's runner: the try-it page's engine (engine.mjs) on each case, in Pyodide under Node.
// node web/engine_test.mjs DIST CASES.json → prints {"case": {"proposal": ..., "report": ...}} as JSON.
// Each case: {"name", "actions", "records", "tools", "checked_at"}; tools as the page's form sends them.
import { readFileSync } from "node:fs";
import { basename } from "node:path";
import { loadPyodide } from "pyodide";
import { Engine } from "./try/engine.mjs";

const [dist, casesPath] = process.argv.slice(2);
const manifest = JSON.parse(readFileSync(`${dist}/engine/manifest.json`, "utf8"));
const py = await loadPyodide({ stdout: () => {}, stderr: () => {} });
const engine = await Engine.start(py, manifest, async (name) => readFileSync(`${dist}/engine/lookback/${name}`));

const out = {};
for (const c of JSON.parse(readFileSync(casesPath, "utf8"))) {
  const actions = await engine.put("actions", basename(c.actions), readFileSync(c.actions));
  const records = await engine.put("records", basename(c.records), readFileSync(c.records));
  out[c.name] = { proposal: engine.propose(actions, records), report: engine.check(actions, records, c.tools, c.checked_at) };
}
process.stdout.write(JSON.stringify(out));
