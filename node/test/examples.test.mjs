// Tests for the Node.js example kit.   node --test test/
//
// They run entirely offline (a fake fetch stands in for Eleven Pay) and check the behaviours the
// integration depends on: required Idempotency-Key reuse, whole-tenge validation, safe retries and
// polling, verified webhooks, replay protection, and no duplicate fulfilment.

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

import { payOrder } from "../create-invoice-example.mjs";
import {
  ApiError,
  ElevenPayClient,
  InputError,
  RateLimited,
  ResponseFormatError,
  TransportError,
  formatTengeAmount,
  payerStep,
  stripPhoneFormatting,
  validateIdempotencyKey,
  validateOrderId,
  validatePhone,
} from "../elevenpay-client.mjs";
import { ALREADY_PAID, DUPLICATE, FULFILLED, NEEDS_REVIEW, OrderStore } from "../order-store.mjs";
import { sign } from "../send-test-webhook.mjs";
import { createReceiver, handleDelivery } from "../webhook-receiver.mjs";
import { verifySignature } from "../webhook-verify.mjs";

const VECTORS = JSON.parse(readFileSync(new URL("../../test-vectors/webhook-vectors.json", import.meta.url), "utf8"));
const REFERENCE = `ep1_${"a".repeat(26)}`;
const BASE = "https://pay.eleven.kz/api";
const KEY = "ep_live_KEYID_SECRET"; // a placeholder, not a credential

const invoiceBody = (overrides = {}) => ({
  reference: REFERENCE,
  merchant_order_id: "SHOP-1",
  status: "pending",
  amount: "1500.00",
  currency: "KZT",
  environment: "live",
  created_at: "2026-11-02T10:00:00Z",
  invoice_state: "queued",
  payer_action: null,
  settled: false,
  ...overrides,
});
const reply = (status, body, headers = {}) =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json", ...headers } });
const errorReply = (status, code, headers = {}) => reply(status, { error: { code, message: "m" } }, headers);

/** A scripted fetch: returns the next item, or throws it when it is an Error. */
function scripted(...script) {
  const calls = [];
  const fetchImpl = async (url, init) => {
    calls.push({ url, ...init });
    const next = script.shift();
    if (next instanceof Error) throw next;
    return next;
  };
  return { fetchImpl, calls };
}

function clientWith(transport, sleeps = []) {
  return new ElevenPayClient(BASE, KEY, {
    fetchImpl: transport.fetchImpl,
    sleep: async (ms) => void sleeps.push(ms),
    random: () => 0.5,
  });
}

const CREATE = { merchantOrderId: "SHOP-1", amount: 1500, customerPhone: "7700123456", idempotencyKey: "11111111-2222-3333-4444-555555555555" };

// ------------------------------------------------------------------------------ validation

test("whole tenge is formatted with two decimals", () => {
  for (const value of [1500, 1500n, "1500", "1500.00", "1500.0"]) assert.equal(formatTengeAmount(value), "1500.00");
});

test("fractions, zero, negatives and junk are refused, not rounded", () => {
  for (const value of ["100.50", "0.01", 0, "0", -5, "-5", "1e3", " 15", "", "abc", 100.5, Number.NaN, null, {}]) {
    assert.throws(() => formatTengeAmount(value), InputError, String(value));
  }
  assert.throws(() => formatTengeAmount(10n ** 17n), InputError); // 18 digits
});

test("phone is cleaned of presentation only and never guessed", () => {
  assert.equal(stripPhoneFormatting("+7 (700) 123-45-67"), "77001234567");
  assert.equal(stripPhoneFormatting("8 700 123 45 67"), "87001234567"); // not "fixed"
  for (const bad of ["abc", "12345", "7".repeat(16), "", "+7700123456a"]) {
    assert.throws(() => validatePhone(stripPhoneFormatting(bad)), InputError, bad);
  }
});

test("order id and idempotency key shapes", () => {
  validateOrderId("SHOP-10432_a.b:c");
  for (const bad of ["", "has space", "x".repeat(101), "é"]) assert.throws(() => validateOrderId(bad), InputError);
  validateIdempotencyKey("a".repeat(255));
  for (const bad of ["", "has space", "a".repeat(256), "tab\tkey"]) assert.throws(() => validateIdempotencyKey(bad), InputError);
});

