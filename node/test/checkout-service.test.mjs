// Tests for the reusable Node.js checkout adapter.   node --test test/
//
// Offline (a scripted fetch stands in for Eleven Pay). The behaviours shared with the Python adapter
// are pinned by the shared lifecycle vectors (lifecycle.test.mjs); this file covers what is specific
// to the Node API: settings, secrets that never leak, the store's expiry rules and the real HTTP
// receiver's late-payment policy.

import assert from "node:assert/strict";
import { test } from "node:test";

import { AdapterSettings, CheckoutService, OrderNotPayable, SettingsError, StartUncertain, buildService } from "../checkout-service.mjs";
import { ElevenPayClient, InputError, TransportError } from "../elevenpay-client.mjs";
import { ALREADY_PAID, DUPLICATE, EXPIRED, FULFILLED, LATE_PAYMENT, OrderStore } from "../order-store.mjs";
import { buildEvent, post } from "../send-test-webhook.mjs";
import { createReceiver } from "../webhook-receiver.mjs";

const BASE = "https://pay.eleven.kz/api";
const KEY = "ep_live_KEYID_SECRET"; // a placeholder, not a credential
const SECRET = "node-adapter-test-secret-public";
const REFERENCE = `ep1_${"a".repeat(26)}`;
const ENV = { ELEVENPAY_BASE_URL: BASE, ELEVENPAY_API_KEY: KEY, ELEVENPAY_WEBHOOK_SECRET: SECRET };
const T0 = 1_790_000_000;

