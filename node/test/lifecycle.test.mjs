// The shared lifecycle vectors, run against the Node.js CheckoutService.   node --test test/
//
// The vectors live in ../test-vectors/lifecycle-vectors.json and are also run by the Python adapter;
// python/test_parity.py requires the two transcripts to be identical. Offline: scripted fetch only.

import assert from "node:assert/strict";
import { test } from "node:test";

import { loadVectors, runAll, runScenario } from "../lifecycle-runner.mjs";

const vectors = loadVectors();

for (const scenario of vectors.scenarios) {
  test(`lifecycle vector: ${scenario.name}`, async () => {
    const outcome = await runScenario(scenario, vectors.constants);
    assert.equal(outcome.name, scenario.name);
    assert.ok(outcome.steps.length > 0);
  });
}

test("the vectors cover every lifecycle case the adapters promise", () => {
  const names = vectors.scenarios.map((scenario) => scenario.name);
  assert.equal(new Set(names).size, names.length, "scenario names are unique");
  const wanted = [
    "success_by_webhook",
    "pending_unpaid",
    "duplicate_request",
    "duplicate_webhook",
    "invalid_signatures",
    "definite_failure",
    "ambiguous_outcome",
    "local_expiry",
    "late_settlement",
    "network_interruption",
    "retryable_statuses",
    "tenant_isolation",
  ];
  for (const topic of wanted) assert.ok(names.some((name) => name.includes(topic)), `a vector covers ${topic}`);
});

test("running every vector twice gives the same transcript (no hidden state, no randomness)", async () => {
  assert.deepEqual(await runAll(), await runAll());
});