// ------------------------------------------------------------------------------ create

test("the request is exactly the documented contract", async () => {
  const transport = scripted(reply(201, invoiceBody(), { "Idempotency-Replayed": "false" }));
  const invoice = await clientWith(transport).createInvoice(CREATE);
  const [call] = transport.calls;
  assert.equal(call.method, "POST");
  assert.equal(call.url, `${BASE}/v1/cashier/invoices`);
  assert.equal(call.headers.Authorization, `Bearer ${KEY}`);
  assert.equal(call.headers["Idempotency-Key"], CREATE.idempotencyKey);
  assert.equal(call.headers["Content-Type"], "application/json");
  assert.deepEqual(JSON.parse(call.body), { amount: "1500.00", currency: "KZT", merchant_order_id: "SHOP-1", customer_phone: "7700123456" });
  assert.equal(call.redirect, "error");
  assert.equal(invoice.reference, REFERENCE);
  assert.equal(invoice.replayed, false);
});

test("an input error sends nothing", async () => {
  const transport = scripted();
  await assert.rejects(clientWith(transport).createInvoice({ ...CREATE, amount: "100.50" }), InputError);
  assert.equal(transport.calls.length, 0);
});

test("a replay is reported and is the same payment", async () => {
  const transport = scripted(reply(200, invoiceBody(), { "Idempotency-Replayed": "true" }));
  assert.equal((await clientWith(transport).createInvoice(CREATE)).replayed, true);
});

test("retries use the same key and honour Retry-After", async () => {
  const sleeps = [];
  const transport = scripted(errorReply(503, "service_unavailable", { "Retry-After": "7" }), new Error("timeout"), reply(201, invoiceBody()));
  const invoice = await clientWith(transport, sleeps).createInvoice(CREATE);
  assert.equal(invoice.reference, REFERENCE);
  assert.equal(transport.calls.length, 3);
  assert.deepEqual(new Set(transport.calls.map((c) => c.headers["Idempotency-Key"])), new Set([CREATE.idempotencyKey]));
  assert.ok(sleeps[0] >= 7000, `Retry-After lengthens the wait (${sleeps[0]})`);
});

test("an ambiguous transport failure is surfaced, never papered over", async () => {
  const transport = scripted(new Error("t"), new Error("t"), new Error("t"));
  await assert.rejects(clientWith(transport).createInvoice({ ...CREATE, maxAttempts: 3 }), TransportError);
  assert.equal(new Set(transport.calls.map((c) => c.headers["Idempotency-Key"])).size, 1);
});

test("definite refusals are never retried", async () => {
  for (const [status, code] of [[401, "invalid_api_key"], [403, "forbidden"], [409, "idempotency_conflict"], [409, "cashier_order_not_unique"], [409, "cashier_live_disabled"], [422, "amount_not_whole_tenge"]]) {
    const transport = scripted(errorReply(status, code));
    await assert.rejects(clientWith(transport).createInvoice(CREATE), (error) => error instanceof ApiError && error.status === status && error.code === code);
    assert.equal(transport.calls.length, 1, code);
  }
});

test("a FastAPI validation body is not mistaken for the error envelope", async () => {
  const transport = scripted(reply(422, { detail: [{ type: "string_pattern_mismatch", loc: ["body", "x"] }] }));
  await assert.rejects(clientWith(transport).createInvoice(CREATE), (error) => error.code === "validation_error");
});

test("the key never appears in toString, JSON or errors", async () => {
  const client = clientWith(scripted(errorReply(401, "invalid_api_key")));
  assert.ok(!String(client).includes(KEY));
  assert.ok(!JSON.stringify(client).includes(KEY));
  await assert.rejects(client.createInvoice(CREATE), (error) => !String(error.message).includes(KEY));
});

test("plain http and empty keys are refused", () => {
  assert.throws(() => new ElevenPayClient("http://pay.eleven.kz/api", KEY), InputError);
  assert.throws(() => new ElevenPayClient(BASE, ""), InputError);
});

