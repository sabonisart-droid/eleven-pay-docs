// A local demonstration of the whole merchant flow, with MOCK services only (Node.js).
//
//   node offline-demo.mjs
//
// It starts, on 127.0.0.1 and ephemeral ports:
//  * MockElevenPay - a stand-in for the Eleven Pay Merchant API (POST /v1/cashier/invoices,
//    GET /v1/cashier/invoices/{reference}, idempotent creates) that signs and POSTs a
//    `payment.succeeded` webhook exactly as Eleven Pay does. It is a TEACHING MOCK, not Eleven Pay,
//    and there is no Kaspi anywhere in this program;
//  * the merchant's own webhook receiver - the kit's real `createReceiver`;
// and drives them with the kit's real client, order store and `CheckoutService`. No network beyond
// loopback, no credential, no file written (the order store is in memory).
//
// What it shows, in order: order -> invoice -> payer pays -> verified webhook -> order PAID; a
// double click and a duplicate webhook that change nothing; a forged webhook that is rejected; a lost
// response recovered with the same Idempotency-Key; an ambiguous outcome that is never re-dispatched
// with a new key; and an order that expired locally before the payer paid (a late payment that is
// recorded, not lost).
//
// This proves how the merchant side behaves against the published contract. It does NOT prove that
// Kaspi, Eleven Pay's live Cashier route or any real payment works.

import { randomBytes } from "node:crypto";
import { createServer } from "node:http";
import { pathToFileURL } from "node:url";

import { AdapterSettings, CheckoutService } from "./checkout-service.mjs";
import { ElevenPayClient } from "./elevenpay-client.mjs";
import { OrderStore } from "./order-store.mjs";
import { buildEvent, post, sign } from "./send-test-webhook.mjs";
import { WEBHOOK_PATH, createReceiver } from "./webhook-receiver.mjs";

export const DEMO_KEY = "ep_live_DEMO_ONLY_NOT_A_CREDENTIAL";
export const DEMO_SECRET = "demo-only-webhook-secret";
const ALPHABET = "abcdefghijklmnopqrstuvwxyz234567";

const reply = (response, status, body, extra = {}) => {
  const text = JSON.stringify(body);
  response.writeHead(status, { "Content-Type": "application/json", "Content-Length": Buffer.byteLength(text), ...extra });
  response.end(text);
};
const apiError = (response, status, code) => reply(response, status, { error: { code, message: code } });

/** The smallest faithful stand-in for the Merchant API contract (see the OpenAPI file). */
export class MockElevenPay {
  constructor(webhookUrl, now = () => Math.floor(Date.now() / 1000)) {
    this.webhookUrl = webhookUrl;
    this.now = now;
    this.invoices = new Map();
    this.byKey = new Map();
    this.byOrder = new Map();
    this.creates = 0;
  }

  handle(request, response, body) {
    if (request.headers.authorization !== `Bearer ${DEMO_KEY}`) return apiError(response, 401, "invalid_api_key");
    if (request.method === "POST" && request.url === "/v1/cashier/invoices") return this.#create(request, response, body);
    const match = /^\/v1\/cashier\/invoices\/(ep1_[a-z2-7]{26})$/.exec(request.url ?? "");
    if (request.method === "GET" && match) {
      const invoice = this.invoices.get(match[1]);
      return invoice ? reply(response, 200, invoice) : apiError(response, 404, "invoice_not_found");
    }
    return apiError(response, 404, "not_found");
  }

