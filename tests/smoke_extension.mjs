/**
 * Offline TypeScript/runtime smoke for extensions/llm-as-a-verifier.ts.
 *
 * Loads the extension through Node type stripping, registers the tool against
 * a stub ExtensionAPI, and executes it end-to-end against
 * bin/pi-llm-verifier.py with the verifier CLIs pointed at the deterministic
 * fake (tests/fixtures/fake_cli.py). No real API call is made.
 *
 * Run: node --experimental-strip-types tests/smoke_extension.mjs
 */

import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";

const here = dirname(fileURLToPath(import.meta.url));
const root = join(here, "..");
const fakeCli = join(here, "fixtures", "fake_cli.py");
const fakeFull = join(here, "fixtures", "fake_full_runner.py");
const touchFile = join(here, "..", ".smoke-touch.tmp");

process.env.PI_VERIFIER_GLM_CMD = `python3 ${fakeCli} --role glm`;
process.env.PI_VERIFIER_AGY_CMD = `python3 ${fakeCli} --role agy`;
process.env.PI_VERIFIER_LUNA_CMD = `python3 ${fakeCli} --role luna`;
process.env.FAKE_TOUCH = touchFile;
try { (await import("node:fs")).rmSync(touchFile, { force: true }); } catch {}

const registeredTools = new Map();
const pi = {
  registerTool(def) {
    registeredTools.set(def.name, def);
  },
  async exec(cmd, args) {
    const res = spawnSync(cmd, args, {
      encoding: "utf8",
      timeout: 120_000,
      env: process.env,
      cwd: root,
    });
    return {
      stdout: res.stdout ?? "",
      stderr: res.stderr ?? "",
      code: res.status ?? 1,
      killed: Boolean(res.signal),
    };
  },
};

const { default: extension } = await import(join(root, "extensions", "llm-as-a-verifier.ts"));
extension(pi);

function assert(condition, message) {
  if (!condition) {
    console.error(`SMOKE FAIL: ${message}`);
    process.exit(1);
  }
}

const registered = registeredTools.get("llm_verify_candidates");
assert(registered && registered.name === "llm_verify_candidates", "tool registered");
assert(registeredTools.has("llm_compare_candidates"), "compare tool registered");
assert(registeredTools.has("llm_track_progress"), "track tool registered");
assert(registeredTools.has("llm_progress_tracker"), "tracker tool registered");
assert(registered.parameters.required.includes("candidates"), "schema requires candidates");

const baseParams = {
  task: "Fix the flaky login test without weakening assertions.",
  criteria: ["tests pass deterministically"],
  candidates: [
    {
      id: "cand-a",
      label: "Explicit wait",
      trajectory:
        "Replaced sleep with a condition poll; ran python3 -m pytest -q tests/login: 8 passed.",
    },
    {
      id: "cand-b",
      label: "Retry loop",
      trajectory: "Added retries around the assertion; tests pass but assertions still flaky.",
    },
  ],
};

// 1. Selected path
process.env.FAKE_SCENARIO = "agree";
let result = await registered.execute("smoke-1", baseParams, undefined, undefined, {});
let report = JSON.parse(result.content[0].text);
assert(report.status === "SELECTED", `expected SELECTED, got ${report.status}`);
assert(report.winner === "cand-a", `expected cand-a, got ${report.winner}`);
assert(result.details.report.mode === "pi-discrete-judge", "mode label");
assert(result.details.report.logprob_parity === false, "no logprob parity claim");

// 2. Blocked path surfaces BLOCKED (not a thrown error)
process.env.FAKE_SCENARIO = "luna_disagree";
result = await registered.execute("smoke-2", baseParams, undefined, undefined, {});
report = JSON.parse(result.content[0].text);
assert(report.status === "BLOCKED", `expected BLOCKED, got ${report.status}`);
assert(report.block_reason === "material_disagreement", "block reason propagated");

// 3. checkInput fast path
process.env.FAKE_SCENARIO = "agree";
result = await registered.execute(
  "smoke-3",
  { ...baseParams, options: { checkInput: true } },
  undefined,
  undefined,
  {},
);
report = JSON.parse(result.content[0].text);
assert(report.status === "INPUT_OK", `expected INPUT_OK, got ${report.status}`);

// Full-fidelity registration/tool paths use a deterministic fake runner.
process.env.PI_LLM_VERIFIER_BIN = fakeFull;
const compare = registeredTools.get("llm_compare_candidates");
const track = registeredTools.get("llm_track_progress");
const tracker = registeredTools.get("llm_progress_tracker");
let full = await compare.execute("full-compare", {task:"t", criteria:["c"], candidate_a:{id:"a",trajectory:"a"}, candidate_b:{id:"b",trajectory:"b"}}, undefined, undefined, {});
assert(JSON.parse(full.content[0].text).status === "OK", "compare path");
full = await track.execute("full-track", {task:"t", steps:["step"]}, undefined, undefined, {});
assert(JSON.parse(full.content[0].text).status === "OK", "track path");
full = await tracker.execute("tracker-create", {operation:"create", task:"t"}, undefined, undefined, {});
const trackerId = JSON.parse(full.content[0].text).trackerId; assert(trackerId, "tracker create");
full = await tracker.execute("tracker-update", {operation:"update", trackerId, step:"observed"}, undefined, undefined, {});
assert(JSON.parse(full.content[0].text).status === "OK", "tracker update");
full = await tracker.execute("tracker-result", {operation:"result", trackerId}, undefined, undefined, {});
assert(JSON.parse(full.content[0].text).status === "OK", "tracker result");
full = await tracker.execute("tracker-drop", {operation:"drop", trackerId}, undefined, undefined, {});
assert(JSON.parse(full.content[0].text).status === "OK", "tracker drop");

// Luna must not have been invoked during the blocked run: replay the touch log
const { readFileSync, rmSync } = await import("node:fs");
try {
  const calls = readFileSync(touchFile, "utf8").split("\n").filter(Boolean);
  // run 1 (agree): glm+agy passes, luna confirms; run 2 (luna_disagree):
  // glm+agy passes, luna arbitrates a disagreement; run 3 (checkInput): none.
  const lunaCalls = calls.filter((c) => c === "luna:arbiter").length;
  assert(lunaCalls === 2, `luna called ${lunaCalls} times, expected 2`);
  assert(
    calls[0].startsWith("glm:") && calls.some((c) => c.startsWith("agy:")),
    "independent passes ran in order",
  );
} finally {
  rmSync(touchFile, { force: true });
}

console.log("SMOKE OK: extension tool selected/blocked/checkInput paths verified");