// ------------------------------------------------------------------------------ payer step

test("what to show in each state, failing closed", () => {
  const step = (overrides) => payerStep(invoiceBody(overrides));
  assert.equal(step({}), "sending_request");
  assert.equal(step({ invoice_state: "sending" }), "sending_request");
  assert.equal(step({ invoice_state: "sent", payer_action: "approve_in_kaspi_app" }), "approve_in_kaspi");
  assert.equal(step({ invoice_state: "not_sent" }), "not_sent");
  assert.equal(step({ invoice_state: "unknown" }), "unconfirmed");
  assert.equal(step({ status: "succeeded", invoice_state: "sent" }), "paid");
  assert.equal(step({ invoice_state: "something_new" }), "unconfirmed");
  assert.equal(step({ invoice_state: "sent", payer_action: null }), "unconfirmed");
});

// ------------------------------------------------------------------------------ polling

const poll = (transport, options = {}, sleeps = []) => {
  let tick = 0;
  return clientWith(transport, sleeps).waitForPayment(REFERENCE, { now: () => (tick += 1000), ...options });
};
const sent = () => reply(200, invoiceBody({ invoice_state: "sent", payer_action: "approve_in_kaspi_app" }));

test("polling returns paid when the payment succeeds", async () => {
  const { invoice, outcome } = await poll(scripted(sent(), reply(200, invoiceBody({ status: "succeeded", invoice_state: "sent", settled: true }))));
  assert.deepEqual([outcome, invoice.status], ["paid", "succeeded"]);
});

test("polling stops on states that will not change by waiting", async () => {
  assert.equal((await poll(scripted(reply(200, invoiceBody({ invoice_state: "not_sent" }))))).outcome, "not_sent");
  assert.equal((await poll(scripted(reply(200, invoiceBody({ invoice_state: "unknown" }))))).outcome, "unconfirmed");
});

test("a timeout means not paid YET, not failed", async () => {
  const transport = scripted(...Array.from({ length: 50 }, sent));
  const { invoice, outcome } = await poll(transport, { deadlineMs: 20000 });
  assert.equal(outcome, "timeout");
  assert.equal(invoice.status, "pending");
});

test("transient errors are tolerated, a wrong reference is not", async () => {
  const transport = scripted(errorReply(503, "service_unavailable"), new Error("t"), reply(200, invoiceBody({ status: "succeeded" })));
  assert.equal((await poll(transport)).outcome, "paid");
  await assert.rejects(poll(scripted(errorReply(404, "invoice_not_found"))), (error) => error.status === 404);
});

test("polling gives up after too many consecutive errors", async () => {
  await assert.rejects(poll(scripted(...Array.from({ length: 20 }, () => new Error("t"))), { maxConsecutiveErrors: 3 }), /too many consecutive errors/);
});

test("a rate limit lengthens the wait", async () => {
  const sleeps = [];
  await poll(scripted(errorReply(429, "rate_limited", { "Retry-After": "40" }), reply(200, invoiceBody({ status: "succeeded" }))), {}, sleeps);
  assert.ok(Math.max(...sleeps) >= 40000);
});

test("a malformed reference is refused before any request", async () => {
  const transport = scripted();
  await assert.rejects(clientWith(transport).getInvoice("../../etc/passwd"), InputError);
  assert.equal(transport.calls.length, 0);
});

// ------------------------------------------------------- malformed responses (finding P1)