const invoice = (overrides = {}) => ({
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
const reply = (status, body, headers = {}) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json", ...headers } });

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

function serviceWith(transport, { store = new OrderStore(), clock = { now: T0 }, ...settings } = {}) {
  const config = new AdapterSettings({ baseUrl: BASE, apiKey: KEY, webhookSecret: SECRET, ...settings });
  const client = new ElevenPayClient(BASE, KEY, { fetchImpl: transport.fetchImpl, sleep: async () => {}, random: () => 0.5 });
  return { service: new CheckoutService(store, client, config, { clock: () => clock.now }), store, clock };
}

// ------------------------------------------------------------------------------ settings

test("settings come from the environment, with safe defaults and overrides", () => {
  const defaults = AdapterSettings.fromEnv(ENV);
  assert.deepEqual([defaults.baseUrl, defaults.orderTtlSeconds, defaults.pollDeadlineMs, defaults.latePaymentPolicy], [BASE, 1800, 600000, "review"]);
  const custom = AdapterSettings.fromEnv({ ...ENV, ELEVENPAY_ORDER_TTL_SECONDS: "900", ELEVENPAY_POLL_DEADLINE_SECONDS: "30", ELEVENPAY_LATE_PAYMENT_POLICY: "fulfil" });
  assert.deepEqual([custom.orderTtlSeconds, custom.pollDeadlineMs, custom.latePaymentPolicy], [900, 30000, "fulfil"]);
});

test("there is no default host and no default credential", () => {
  for (const missing of Object.keys(ENV)) {
    const env = { ...ENV };
    delete env[missing];
    assert.throws(() => AdapterSettings.fromEnv(env), SettingsError, missing);
  }
});

test("bad settings are refused before anything is sent", () => {
  for (const bad of [
    { ELEVENPAY_BASE_URL: "http://shop.example/api" },
    { ELEVENPAY_ORDER_TTL_SECONDS: "5" },
    { ELEVENPAY_ORDER_TTL_SECONDS: "soon" },
    { ELEVENPAY_POLL_DEADLINE_SECONDS: "0" },
    { ELEVENPAY_LATE_PAYMENT_POLICY: "ignore" },
  ]) {
    assert.throws(() => AdapterSettings.fromEnv({ ...ENV, ...bad }), SettingsError, JSON.stringify(bad));
  }
});

test("secrets never reach a log line, a JSON dump or an inspected object", async () => {
  const settings = AdapterSettings.fromEnv(ENV);
  for (const text of [String(settings), JSON.stringify(settings), JSON.stringify({ ...settings })]) {
    assert.ok(!text.includes(KEY) && !text.includes(SECRET), text);
  }
  assert.match(String(settings), /<redacted>/);
  const { inspect } = await import("node:util");
  assert.ok(!inspect(settings).includes(SECRET));
  assert.throws(() => {
    settings.baseUrl = "https://elsewhere.example"; // settings are frozen
  }, TypeError);
});

test("buildService wires the client from the base URL in the environment", () => {
  assert.ok(buildService(ENV, { store: new OrderStore() }) instanceof CheckoutService);
});

// ------------------------------------------------------------------------------ the service

test("the amount and deadline are yours, the phone is cleaned, and the key is the order's", async () => {
  const transport = scripted(reply(201, invoice()));
  const { service, store } = serviceWith(transport);
  assert.equal(service.placeOrder("SHOP-1", 1500), "1500.00");
  const started = await service.startPayment("SHOP-1", "+7 700 123 45 67");
  assert.deepEqual([started.payerStep, started.replayed, started.reference], ["sending_request", false, REFERENCE]);
  const sent = JSON.parse(transport.calls[0].body);
  assert.deepEqual([sent.amount, sent.customer_phone], ["1500.00", "77001234567"]);
  assert.equal(transport.calls[0].headers["Idempotency-Key"], store.idempotencyKeyFor("SHOP-1"));
});

test("a fractional amount or another currency is refused and nothing is recorded", () => {
  const { service, store } = serviceWith(scripted());
  assert.throws(() => service.placeOrder("SHOP-1", "1500.50"), InputError);
  assert.throws(() => service.placeOrder("SHOP-1", 1500, "USD"), InputError);
  assert.equal(store.statusOf("SHOP-1"), null);
});

test("no answer is uncertain, and a later retry reuses the same key", async () => {
  const lost = scripted(...Array.from({ length: 4 }, () => new Error("timeout")));
  const { service, store } = serviceWith(lost);
  service.placeOrder("SHOP-1", 1500);
  await assert.rejects(service.startPayment("SHOP-1", "7700123456"), StartUncertain);
  assert.equal(store.invoiceStateOf("SHOP-1"), "unknown");
  assert.equal(store.statusOf("SHOP-1"), "awaiting_payment");
  const later = scripted(reply(200, invoice(), { "Idempotency-Replayed": "true" }));
  const second = new CheckoutService(
    store,
    new ElevenPayClient(BASE, KEY, { fetchImpl: later.fetchImpl, sleep: async () => {} }),
    new AdapterSettings({ baseUrl: BASE, apiKey: KEY, webhookSecret: SECRET }),
    { clock: () => T0 },
  );
  assert.equal((await second.startPayment("SHOP-1", "7700123456")).replayed, true);
  const keys = new Set([...lost.calls, ...later.calls].map((call) => call.headers["Idempotency-Key"]));
  assert.deepEqual([...keys], [store.idempotencyKeyFor("SHOP-1")]);
});

test("an unknown, paid or expired order cannot start", async () => {
  const { service, clock } = serviceWith(scripted());
  await assert.rejects(service.startPayment("NOPE", "7700123456"), (error) => error instanceof OrderNotPayable && error.reason === "unknown_order");
  service.placeOrder("SHOP-1", 1500);
  clock.now = T0 + 1800; // the deadline itself counts as expired
  await assert.rejects(service.startPayment("SHOP-1", "7700123456"), (error) => error instanceof OrderNotPayable && error.reason === "expired");
});

// ------------------------------------------------------------------------------ the store

test("only unpaid orders past the deadline expire, once", () => {
  const store = new OrderStore();
  store.createOrder("OLD", "1500.00", "KZT", { expiresAt: T0 + 100 });
  store.createOrder("PAID", "1500.00", "KZT", { expiresAt: T0 + 100 });
  store.createOrder("FOREVER", "1500.00");
  store.applyPayment({ orderId: "PAID", reference: `ep1_${"b".repeat(26)}`, amount: "1500.00", currency: "KZT" });
  assert.deepEqual(store.expireDue(T0 + 99), []);
  assert.deepEqual(store.expireDue(T0 + 100), ["OLD"]);
  assert.deepEqual(store.expireDue(T0 + 10_000), []);
  assert.deepEqual([store.statusOf("OLD"), store.statusOf("PAID"), store.statusOf("FOREVER")], [EXPIRED, "paid", "awaiting_payment"]);
});

test("a late payment is recorded by default and fulfilled only when the policy says so", () => {
  const fact = { orderId: "SHOP-1", reference: REFERENCE, amount: "1500.00", currency: "KZT" };
  for (const [honour, outcome, status] of [[false, LATE_PAYMENT, EXPIRED], [true, FULFILLED, "paid"]]) {
    const store = new OrderStore();
    store.createOrder("SHOP-1", "1500.00", "KZT", { expiresAt: T0 });
    store.expireDue(T0);
    assert.equal(store.applyPayment(fact, { eventId: "evt_1", honourLatePayment: honour }), outcome);
    assert.equal(store.applyPayment(fact, { eventId: "evt_1", honourLatePayment: honour }), DUPLICATE);
    assert.equal(store.statusOf("SHOP-1"), status);
    assert.deepEqual(store.pendingFulfilments(), honour ? ["SHOP-1"] : []);
    assert.deepEqual(store.reviewReasons(), honour ? [] : ["late_payment_after_expiry"]);
  }
  const store = new OrderStore();
  store.createOrder("SHOP-1", "1500.00");
  assert.equal(store.applyPayment(fact), FULFILLED);
  assert.equal(store.applyPayment(fact), ALREADY_PAID);
});

// ------------------------------------------------------------------------------ the real receiver

test("the real HTTP receiver applies the late-payment policy it is given", async () => {
  for (const [honour, status] of [[false, "expired"], [true, "paid"]]) {
    const store = new OrderStore();
    store.createOrder("SHOP-1", "1500.00", "KZT", { expiresAt: 1 });
    store.expireDue(2);
    const server = createReceiver(store, SECRET, undefined, { honourLatePayment: honour });
    await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
    try {
      const url = `http://127.0.0.1:${server.address().port}/webhooks/eleven-pay`;
      assert.equal(await post(url, SECRET, buildEvent("SHOP-1", "1500.00", REFERENCE)), 200);
      assert.equal(await post(url, "not-the-secret", buildEvent("SHOP-1", "1500.00", REFERENCE)), 401);
    } finally {
      await new Promise((resolve) => server.close(resolve));
    }
    assert.equal(store.statusOf("SHOP-1"), status);
  }
});

test("a transport failure type is exported for callers that retry", () => {
  assert.ok(new TransportError("x") instanceof Error);
});

test("a store survives a JSON round trip with its keys, references, events and review queue", () => {
  const store = new OrderStore();
  store.createOrder("SHOP-1", "1500.00", "KZT", { expiresAt: T0 + 100 });
  store.createOrder("SHOP-2", "1500.00", "KZT", { expiresAt: T0 });
  const key = store.idempotencyKeyFor("SHOP-1");
  store.attachReference("SHOP-1", REFERENCE);
  store.noteInvoiceState("SHOP-1", "sent");
  store.expireDue(T0);
  const fact = { orderId: "SHOP-1", reference: REFERENCE, amount: "1500.00", currency: "KZT" };
  assert.equal(store.applyPayment(fact, { eventId: "evt_1" }), FULFILLED);
  store.applyPayment({ ...fact, orderId: "SHOP-2" }, { eventId: "evt_2" });
  const copy = OrderStore.fromState(JSON.parse(JSON.stringify(store.exportState())));
  assert.equal(copy.idempotencyKeyFor("SHOP-1"), key);
  assert.deepEqual([copy.statusOf("SHOP-1"), copy.statusOf("SHOP-2"), copy.referenceOf("SHOP-1"), copy.invoiceStateOf("SHOP-1")], ["paid", EXPIRED, REFERENCE, "sent"]);
  assert.deepEqual(copy.pendingFulfilments(), ["SHOP-1"]);
  assert.deepEqual(copy.reviewReasons(), store.reviewReasons());
  assert.equal(copy.applyPayment(fact, { eventId: "evt_1" }), DUPLICATE); // event ids survive
});
