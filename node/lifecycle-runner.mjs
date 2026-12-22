// Run the shared merchant lifecycle vectors against the Node.js `CheckoutService`.
//
//   node lifecycle-runner.mjs        # prints the full transcript as JSON (used by the parity test)
//
// The same vectors (../test-vectors/lifecycle-vectors.json) are run by the Python twin
// (../python/lifecycle_runner.py). Every `expect` in a vector must hold, and python/test_parity.py
// also requires the two transcripts to be IDENTICAL, so the two adapters cannot drift apart.
// Offline: a scripted fetch stands in for Eleven Pay; nothing is sent anywhere.

import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";

import { AdapterSettings, CheckoutService, OrderNotPayable } from "./checkout-service.mjs";
import { ApiError, ElevenPayClient } from "./elevenpay-client.mjs";
import { OrderStore } from "./order-store.mjs";
import { sign } from "./send-test-webhook.mjs";

export const VECTORS_URL = new URL("../test-vectors/lifecycle-vectors.json", import.meta.url);

export class VectorFailure extends Error {}

class Clock {
  constructor(now) {
    this.now = Number(now);
  }

  read() {
    return this.now;
  }
}

/** Eleven Pay, scripted per step. Records every request; refuses an unscripted one. */
class ScriptedFetch {
  constructor(reference) {
    this.reference = reference;
    this.queue = [];
    this.posts = [];
    this.orderDefault = "";
  }

  fetchImpl = async (url, init) => {
    if (init.method === "POST") {
      const sent = JSON.parse(init.body ?? "{}");
      this.posts.push({ order: sent.merchant_order_id, key: init.headers["Idempotency-Key"] ?? "" });
    }
    if (this.queue.length === 0) throw new VectorFailure(`unscripted ${init.method} ${url}`);
    const spec = this.queue.shift();
    if (spec.transport_error) throw new Error("scripted transport failure");
    let payload;
    if ("error" in spec) {
      payload = { error: { code: spec.error, message: spec.error } };
    } else {
      payload = {
        reference: this.reference,
        merchant_order_id: this.orderDefault,
        status: "pending",
        amount: "1500.00",
        currency: "KZT",
        environment: "live",
        created_at: "2026-11-02T10:00:00Z",
        invoice_state: "queued",
        payer_action: null,
        settled: false,
        ...(spec.invoice ?? {}),
      };
    }
    for (const field of spec.omit ?? []) delete payload[field];
    const headers = { "content-type": "application/json" };
    if ("replayed" in spec) headers["Idempotency-Replayed"] = spec.replayed ? "true" : "false";
    if ("retry_after" in spec) headers["Retry-After"] = spec.retry_after;
    return new Response("raw" in spec ? spec.raw : JSON.stringify(payload), { status: spec.status, headers });
  };
}

class Shop {
  constructor(name, constants, settings, clock) {
    const service = constants.services[name];
    this.name = name;
    this.reference = service.reference;
    this.secret = service.webhook_secret;
    this.fetch = new ScriptedFetch(this.reference);
    this.store = new OrderStore();
    this.client = new ElevenPayClient(constants.base_url, service.api_key, {
      fetchImpl: this.fetch.fetchImpl,
      sleep: async () => {},
      random: () => 0.5,
      wallClock: () => clock.read(),
    });
    this.settings = new AdapterSettings({
      baseUrl: constants.base_url,
      apiKey: service.api_key,
      webhookSecret: this.secret,
      orderTtlSeconds: settings.order_ttl_seconds,
      pollDeadlineMs: settings.poll_deadline_seconds * 1000,
      latePaymentPolicy: settings.late_payment_policy,
    });
    this.service = new CheckoutService(this.store, this.client, this.settings, { clock: () => clock.read() });
    this.orders = [];
  }
}

function errorName(error) {
  if (error instanceof ApiError) return `ApiError:${error.status}:${error.code}`;
  if (error instanceof OrderNotPayable) return `OrderNotPayable:${error.reason}`;
  return error.constructor.name;
}

function eventBody(order, event, amount, reference) {
  // Insertion order IS sorted key order, like Eleven Pay's compact JSON; the signature covers these bytes.
  return Buffer.from(
    JSON.stringify({
      created_at: "2026-11-02T10:05:00Z",
      data: {
        payment: {
          amount,
          created_at: "2026-11-02T10:00:00Z",
          currency: "KZT",
          merchant_order_id: order,
          reference,
          status: "succeeded",
        },
      },
      id: event,
      schema_version: 1,
      type: "payment.succeeded",
    }),
    "utf8",
  );
}

function snapshot(shop, order) {
  const posts = shop.fetch.posts.filter((p) => p.order === order);
  return {
    status: shop.store.statusOf(order),
    invoice_state: shop.store.invoiceStateOf(order),
    create_requests: posts.length,
    distinct_keys: new Set(posts.map((p) => p.key)).size,
  };
}

const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);

function checkAssert(fail, step, shop, order) {
  const actual = {
    status: shop.store.statusOf(order),
    fulfilments: shop.store.pendingFulfilments(),
    review: shop.store.reviewReasons(),
    invoice_state: shop.store.invoiceStateOf(order),
    reference: shop.store.referenceOf(order),
    create_requests: snapshot(shop, order).create_requests,
    distinct_keys: snapshot(shop, order).distinct_keys,
  };
  const checked = {};
  for (const key of Object.keys(actual)) {
    if (key in step) {
      if (!same(actual[key], step[key])) throw fail(`expected ${key}=${JSON.stringify(step[key])}, got ${JSON.stringify(actual[key])}`);
      checked[key] = actual[key];
    }
  }
  return { checked };
}

