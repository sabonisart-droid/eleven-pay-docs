// A webhook receiver for Eleven Pay `payment.succeeded` events (node:http only).
//
// Run it behind HTTPS (your reverse proxy terminates TLS; Eleven Pay only delivers to https:// URLs
// on the default port, with a hostname, never an IP address, and never follows redirects).
//
// Response policy, and why:
//  * bad or missing signature, or a stale timestamp  -> 401. Nothing is processed. Eleven Pay treats
//    a 4xx as final, which is right for something that is not from Eleven Pay.
//  * verified, processed (or already processed)       -> 200. Eleven Pay stops retrying.
//  * verified but not about an order we can match     -> 200 and the event goes to a review queue.
//    Failing it would not make the order appear, it would only burn retries.
//  * OUR failure (database down, bug)                 -> 500. Eleven Pay retries (up to 7 attempts
//    over about 31 hours), and the event id makes the retry harmless.

import { createServer } from "node:http";
import { pathToFileURL } from "node:url";

import { LATE_PAYMENT, NEEDS_REVIEW, OrderStore } from "./order-store.mjs";
import { SIGNATURE_HEADER, verifySignature } from "./webhook-verify.mjs";

export const WEBHOOK_PATH = "/webhooks/eleven-pay";
export const MAX_BODY_BYTES = 1024 * 1024;

/**
 * Decide the response for one delivery. `headers` are Node's lower-cased request headers and
 * `rawBody` is the untouched Buffer. Returns `{ status, outcome }`.
 *
 * `honourLatePayment` is your policy for a verified payment on an order that already expired on
 * your side: false records it for a human (`late_payment`), true fulfils it. The response is 200
 * either way: failing the delivery would not change what the customer paid.
 */
export function handleDelivery(store, secret, headers, rawBody, { now, honourLatePayment = false }) {
  const lowered = Object.fromEntries(Object.entries(headers).map(([key, value]) => [key.toLowerCase(), value]));
  const verdict = verifySignature(secret, lowered[SIGNATURE_HEADER], rawBody, { now });
  if (!verdict.valid) {
    console.warn(`webhook rejected: ${verdict.reason}`); // never log the body or the secret
    return { status: 401, outcome: verdict.reason };
  }
  let event;
  try {
    event = JSON.parse(rawBody.toString("utf8"));
    if (typeof event.type !== "string" || typeof event.id !== "string") throw new Error("shape");
  } catch {
    return { status: 400, outcome: "malformed_event" };
  }
  if (event.type !== "payment.succeeded") {
    return { status: 200, outcome: "ignored_event_type" }; // new event types may be added
  }
  const payment = event.data?.payment;
  if (!payment || typeof payment.merchant_order_id !== "string" || typeof payment.reference !== "string") {
    return { status: 400, outcome: "malformed_event" };
  }
  if (payment.status !== "succeeded") return { status: 200, outcome: "ignored_status" };
  try {
    const outcome = store.applyPayment(
      {
        orderId: payment.merchant_order_id,
        reference: payment.reference,
        amount: String(payment.amount),
        currency: String(payment.currency),
      },
      { eventId: event.id, honourLatePayment },
    );
    if (outcome === NEEDS_REVIEW) console.error(`payment event needs manual review (order ${payment.merchant_order_id})`);
    else if (outcome === LATE_PAYMENT) {
      console.error(`verified payment for an expired order ${payment.merchant_order_id}: refund or fulfil it`);
    }
    return { status: 200, outcome };
  } catch (error) {
    console.error("webhook processing failed; Eleven Pay will retry", error);
    return { status: 500, outcome: "processing_error" };
  }
}

export function createReceiver(store, secret, clock = () => Math.floor(Date.now() / 1000), { honourLatePayment = false } = {}) {
  return createServer((request, response) => {
    const reply = (status, outcome) => {
      const body = JSON.stringify({ outcome });
      response.writeHead(status, { "Content-Type": "application/json", "Content-Length": Buffer.byteLength(body) });
      response.end(body);
    };
    if (request.method !== "POST" || request.url !== WEBHOOK_PATH) return reply(404, "not_found");
    const chunks = [];
    let size = 0;
    request.on("data", (chunk) => {
      size += chunk.length;
      if (size > MAX_BODY_BYTES) {
        reply(413, "too_large");
        request.destroy();
        return;
      }
      chunks.push(chunk);
    });
    request.on("end", () => {
      if (response.writableEnded) return;
      // RAW bytes: verified before anything parses them (do not put a JSON body parser in front).
      const { status, outcome } = handleDelivery(store, secret, request.headers, Buffer.concat(chunks), { now: clock(), honourLatePayment });
      reply(status, outcome);
    });
  });
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const secret = process.env.ELEVENPAY_WEBHOOK_SECRET; // shown once when you register the endpoint
  if (!secret) throw new Error("ELEVENPAY_WEBHOOK_SECRET is not set");
  const port = Number(process.env.PORT ?? 8080);
  const honourLatePayment = process.env.ELEVENPAY_LATE_PAYMENT_POLICY === "fulfil";
  createReceiver(new OrderStore(), secret, undefined, { honourLatePayment }).listen(port, "127.0.0.1", () => {
    console.log(`listening on 127.0.0.1:${port}${WEBHOOK_PATH} (put TLS in front of it)`);
  });
}