const CANARY = "CANARY-9f3a-NOT-IN-ANY-MESSAGE";
const without = (...names) => {
  const body = invoiceBody();
  for (const name of names) delete body[name];
  return body;
};
const MALFORMED = [
  ["settled is the text false", JSON.stringify(invoiceBody({ settled: "false" }))],
  ["settled is the text true", JSON.stringify(invoiceBody({ settled: "true", status: "succeeded" }))],
  ["settled is a number", JSON.stringify(invoiceBody({ settled: 1 }))],
  ["settled is null", JSON.stringify(invoiceBody({ settled: null }))],
  ["settled is a canary text", JSON.stringify(invoiceBody({ settled: CANARY }))],
  ["settled is missing", JSON.stringify(without("settled"))],
  ["status is a list", JSON.stringify(invoiceBody({ status: ["succeeded"], settled: true }))],
  ["status is a number", JSON.stringify(invoiceBody({ status: 7 }))],
  ["status is null", JSON.stringify(invoiceBody({ status: null }))],
  ["status is a canary list", JSON.stringify(invoiceBody({ status: [CANARY] }))],
  ["amount is a number", JSON.stringify(invoiceBody({ amount: 1500 }))],
  ["amount has no decimals", JSON.stringify(invoiceBody({ amount: "1500" }))],
  ["amount has one decimal", JSON.stringify(invoiceBody({ amount: "1500.5" }))],
  ["amount is negative", JSON.stringify(invoiceBody({ amount: "-5.00" }))],
  ["amount is a canary text", JSON.stringify(invoiceBody({ amount: CANARY }))],
  ["reference is too short", JSON.stringify(invoiceBody({ reference: "ep1_short" }))],
  ["reference is a number", JSON.stringify(invoiceBody({ reference: 7 }))],
  ["reference has capitals", JSON.stringify(invoiceBody({ reference: `ep1_${"A".repeat(26)}` }))],
  ["merchant_order_id is a number", JSON.stringify(invoiceBody({ merchant_order_id: 7 }))],
  ["merchant_order_id is missing", JSON.stringify(without("merchant_order_id"))],
  ["payer_action is a number", JSON.stringify(invoiceBody({ payer_action: 7 }))],
  ["payer_action is a list", JSON.stringify(invoiceBody({ payer_action: [CANARY] }))],
  ["payer_action is missing", JSON.stringify(without("payer_action"))],
  ["currency is a list", JSON.stringify(invoiceBody({ currency: ["KZT"] }))],
  ["environment is null", JSON.stringify(invoiceBody({ environment: null }))],
  ["created_at is a number", JSON.stringify(invoiceBody({ created_at: 1790000000 }))],
  ["invoice_state is a list", JSON.stringify(invoiceBody({ invoice_state: ["sent"] }))],
  ["invoice_state is null", JSON.stringify(invoiceBody({ invoice_state: null }))],
  ["body is a list", "[]"],
  ["body is null", "null"],
  ["body is a string", '"text"'],
  ["body is a number", "123"],
  ["body is not json", "<html>gateway</html>"],
  ["body is empty", ""],
];
const rawReply = (status, text) => new Response(text, { status, headers: { "content-type": "application/json" } });
const isFormatError = (error) => error instanceof ResponseFormatError && !String(error.message).includes(CANARY);

test("a malformed read is refused and never applied", async () => {
  for (const [label, text] of MALFORMED) {
    await assert.rejects(clientWith(scripted(rawReply(200, text))).getInvoice(REFERENCE), isFormatError, label);
  }
});

test("a malformed create answer is refused without a retry or a new key", async () => {
  for (const [label, text] of MALFORMED) {
    for (const status of [200, 201]) {
      const transport = scripted(rawReply(status, text), reply(status, invoiceBody()));
      await assert.rejects(clientWith(transport).createInvoice(CREATE), isFormatError, `${label} (${status})`);
      // One request only: the caller decides to retry LATER with the SAME key.
      assert.equal(transport.calls.length, 1, label);
    }
  }
});

test("only 200/201 carry an invoice: other statuses keep their own error handling", async () => {
  await assert.rejects(clientWith(scripted(errorReply(409, "cashier_order_not_unique"))).createInvoice(CREATE), ApiError);
});

test("a different reference is not the invoice that was asked for", async () => {
  const other = `ep1_${"c".repeat(26)}`;
  const transport = scripted(reply(200, invoiceBody({ reference: other, status: "succeeded", settled: true })));
  await assert.rejects(clientWith(transport).getInvoice(REFERENCE), ResponseFormatError);
});

test("an unrecognized state is kept but never means paid or approve", async () => {
  const invoice = await clientWith(scripted(reply(200, invoiceBody({ invoice_state: "future_state", status: "future_status" })))).getInvoice(REFERENCE);
  assert.deepEqual([invoice.invoice_state, invoice.status, invoice.settled], ["future_state", "future_status", false]);
  assert.equal(payerStep(invoice), "unconfirmed");
});

