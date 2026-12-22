// Verify an Eleven Pay webhook signature. Pure functions, node:crypto only.
//
// The rule, in full:
//  1. Take the RAW request body bytes. Do not JSON.parse and re-encode them first: the signature
//     covers the exact bytes Eleven Pay sent. (With Express, use express.raw(), not express.json().)
//  2. Parse `X-ElevenPay-Signature`: `t=<unix seconds>,v1=<hex>[,v1=<hex>...]`. During a secret
//     rotation there are two `v1` values (new first, previous second); accept if ANY matches. Ignore
//     signature schemes you do not know (`v2=...`).
//  3. Reject if |now - t| is more than 300 seconds. Eleven Pay signs every delivery attempt at the
//     moment it sends it, so a genuine retry always carries a fresh `t`; an old `t` is a replay.
//  4. Compute HMAC-SHA256(key = your signing secret as UTF-8, message = "<t>." + raw body) as
//     lowercase hex and compare in CONSTANT time.
//  5. Only after all of that, parse the JSON.

import { createHmac, timingSafeEqual } from "node:crypto";

export const TOLERANCE_SECONDS = 300;
export const SIGNATURE_HEADER = "x-elevenpay-signature"; // Node lower-cases incoming header names

/** @returns {{valid: boolean, reason: string}} reason: ok | missing_header | malformed_header | timestamp_out_of_tolerance | signature_mismatch */
export function verifySignature(secret, signatureHeader, rawBody, { now, tolerance = TOLERANCE_SECONDS }) {
  if (signatureHeader === undefined || signatureHeader === null) {
    return { valid: false, reason: "missing_header" };
  }
  const parsed = parse(String(signatureHeader));
  if (parsed === null) return { valid: false, reason: "malformed_header" };
  if (Math.abs(now - parsed.timestamp) > tolerance) {
    return { valid: false, reason: "timestamp_out_of_tolerance" };
  }
  const body = Buffer.isBuffer(rawBody) ? rawBody : Buffer.from(rawBody, "utf8");
  const expected = Buffer.from(
    createHmac("sha256", Buffer.from(secret, "utf8"))
      .update(`${parsed.timestamp}.`)
      .update(body)
      .digest("hex"),
    "utf8",
  );
  let matched = false;
  for (const candidate of parsed.signatures) {
    // No early exit, and timingSafeEqual only on equal lengths (it throws otherwise).
    const supplied = Buffer.from(candidate, "utf8");
    if (supplied.length === expected.length && timingSafeEqual(supplied, expected)) matched = true;
  }
  return matched ? { valid: true, reason: "ok" } : { valid: false, reason: "signature_mismatch" };
}

function parse(header) {
  const timestamps = [];
  const signatures = [];
  for (const part of header.split(",")) {
    const trimmed = part.trim();
    const at = trimmed.indexOf("=");
    if (at < 0) return null;
    const key = trimmed.slice(0, at);
    const value = trimmed.slice(at + 1);
    if (key === "t") timestamps.push(value);
    else if (key === "v1") signatures.push(value);
    // any other key (a future v2, ...) is ignored
  }
  if (timestamps.length !== 1 || !/^[0-9]{1,12}$/.test(timestamps[0]) || signatures.length === 0) {
    return null;
  }
  return { timestamp: Number(timestamps[0]), signatures };
}
