// Separate Node.js adviser, standard JSON/stdio, no AION dependency.
import { readFileSync } from "node:fs";
const req = JSON.parse(readFileSync(0, "utf8"));
const p = req.problem, system_id = "node-cost";
const evaluate = o => ({
  cost_limit: o.cost <= p.budget,
  quality_floor: o.quality >= p.quality_min,
  owner_saving: o.cost <= p.target_cost,
  peer_speed: o.minutes <= p.target_minutes
});
const mandatory = o => o.cost <= p.budget && o.quality >= p.quality_min;
let result = {system_id, nonce: req.nonce};
if (process.argv.includes("--slow")) {
  await new Promise(resolve => setTimeout(resolve, 60000));
}
if (req.op === "advise") {
  const order = [...p.options].sort((a,b) =>
    Number(mandatory(b)) - Number(mandatory(a)) || a.cost - b.cost ||
    a.id.localeCompare(b.id));
  result.option_id = order[0].id;
  result.positions = evaluate(order[0]);
} else if (req.op === "review") {
  const a = req.assessment;
  const choice = p.options.find(o => o.id === a.selected_option);
  result.input_sha256 = a.input_sha256;
  result.selected_option = a.selected_option;
  result.accepted = Boolean((choice ? mandatory(choice) :
    a.selected_option === null && !p.options.some(mandatory)) &&
    a.no_execution && !a.verified);
} else {
  process.exit(2);
}
process.stdout.write(JSON.stringify(result));