test("the documented shapes are accepted with exact types", async () => {
  const client = clientWith(
    scripted(
      reply(200, invoiceBody({ invoice_state: "sent", payer_action: "approve_in_kaspi_app" })),
      reply(200, invoiceBody({ status: "succeeded", invoice_state: "sent", settled: true })),
    ),
  );
  assert.equal((await client.getInvoice(REFERENCE)).payer_action, "approve_in_kaspi_app");
  const done = await client.getInvoice(REFERENCE);
  assert.equal(done.settled, true);
  assert.equal(done.merchant_order_id, "SHOP-1");
});

test("polling does not swallow a malformed answer as a transient error", async () => {
  await assert.rejects(poll(scripted(reply(200, invoiceBody({ settled: "true", status: "succeeded" })))), ResponseFormatError);
});

// ------------------------------------------------------- 429 is a typed deferral (rate-limit policy)

const NOW = 1_790_000_000.5; // fractional on purpose: retryAt is rounded UP
const limited = (retryAfter, code = "payer_rate_limited") => errorReply(429, code, retryAfter === null ? {} : { "Retry-After": retryAfter });
function limitedClient(transport, sleeps = []) {
  return new ElevenPayClient(BASE, KEY, { fetchImpl: transport.fetchImpl, sleep: async (ms) => void sleeps.push(ms), random: () => 0.5, wallClock: () => NOW });
}
const keysOf = (transport) => new Set(transport.calls.map((c) => c.headers["Idempotency-Key"]));

test("a 429 is a deferral with the validated retry time and is not retried", async () => {
  const sleeps = [];
  const transport = scripted(limited("3600"), reply(201, invoiceBody()));
  await assert.rejects(limitedClient(transport, sleeps).createInvoice(CREATE), (error) => {
    assert.ok(error instanceof RateLimited && error instanceof ApiError); // existing `instanceof ApiError` handlers still catch it
    assert.deepEqual(
      [error.status, error.code, error.retryAfterSeconds, error.retryAt, error.retryAfterRejected, error.afterAmbiguousAttempt],
      [429, "payer_rate_limited", 3600, "2026-09-21T15:13:21Z", false, false],
    );
    return true;
  });
  assert.deepEqual([transport.calls.length, sleeps], [1, []]); // no wait, no retry
});

test("a later explicit retry reuses the same key and order", async () => {
  const transport = scripted(limited("60"), reply(201, invoiceBody()));
  const client = limitedClient(transport);
  await assert.rejects(client.createInvoice(CREATE), RateLimited);
  assert.equal((await client.createInvoice(CREATE)).merchant_order_id, "SHOP-1"); // the caller's explicit decision
  assert.deepEqual(keysOf(transport), new Set([CREATE.idempotencyKey]));
  assert.equal(transport.calls[0].body, transport.calls[1].body);
});

test("Retry-After is validated and a bad value is rejected, not guessed", async () => {
  for (const [raw, seconds] of [["0", 0], ["30", 30], [" 30 ", 30], ["31536000", 31536000]]) {
    await assert.rejects(limitedClient(scripted(limited(raw))).createInvoice(CREATE), (e) => e instanceof RateLimited && e.retryAfterSeconds === seconds && e.retryAfterRejected === false, raw);
  }
  const bad = ["abc", "-5", "1.5", "1e3", "+5", "0x10", "31536001", "9999999999", "Wed, 21 Oct 2026 07:28:00 GMT", "5 seconds", "5,5"];
  for (const raw of bad) {
    await assert.rejects(
      limitedClient(scripted(limited(raw))).createInvoice(CREATE),
      (e) => e instanceof RateLimited && e.retryAfterSeconds === null && e.retryAt === null && e.retryAfterRejected === true,
      JSON.stringify(raw),
    );
  }
  // an empty header value is unusable too
  await assert.rejects(limitedClient(scripted(limited(""))).createInvoice(CREATE), (e) => e.retryAfterSeconds === null && e.retryAfterRejected === true);
});