function deliverWebhook(step, shops, shop, clock, labelled) {
  let eventId;
  let body;
  if ("replay" in step) {
    ({ eventId, body } = labelled.get(step.replay));
  } else {
    eventId = step.event;
    body = eventBody(step.order, step.event, step.amount ?? "1500.00", step.reference ?? shop.reference);
    if ("label" in step) labelled.set(step.label, { eventId, body });
  }
  const signer = shops[step.signed_by ?? shop.name];
  const now = Math.floor(clock.read());
  const mode = step.sign;
  const stamp = mode === "stale" ? now - 3600 : now;
  const secret = mode === "wrong_secret" ? "not-the-secret" : signer.secret;
  const headers = {};
  if (mode !== "missing") headers["X-ElevenPay-Signature"] = `t=${stamp},v1=${sign(secret, stamp, body)}`;
  const delivered = mode === "tampered" ? Buffer.from(body.toString("utf8").replace('"amount":"1500.00"', '"amount":"1.00"'), "utf8") : body;
  const { status, outcome } = shop.service.handleWebhook(headers, delivered);
  return { status, outcome };
}

export async function runScenario(scenario, constants) {
  const settings = { ...constants.default_settings, ...(scenario.settings ?? {}) };
  const clock = new Clock(constants.t0);
  const shops = Object.fromEntries(Object.keys(constants.services).map((name) => [name, new Shop(name, constants, settings, clock)]));
  const refs = { ref_a: shops.a.reference, ref_b: shops.b.reference };
  const symbolic = (reference) => Object.entries(refs).find(([, value]) => value === reference)?.[0] ?? reference;
  const labelled = new Map();
  const transcript = [];

  for (const [index, step] of scenario.steps.entries()) {
    const fail = (why) => new VectorFailure(`${scenario.name} step ${index} (${step.do}): ${why}`);
    const kind = step.do;
    const shop = shops[step.service ?? "a"];
    const order = step.order ?? "";
    shop.fetch.orderDefault = order;
    shop.fetch.queue = [...(step.responses ?? [])];
    if (order && kind === "place_order" && !shop.orders.includes(order)) shop.orders.push(order);
    let result = {};
    let error = null;
    let retryAt = null;
    try {
      if (kind === "place_order") {
        result = { amount: shop.service.placeOrder(order, step.amount) };
      } else if (kind === "start_payment") {
        const started = await shop.service.startPayment(order, step.phone);
        result = { payer_step: started.payerStep, replayed: started.replayed, reference: symbolic(started.reference) };
      } else if (kind === "refresh") {
        const got = await shop.service.refreshPayment(order);
        result = { outcome: got.outcome, payer_step: got.payerStep };
      } else if (kind === "await") {
        const deadline = step.poll_deadline_seconds ?? settings.poll_deadline_seconds;
        const got = await shop.service.awaitPayment(order, { deadlineMs: deadline * 1000 });
        result = { outcome: got.outcome, payer_step: got.payerStep };
      } else if (kind === "read_foreign") {
        await shop.client.getInvoice(refs[step.reference]);
      } else if (kind === "webhook") {
        result = deliverWebhook(step, shops, shop, clock, labelled);
      } else if (kind === "advance") {
        clock.now += step.seconds;
      } else if (kind === "expire") {
        result = { expired: shop.service.expireStaleOrders() };
      } else if (kind === "assert") {
        result = checkAssert(fail, step, shop, order);
      } else {
        throw fail("unknown step kind");
      }
    } catch (caught) {
      if (caught instanceof VectorFailure) throw caught;
      error = errorName(caught);
      retryAt = caught.retryAt ?? caught.retryNotBefore ?? null;
    }
    if (shop.fetch.queue.length > 0) throw fail(`${shop.fetch.queue.length} scripted answers were never used`);
    if (step.expect_error !== undefined) {
      if (error !== step.expect_error) throw fail(`expected error ${step.expect_error}, got ${error}`);
      result = retryAt === null ? { error } : { error, retry_at: retryAt };
    } else if (error !== null) {
      throw fail(`unexpected error ${error}`);
    }
    if (kind === "expire") {
      if (!same(result.expired, step.expect)) throw fail(`expected expired ${JSON.stringify(step.expect)}, got ${JSON.stringify(result.expired)}`);
    } else {
      for (const [key, wanted] of Object.entries(step.expect ?? {})) {
        if (!same(result[key], wanted)) throw fail(`expected ${key}=${JSON.stringify(wanted)}, got ${JSON.stringify(result[key])}`);
      }
    }
    transcript.push({ step: index, do: kind, result });
  }

  const final = {};
  for (const [name, shop] of Object.entries(shops)) {
    final[name] = {};
    for (const order of [...shop.orders].sort()) final[name][order] = snapshot(shop, order);
  }
  return { name: scenario.name, steps: transcript, final };
}

export function loadVectors() {
  return JSON.parse(readFileSync(VECTORS_URL, "utf8"));
}

export async function runAll() {
  const vectors = loadVectors();
  for (const service of Object.values(vectors.constants.services)) {
    if (!service.reference.startsWith("ep1_") || service.reference.length !== 30) {
      throw new VectorFailure("a vector reference is not shaped like an Eleven Pay reference");
    }
  }
  const out = [];
  for (const scenario of vectors.scenarios) out.push(await runScenario(scenario, vectors.constants));
  return out;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  console.log(JSON.stringify(await runAll()));
}