  #create(request, response, body) {
    const key = request.headers["idempotency-key"];
    if (!key) return apiError(response, 400, "idempotency_key_required");
    const sent = JSON.parse(body);
    if (this.byKey.has(key)) return reply(response, 200, this.invoices.get(this.byKey.get(key)), { "Idempotency-Replayed": "true" });
    if (this.byOrder.has(sent.merchant_order_id)) return apiError(response, 409, "cashier_order_not_unique");
    const reference = "ep1_" + Array.from(randomBytes(26), (byte) => ALPHABET[byte % 32]).join("");
    const invoice = {
      reference,
      merchant_order_id: sent.merchant_order_id,
      status: "pending",
      amount: sent.amount,
      currency: sent.currency,
      environment: "live",
      created_at: "2026-11-02T10:00:00Z",
      invoice_state: "queued",
      payer_action: null,
      settled: false,
    };
    this.invoices.set(reference, invoice);
    this.byKey.set(key, reference);
    this.byOrder.set(sent.merchant_order_id, reference);
    this.creates += 1;
    return reply(response, 201, invoice, { "Idempotency-Replayed": "false" });
  }

  // -- the "world" side: what Eleven Pay's workers and the payer would do ---------------------

  /** The create worker pushed the invoice to the payer's Kaspi app. */
  sendToPayer(reference) {
    Object.assign(this.invoices.get(reference), { invoice_state: "sent", payer_action: "approve_in_kaspi_app" });
  }

  /** The create worker could not tell whether Kaspi created it: OUTCOME_UNKNOWN. */
  makeAmbiguous(reference) {
    Object.assign(this.invoices.get(reference), { invoice_state: "unknown", payer_action: null });
  }

  /** Simulated settlement. In the real system the poller and applier do this after Kaspi. */
  payerPays(reference) {
    Object.assign(this.invoices.get(reference), { status: "succeeded", settled: true, payer_action: null });
  }

  /** Sign and deliver `payment.succeeded` to the merchant. Returns the exact bytes sent. */
  async notify(reference) {
    const invoice = this.invoices.get(reference);
    const body = buildEvent(invoice.merchant_order_id, invoice.amount, reference);
    await post(this.webhookUrl, DEMO_SECRET, body, { timestamp: Math.floor(this.now()) });
    return body;
  }
}

const listen = (server) =>
  new Promise((resolve) => server.listen(0, "127.0.0.1", () => resolve(server.address().port)));
const close = (server) => new Promise((resolve) => server.close(resolve));

function mockServer(mock) {
  return createServer((request, response) => {
    const chunks = [];
    request.on("data", (chunk) => chunks.push(chunk));
    request.on("end", () => mock.handle(request, response, Buffer.concat(chunks).toString("utf8")));
  });
}

