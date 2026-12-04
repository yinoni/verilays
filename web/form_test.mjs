// The form's rules (form.mjs) for the pytest suite: node web/form_test.mjs STATES.json → the setups, as JSON.
import { readFileSync } from "node:fs";
import { setupFromState } from "./try/form.mjs";

const cases = JSON.parse(readFileSync(process.argv[2], "utf8"));
process.stdout.write(JSON.stringify(cases.map(setupFromState)));