test("a 429 without Retry-After has no invented wait", async () => {
  await assert.rejects(limitedClient(scripted(limited(null, "rate_limited"))).createInvoice(CREATE), (e) => e instanceof RateLimited && e.code === "rate_limited" && e.retryAfterSeconds === null && e.retryAt === null && e.retryAfterRejected === false);
});

test("a Retry-After is never shortened and a long one stops the call", async () => {
  const sleeps = [];
  await limitedClient(scripted(errorReply(503, "service_unavailable", { "Retry-After": "7" }), reply(201, invoiceBody())), sleeps).createInvoice(CREATE);
  assert.deepEqual(sleeps, [7000]); // exactly the provider's period, not a capped or jittered one
  sleeps.length = 0;
  const transport = scripted(errorReply(503, "service_unavailable", { "Retry-After": "3600" }), reply(201, invoiceBody()));
  await assert.rejects(limitedClient(transport, sleeps).createInvoice(CREATE), (e) => e instanceof ApiError && !(e instanceof RateLimited) && e.retryAfterSeconds === 3600);
  assert.deepEqual([transport.calls.length, sleeps], [1, []]);
});

test("a 429 after an unanswered attempt is an unknown outcome, not a clean deferral", async () => {
  for (const first of [new Error("lost"), errorReply(503, "service_unavailable")]) {
    const transport = scripted(first, limited("3600"));
    await assert.rejects(limitedClient(transport).createInvoice(CREATE), (e) => e instanceof RateLimited && e.afterAmbiguousAttempt === true);
    assert.equal(transport.calls.length, 2);
    assert.deepEqual(keysOf(transport), new Set([CREATE.idempotencyKey]));
  }
});

test("polling waits a fitting Retry-After exactly and defers the rest", async () => {
  const pollWith = (transport, sleeps) => {
    let tick = 0;
    return limitedClient(transport, sleeps).waitForPayment(REFERENCE, { now: () => (tick += 1000) });
  };
  const sleeps = [];
  const { outcome } = await pollWith(scripted(limited("40", "rate_limited"), reply(200, invoiceBody({ status: "succeeded" }))), sleeps);
  assert.equal(outcome, "paid");
  assert.ok(Math.max(...sleeps) >= 40000);
  for (const raw of ["3600", "garbage"]) {
    const napped = [];
    const transport = scripted(limited(raw, "rate_limited"));
    await assert.rejects(pollWith(transport, napped), (e) => e instanceof RateLimited && e.retryAfterRejected === (raw === "garbage"));
    assert.deepEqual([transport.calls.length, napped], [1, []]); // no sleeping, no hammering
  }
});

test("error text is bounded and secret-free", async () => {
  const hostile = reply(409, { error: { code: "Bad Code!", message: `line\u0000\nbreak ${"x".repeat(500)}` } });
  await assert.rejects(limitedClient(scripted(hostile)).createInvoice(CREATE), (e) => {
    assert.equal(e.code, "unknown_error");
    assert.ok(!/[\u0000-\u001f\u007f]/.test(e.message));
    assert.ok(e.message.length <= "409 unknown_error: ".length + 200);
    for (const text of [e.message, String(limitedClient(scripted()))]) {
      assert.ok(!text.includes(KEY) && !text.includes(CREATE.customerPhone));
    }
    return true;
  });
});

// ------------------------------------------------------------------------------ webhooks

test("every vector generated by the production signing code", () => {
  assert.ok(VECTORS.cases.length >= 15);
  for (const c of VECTORS.cases) {
    const result = verifySignature(c.secret, c.signature_header, Buffer.from(c.body, "utf8"), { now: c.now, tolerance: VECTORS.tolerance_seconds });
    assert.deepEqual(result, c.expected, c.name);
  }
});

const fact = (overrides = {}) => ({ orderId: "SHOP-1", reference: REFERENCE, amount: "1500.00", currency: "KZT", ...overrides });
const newStore = () => {
  const store = new OrderStore();
  store.createOrder("SHOP-1", "1500.00");
  return store;
};