/** Run the scenario. Returns the final facts so a test can assert them. */
export async function runDemo(say = console.log) {
  let offset = 0; // real time plus an offset, so the demo can skip 30 minutes without waiting
  const clock = () => Date.now() / 1000 + offset;
  const store = new OrderStore();
  const receiver = createReceiver(store, DEMO_SECRET, () => Math.floor(clock()), { honourLatePayment: false });
  const receiverPort = await listen(receiver);
  const mock = new MockElevenPay(`http://127.0.0.1:${receiverPort}${WEBHOOK_PATH}`, clock);
  const api = mockServer(mock);
  const apiPort = await listen(api);

  const settings = new AdapterSettings({
    baseUrl: `http://127.0.0.1:${apiPort}`,
    apiKey: DEMO_KEY,
    webhookSecret: DEMO_SECRET,
    orderTtlSeconds: 1800,
    pollDeadlineMs: 50,
  });
  const lost = { armed: false };
  const flaky = async (url, init) => {
    const response = await fetch(url, init);
    if (init.method === "POST" && lost.armed) {
      lost.armed = false;
      throw new Error("the answer was lost on the way back (simulated)");
    }
    return response;
  };
  const service = new CheckoutService(store, new ElevenPayClient(settings.baseUrl, DEMO_KEY, { fetchImpl: flaky, sleep: async () => {}, timeoutMs: 5000 }), settings, { clock });
  const phone = "+7 700 100 00 01";
  const facts = {};
  try {
    say("1. A customer buys course EDU-1001 (500 tenge). The merchant records the order first.");
    service.placeOrder("EDU-1001", 500);
    const started = await service.startPayment("EDU-1001", phone);
    say(`   invoice requested -> ${started.reference} (customer sees: ${started.payerStep})`);
    mock.sendToPayer(started.reference);
    const step = await service.refreshPayment("EDU-1001");
    say(`   Eleven Pay pushed it to Kaspi -> ${step.outcome}/${step.payerStep}; unpaid`);
    facts.unpaid_status = store.statusOf("EDU-1001");

    say("2. The customer double-clicks: the SAME Idempotency-Key is replayed, no new invoice.");
    const again = await service.startPayment("EDU-1001", phone);
    facts.replayed = again.replayed;
    facts.creates_after_double_click = mock.creates;
    say(`   replayed=${again.replayed}, invoices created at Eleven Pay: ${mock.creates}`);

    say("3. The customer approves in the Kaspi app; Eleven Pay settles and sends the webhook.");
    mock.payerPays(started.reference);
    const body = await mock.notify(started.reference);
    facts.paid_status = store.statusOf("EDU-1001");
    facts.fulfilments = store.pendingFulfilments();
    say(`   order EDU-1001 is now ${facts.paid_status}; fulfilment queued: ${JSON.stringify(facts.fulfilments)}`);

    say("4. The same webhook arrives again (a retry) and a forged one arrives: nothing changes.");
    const stamp = Math.floor(clock());
    facts.duplicate = service.handleWebhook({ "X-ElevenPay-Signature": `t=${stamp},v1=${sign(DEMO_SECRET, stamp, body)}` }, body);
    facts.forged = service.handleWebhook({ "X-ElevenPay-Signature": `t=${stamp},v1=${sign("attacker-guess", stamp, body)}` }, body);
    facts.fulfilments_after_replays = store.pendingFulfilments();
    say(`   duplicate -> ${JSON.stringify(facts.duplicate)}; forged -> ${JSON.stringify(facts.forged)}; fulfilments still ${JSON.stringify(facts.fulfilments_after_replays)}`);

    say("5. A lost response: Eleven Pay created the invoice, the answer never came back.");
    service.placeOrder("EDU-1002", 500);
    lost.armed = true;
    const recovered = await service.startPayment("EDU-1002", phone); // the client retries with the SAME key
    facts.recovered_replayed = recovered.replayed;
    facts.creates_after_loss = mock.creates;
    say(`   recovered (replayed=${recovered.replayed}); invoices at Eleven Pay: ${mock.creates}`);

    say("6. Kaspi cannot say whether EDU-1005's invoice exists (OUTCOME_UNKNOWN): nothing is re-dispatched.");
    service.placeOrder("EDU-1005", 500);
    const unsure = await service.startPayment("EDU-1005", phone);
    mock.makeAmbiguous(unsure.reference);
    facts.ambiguous = await service.refreshPayment("EDU-1005");
    const replay = await service.startPayment("EDU-1005", phone);
    facts.ambiguous_replayed = replay.replayed;
    facts.creates_after_ambiguity = mock.creates;
    say(`   outcome=${facts.ambiguous.outcome}; asking again replays (replayed=${replay.replayed}); invoices: ${mock.creates}`);

    say("7. A customer starts EDU-1003 but pays AFTER the merchant's 30-minute order deadline.");
    service.placeOrder("EDU-1003", 500);
    const late = await service.startPayment("EDU-1003", phone);
    mock.sendToPayer(late.reference);
    offset += 1801;
    facts.expired = service.expireStaleOrders();
    mock.payerPays(late.reference);
    await mock.notify(late.reference);
    facts.late_status = store.statusOf("EDU-1003");
    facts.late_review = store.reviewReasons().filter((reason) => reason === "late_payment_after_expiry");
    say(`   expired (unpaid at the deadline)=${JSON.stringify(facts.expired)}; EDU-1003 then paid -> it stays ${facts.late_status}, recorded for a human: ${JSON.stringify(facts.late_review)}`);
    say("   (expiring an order here cancels nothing at Eleven Pay or Kaspi: the invoice stayed payable)");
  } finally {
    await close(api);
    await close(receiver);
  }
  say("Done. Every number above came from mock services on 127.0.0.1; nothing here proves Kaspi.");
  return facts;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  await runDemo();
}
