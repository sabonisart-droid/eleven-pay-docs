// The offline demonstration is a test too, so it cannot rot.   node --test test/

import assert from "node:assert/strict";
import { test } from "node:test";

import { runDemo } from "../offline-demo.mjs";

test("the demo ends in the documented state", async () => {
  const lines = [];
  const facts = await runDemo((line) => lines.push(line));
  assert.equal(facts.unpaid_status, "awaiting_payment");
  assert.equal(facts.replayed, true);
  assert.equal(facts.creates_after_double_click, 1);
  assert.equal(facts.paid_status, "paid");
  assert.deepEqual(facts.fulfilments, ["EDU-1001"]);
  assert.deepEqual(facts.duplicate, { status: 200, outcome: "duplicate" });
  assert.equal(facts.forged.status, 401);
  assert.deepEqual(facts.fulfilments_after_replays, ["EDU-1001"]);
  assert.equal(facts.recovered_replayed, true);
  assert.equal(facts.creates_after_loss, 2); // EDU-1001 and EDU-1002, never more
  assert.equal(facts.ambiguous.outcome, "unconfirmed");
  assert.equal(facts.ambiguous_replayed, true);
  assert.equal(facts.creates_after_ambiguity, 3); // the ambiguous order was created once, not re-dispatched
  assert.equal(facts.late_status, "expired");
  assert.deepEqual(facts.late_review, ["late_payment_after_expiry"]);
  assert.ok(lines.some((line) => line.includes("nothing here proves Kaspi")));
});