test("the idempotency key is chosen once and never changes", () => {
  const store = newStore();
  const first = store.idempotencyKeyFor("SHOP-1");
  assert.deepEqual(new Set(Array.from({ length: 5 }, () => store.idempotencyKeyFor("SHOP-1"))), new Set([first]));
});

test("one event delivered twice fulfils once", () => {
  const store = newStore();
  assert.equal(store.applyPayment(fact(), { eventId: "evt_1" }), FULFILLED);
  assert.equal(store.applyPayment(fact(), { eventId: "evt_1" }), DUPLICATE);
  assert.deepEqual(store.pendingFulfilments(), ["SHOP-1"]);
});

test("polling and webhook in either order fulfil once", () => {
  for (const order of [[null, "evt_1"], ["evt_1", null]]) {
    const store = newStore();
    const outcomes = order.map((eventId) => store.applyPayment(fact(), { eventId }));
    assert.deepEqual(outcomes, [FULFILLED, ALREADY_PAID]);
    assert.deepEqual(store.pendingFulfilments(), ["SHOP-1"]);
  }
});

test("mismatches go to review and never mark paid", () => {
  for (const [bad, reason] of [[fact({ amount: "1.00" }), "amount_or_currency_mismatch"], [fact({ currency: "USD" }), "amount_or_currency_mismatch"], [fact({ orderId: "NOPE" }), "unknown_order"]]) {
    const store = newStore();
    assert.equal(store.applyPayment(bad, { eventId: "evt_x" }), NEEDS_REVIEW);
    assert.deepEqual(store.reviewReasons(), [reason]);
    assert.equal(store.statusOf("SHOP-1"), "awaiting_payment");
    assert.deepEqual(store.pendingFulfilments(), []);
  }
});

const SECRET = "receiver-test-secret-public";
function delivery({ eventId = "evt_1", amount = "1500.00", order = "SHOP-1", t = 1_790_000_000, secret = SECRET } = {}) {
  const body = Buffer.from(
    JSON.stringify({
      created_at: "2026-11-02T10:05:00Z",
      data: { payment: { amount, created_at: "2026-11-02T10:00:00Z", currency: "KZT", merchant_order_id: order, reference: REFERENCE, status: "succeeded" } },
      id: eventId,
      schema_version: 1,
      type: "payment.succeeded",
    }),
  );
  return { headers: { "x-elevenpay-signature": `t=${t},v1=${sign(secret, t, body)}` }, body };
}

test("a genuine event is fulfilled once and redelivery is harmless", () => {
  const store = newStore();
  const { headers, body } = delivery();
  assert.deepEqual(handleDelivery(store, SECRET, headers, body, { now: 1_790_000_005 }), { status: 200, outcome: FULFILLED });
  assert.deepEqual(handleDelivery(store, SECRET, headers, body, { now: 1_790_000_005 }), { status: 200, outcome: DUPLICATE });
  assert.deepEqual(store.pendingFulfilments(), ["SHOP-1"]);
});

test("unauthentic requests change nothing", () => {
  const store = newStore();
  const forged = delivery({ secret: "not-the-secret" });
  assert.equal(handleDelivery(store, SECRET, forged.headers, forged.body, { now: 1_790_000_005 }).status, 401);
  assert.equal(handleDelivery(store, SECRET, {}, forged.body, { now: 1_790_000_005 }).status, 401);
  const good = delivery();
  const tampered = Buffer.from(good.body.toString().replace("1500.00", "1.00"));
  assert.equal(handleDelivery(store, SECRET, good.headers, tampered, { now: 1_790_000_005 }).status, 401);
  assert.deepEqual(store.pendingFulfilments(), []);
});

test("a captured delivery replayed later is rejected before the store", () => {
  const store = newStore();
  const { headers, body } = delivery();
  assert.deepEqual(handleDelivery(store, SECRET, headers, body, { now: 1_790_000_000 + 3600 }), { status: 401, outcome: "timestamp_out_of_tolerance" });
  assert.equal(store.statusOf("SHOP-1"), "awaiting_payment");
});

