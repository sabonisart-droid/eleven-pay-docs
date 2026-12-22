// Send a correctly signed TEST `payment.succeeded` event to YOUR receiver (local testing only).
//
//   ELEVENPAY_WEBHOOK_SECRET=any-test-secret node webhook-receiver.mjs                       # terminal 1
//   ELEVENPAY_WEBHOOK_SECRET=any-test-secret node send-test-webhook.mjs SHOP-10432 1500.00   # terminal 2
//
// It signs exactly as Eleven Pay does (HMAC-SHA256(secret, "<t>." + raw body)), so it exercises your
// verification, duplicate handling and fulfilment without touching Eleven Pay. Use a made-up secret
// for your LOCAL receiver. This tool never needs, and must never be given, the signing secret of a
// real endpoint.

import { createHmac, randomBytes } from "node:crypto";
import { pathToFileURL } from "node:url";

const ALPHABET = "abcdefghijklmnopqrstuvwxyz234567";

export function buildEvent(orderId, amount, reference = null) {
  const now = new Date().toISOString().replace(/\.\d{3}Z$/, "Z");
  const randomReference = "ep1_" + Array.from(randomBytes(26), (byte) => ALPHABET[byte % 32]).join("");
  // Compact, key-sorted JSON like Eleven Pay sends: the signature covers these exact bytes.
  const event = {
    created_at: now,
    data: {
      payment: {
        amount,
        created_at: now,
        currency: "KZT",
        merchant_order_id: orderId,
        reference: reference ?? randomReference,
        status: "succeeded",
      },
    },
    id: `evt_test${randomBytes(8).toString("hex")}`,
    schema_version: 1,
    type: "payment.succeeded",
  };
  return Buffer.from(JSON.stringify(event), "utf8");
}

export function sign(secret, timestamp, rawBody) {
  return createHmac("sha256", Buffer.from(secret, "utf8")).update(`${timestamp}.`).update(rawBody).digest("hex");
}

export async function post(url, secret, rawBody, { timestamp = Math.floor(Date.now() / 1000) } = {}) {
  const eventId = JSON.parse(rawBody.toString("utf8")).id;
  const response = await fetch(url, {
    method: "POST",
    body: rawBody,
    headers: {
      "Content-Type": "application/json",
      "User-Agent": "ElevenPay-Webhook/1",
      "X-ElevenPay-Event-Id": eventId,
      "X-ElevenPay-Event-Type": "payment.succeeded",
      "X-ElevenPay-Signature": `t=${timestamp},v1=${sign(secret, timestamp, rawBody)}`,
    },
  });
  return response.status;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const [orderId, amount, ...flags] = process.argv.slice(2);
  const secret = process.env.ELEVENPAY_WEBHOOK_SECRET;
  if (!secret) throw new Error("ELEVENPAY_WEBHOOK_SECRET is not set");
  const url = process.env.WEBHOOK_URL ?? "http://127.0.0.1:8080/webhooks/eleven-pay";
  const body = buildEvent(orderId, amount);
  const stale = flags.includes("--stale") ? { timestamp: Math.floor(Date.now() / 1000) - 3600 } : {};
  console.log(`first delivery  -> HTTP ${await post(url, secret, body, stale)}`);
  if (flags.includes("--replay")) console.log(`second delivery -> HTTP ${await post(url, secret, body)}`);
}