test("a retry with a fresh signature is accepted once", () => {
  const store = newStore();
  const first = delivery({ t: 1_790_000_000 });
  const retry = delivery({ t: 1_790_001_000 });
  assert.equal(handleDelivery(store, SECRET, first.headers, first.body, { now: 1_790_000_001 }).outcome, FULFILLED);
  assert.equal(handleDelivery(store, SECRET, retry.headers, retry.body, { now: 1_790_001_001 }).outcome, DUPLICATE);
});

test("unmatched orders and wrong amounts are acknowledged but never fulfilled", () => {
  for (const overrides of [{ order: "UNKNOWN" }, { amount: "1.00" }]) {
    const store = newStore();
    const { headers, body } = delivery(overrides);
    assert.deepEqual(handleDelivery(store, SECRET, headers, body, { now: 1_790_000_005 }), { status: 200, outcome: NEEDS_REVIEW });
    assert.deepEqual(store.pendingFulfilments(), []);
  }
});

test("other event types are ignored, not failed", () => {
  const body = Buffer.from(JSON.stringify({ id: "evt_r", type: "refund.succeeded", data: {} }));
  const headers = { "x-elevenpay-signature": `t=1790000000,v1=${sign(SECRET, 1_790_000_000, body)}` };
  assert.deepEqual(handleDelivery(newStore(), SECRET, headers, body, { now: 1_790_000_001 }), { status: 200, outcome: "ignored_event_type" });
});

test("our own failure asks Eleven Pay to retry", () => {
  const broken = { applyPayment() { throw new Error("database is down"); } };
  const { headers, body } = delivery();
  assert.deepEqual(handleDelivery(broken, SECRET, headers, body, { now: 1_790_000_005 }), { status: 500, outcome: "processing_error" });
});

test("the real HTTP receiver verifies the raw bytes end to end", async () => {
  const store = newStore();
  const server = createReceiver(store, SECRET, () => 1_790_000_005);
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  try {
    const url = `http://127.0.0.1:${server.address().port}/webhooks/eleven-pay`;
    const { headers, body } = delivery();
    const post = (h) => fetch(url, { method: "POST", body, headers: { "content-type": "application/json", ...h } });
    assert.equal((await post(headers)).status, 200);
    assert.equal((await post(headers)).status, 200); // duplicate, still 200
    assert.equal((await post({ "x-elevenpay-signature": "t=1790000005,v1=" + "0".repeat(64) })).status, 401);
    assert.deepEqual(store.pendingFulfilments(), ["SHOP-1"]);
    const missing = await fetch(url.replace("eleven-pay", "other"), { method: "POST", body });
    assert.equal(missing.status, 404);
  } finally {
    await new Promise((resolve) => server.close(resolve));
  }
});

// ------------------------------------------------------------------------------ end to end

test("payOrder persists one key and marks paid once", async () => {
  const store = newStore();
  const transport = scripted(
    reply(201, invoiceBody()),
    reply(200, invoiceBody({ invoice_state: "sent", payer_action: "approve_in_kaspi_app" })),
    reply(200, invoiceBody({ status: "succeeded", invoice_state: "sent", settled: true })),
  );
  assert.equal(await payOrder(clientWith(transport), store, "SHOP-1", "+7 700 123 45 67"), "paid");
  assert.equal(store.statusOf("SHOP-1"), "paid");
  assert.deepEqual(store.pendingFulfilments(), ["SHOP-1"]);
  assert.equal(JSON.parse(transport.calls[0].body).customer_phone, "77001234567");
});

test("a lost response is retried later with the SAME key", async () => {
  const store = newStore();
  const lost = scripted(...Array.from({ length: 4 }, () => new Error("t")));
  assert.equal(await payOrder(clientWith(lost), store, "SHOP-1", "7700123456"), "unconfirmed");
  const again = scripted(reply(200, invoiceBody({ invoice_state: "not_sent" }), { "Idempotency-Replayed": "true" }));
  await payOrder(clientWith(again), store, "SHOP-1", "7700123456");
  const keys = new Set([...lost.calls, ...again.calls].map((c) => c.headers["Idempotency-Key"]));
  assert.deepEqual(keys, new Set([store.idempotencyKeyFor("SHOP-1")]));
});
