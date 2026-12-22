// Eleven Pay Merchant API client for Kaspi Cashier invoices (server-side only).
//
// Dependency-free (built-in fetch), Node 18.13+. Run it on YOUR SERVER. The API key is a secret and
// must never reach a browser, a mobile app or a repository.
//
// What this module gets right, because the integration depends on it:
//  * every create carries an `Idempotency-Key` that the caller persists BEFORE the first request and
//    reuses on every retry of that attempt (see order-store.mjs `idempotencyKeyFor`);
//  * the amount is a whole number of tenge, validated before anything is sent;
//  * only outcomes that cannot have created a payment are retried automatically, and always with the
//    SAME key; an ambiguous result is surfaced, never "fixed" by sending a new key;
//  * polling is bounded, backs off, honours Retry-After and treats "no answer yet" as "not failed".

export const API_PREFIX = "/v1/cashier/invoices";
// 429 is in the set for POLLING only: a create is never retried inline after a 429 (see createInvoice).
export const RETRYABLE_STATUSES = new Set([429, 500, 502, 503, 504]);

// The longest a synchronous call sleeps on a provider-specified Retry-After. A longer period is never
// shortened to fit: the call stops and reports it (RateLimited / ApiError).
export const MAX_INLINE_WAIT_SECONDS = 10;
// Retry-After is delta-seconds: 1-9 digits, at most a year. Anything else is unusable and is reported as
// unusable rather than guessed (HTTP-dates are not sent by Eleven Pay).
export const MAX_RETRY_AFTER_SECONDS = 31_536_000;
const RETRY_AFTER = /^[0-9]{1,9}$/;
const ERROR_CODE = /^[a-z0-9_]{1,64}$/;
const MESSAGE_LIMIT = 200;

const ORDER_ID = /^[A-Za-z0-9_.:-]{1,100}$/;
const PHONE = /^[0-9]{10,15}$/;
const WHOLE_TENGE = /^[0-9]{1,17}(\.0{1,2})?$/;
const IDEMPOTENCY_KEY = /^[\x21-\x7e]{1,255}$/;
const REFERENCE = /^ep1_[a-z2-7]{26}$/;

/** Your input is invalid. Nothing was sent. */
export class InputError extends Error {}

/** No HTTP answer was received. The request MAY or MAY NOT have been processed. Retry with the SAME key. */
export class TransportError extends Error {}

/**
 * Eleven Pay answered with an error. `retryAfterSeconds` is the VALIDATED Retry-After in whole seconds,
 * or null (absent or unusable; `retryAfterRejected` tells those apart). `afterAmbiguousAttempt` is true
 * when an earlier attempt of the same create got no clear answer, so this refusal does NOT prove that
 * no payment exists: treat it as an unknown outcome and retry later with the SAME key.
 */
export class ApiError extends Error {
  constructor(status, code, message, retryAfterSeconds = null, { retryAfterRejected = false, afterAmbiguousAttempt = false } = {}) {
    super(`${status} ${code}: ${message}`);
    this.status = status;
    this.code = code;
    this.retryAfterSeconds = retryAfterSeconds;
    this.retryAfterRejected = retryAfterRejected;
    this.afterAmbiguousAttempt = afterAmbiguousAttempt;
  }
}

/**
 * 429: Eleven Pay refused BEFORE doing anything (`rate_limited`, `payer_rate_limited`). A deferral, not
 * a failure and not an unknown outcome: nothing was created by THIS request. The client never waits it
 * out by itself and never retries it by itself. `retryAt` is the earliest time (UTC,
 * `YYYY-MM-DDTHH:MM:SSZ`, rounded up) at which a retry is allowed, computed from the validated
 * Retry-After; it is null when the header was absent or unusable, and then YOU choose a conservative
 * wait. When `afterAmbiguousAttempt` is true the payment may already exist: an unknown outcome.
 */
export class RateLimited extends ApiError {
  constructor(status, code, message, retryAfterSeconds = null, { retryAt = null, ...rest } = {}) {
    super(status, code, message, retryAfterSeconds, rest);
    this.retryAt = retryAt;
  }
}

/** The validated Retry-After in whole seconds, or null when absent or unusable. */
export function parseRetryAfter(raw) {
  if (raw === null || raw === undefined) return null;
  const text = String(raw).trim();
  if (!RETRY_AFTER.test(text)) return null;
  const seconds = Number(text);
  return seconds <= MAX_RETRY_AFTER_SECONDS ? seconds : null;
}

/** UTC `YYYY-MM-DDTHH:MM:SSZ` of now + retryAfter, rounded UP to the next second. `now` is unix seconds. */
export function retryAtText(now, retryAfterSeconds) {
  return new Date(Math.ceil(now + retryAfterSeconds) * 1000).toISOString().replace(/\.\d{3}Z$/, "Z");
}

/**
 * Eleven Pay answered 2xx, but the body is not the documented invoice (not JSON, not an object, a
 * field missing or of the wrong type). Nothing is coerced: a malformed answer is never read as a
 * success. After a CREATE the invoice may nevertheless exist, so treat it like a missing answer:
 * retry later with the SAME Idempotency-Key. The message names the field, never its value.
 */
export class ResponseFormatError extends Error {}

// ------------------------------------------------------------------------ input validation

/**
 * The API amount text ("1500.00") for a positive WHOLE number of tenge.
 * A fraction is refused, never rounded. Pass an integer, a bigint or a string.
 * (A JS number cannot tell 1500 from 1500.0; fractions such as 100.5 are refused.)
 */
export function formatTengeAmount(value) {
  let whole;
  if (typeof value === "bigint") whole = value;
  else if (typeof value === "number") {
    if (!Number.isSafeInteger(value)) throw new InputError("amount must be a whole number of tenge");
    whole = BigInt(value);
  } else if (typeof value === "string") {
    if (!WHOLE_TENGE.test(value)) {
      throw new InputError("amount must be a whole number of tenge such as '1500' or '1500.00'");
    }
    whole = BigInt(value.split(".")[0]);
  } else throw new InputError("unsupported amount type");
  if (whole <= 0n) throw new InputError("amount must be positive");
  if (whole.toString().length > 17) throw new InputError("amount is too large");
  return `${whole}.00`;
}

/** Remove spaces, dashes, parentheses and one leading "+". Nothing else is guessed. */
export function stripPhoneFormatting(raw) {
  const cleaned = String(raw).replace(/[\s\-()]/g, "");
  return cleaned.startsWith("+") ? cleaned.slice(1) : cleaned;
}

export function validatePhone(digits) {
  if (!PHONE.test(digits)) throw new InputError("customer_phone must be 10-15 digits");
  return digits;
}

export function validateOrderId(orderId) {
  if (!ORDER_ID.test(orderId)) {
    throw new InputError("merchant_order_id must be 1-100 characters of A-Z a-z 0-9 _ . : -");
  }
  return orderId;
}

export function validateIdempotencyKey(key) {
  if (!IDEMPOTENCY_KEY.test(key)) {
    throw new InputError("Idempotency-Key must be 1-255 visible ASCII characters (no spaces)");
  }
  return key;
}

/** What to show the payer, as a stable key your UI translates. Fails closed. */
export function payerStep(invoice) {
  if (invoice.status === "succeeded") return "paid";
  if (invoice.invoice_state === "queued" || invoice.invoice_state === "sending") return "sending_request";
  if (invoice.invoice_state === "sent" && invoice.payer_action === "approve_in_kaspi_app") {
    return "approve_in_kaspi";
  }
  if (invoice.invoice_state === "not_sent") return "not_sent";
  return "unconfirmed";
}

// -------------------------------------------------------------------------------- client

export class ElevenPayClient {
  /**
   * `baseUrl` is explicit on purpose. Production is https://pay.eleven.kz/api.
   */
  constructor(baseUrl, apiKey, { fetchImpl = globalThis.fetch, timeoutMs = 15000, sleep, random = Math.random, wallClock = () => Date.now() / 1000, maxInlineWaitSeconds = MAX_INLINE_WAIT_SECONDS } = {}) {
    if (!baseUrl.startsWith("https://") && !baseUrl.startsWith("http://127.0.0.1")) {
      throw new InputError("baseUrl must be https (plain http is allowed only for 127.0.0.1)");
    }
    if (!apiKey) throw new InputError("apiKey is empty: load it from your server's secret store");
    this.baseUrl = baseUrl.replace(/\/+$/, "");
    this.fetchImpl = fetchImpl;
    this.timeoutMs = timeoutMs;
    this.sleep = sleep ?? ((ms) => new Promise((resolve) => setTimeout(resolve, ms)));
    this.random = random;
    this.wallClock = wallClock;
    this.maxInlineWaitSeconds = maxInlineWaitSeconds;
    // Not enumerable: never lets the key reach JSON.stringify, console.log or a crash dump.
    Object.defineProperty(this, "apiKey", { value: apiKey, enumerable: false });
  }

  toString() {
    return `ElevenPayClient(${this.baseUrl}, apiKey=<redacted>)`;
  }

  /**
   * Ask Eleven Pay to push a Kaspi invoice to `customerPhone`.
   * Safe to call again with the same arguments and the same `idempotencyKey`: a repeat returns the
   * SAME payment (`replayed: true`). Retries only what cannot have created a second payment.
   *
   * A 429 is NEVER retried inline: it throws RateLimited carrying the validated retry time. A retryable
   * refusal whose Retry-After is longer than `maxInlineWaitSeconds` also stops the call at once (the
   * period is never shortened). Once an attempt got no clear answer, every later refusal carries
   * `afterAmbiguousAttempt: true` (an unknown outcome).
   */
  async createInvoice({ merchantOrderId, amount, customerPhone, idempotencyKey, maxAttempts = 4 }) {
    if (maxAttempts < 1) throw new InputError("maxAttempts must be at least 1");
    const body = JSON.stringify({
      amount: formatTengeAmount(amount),
      currency: "KZT",
      merchant_order_id: validateOrderId(merchantOrderId),
      customer_phone: validatePhone(customerPhone),
    });
    const key = validateIdempotencyKey(idempotencyKey);
    let last;
    let ambiguous = false;
    for (let attempt = 1; attempt <= maxAttempts; attempt += 1) {
      let response;
      try {
        response = await this.#send("POST", API_PREFIX, body, { "Idempotency-Key": key });
      } catch (error) {
        if (!(error instanceof TransportError)) throw error;
        last = error;
        ambiguous = true;
        if (attempt < maxAttempts) await this.sleep(this.#backoffMs(attempt));
        continue;
      }
      if (response.status === 200 || response.status === 201) {
        const replayed = response.headers.get("idempotency-replayed") === "true";
        return { ...toInvoice(await jsonOf(response)), replayed };
      }
      const error = await apiError(response, this.wallClock(), ambiguous, this.apiKey);
      if (error instanceof RateLimited) throw error; // a deferral: the caller decides, later, with the SAME key
      if (RETRYABLE_STATUSES.has(response.status) && attempt < maxAttempts) {
        if (error.retryAfterSeconds !== null && error.retryAfterSeconds > this.maxInlineWaitSeconds) throw error; // never shorten, never block for minutes
        last = error;
        ambiguous = true; // a retried refusal may still hide a payment
        await this.sleep(this.#backoffMs(attempt, error.retryAfterSeconds));
        continue;
      }
      throw error;
    }
    throw last;
  }

  async getInvoice(reference) {
    if (!REFERENCE.test(reference)) throw new InputError("reference is not an Eleven Pay payment reference");
    const response = await this.#send("GET", `${API_PREFIX}/${reference}`, null, {});
    if (response.status === 200) {
      const invoice = toInvoice(await jsonOf(response));
      // An answer about a DIFFERENT payment must never be applied to this one.
      if (invoice.reference !== reference) throw new ResponseFormatError("unexpected response: reference does not match the request");
      return invoice;
    }
    throw await apiError(response, this.wallClock(), false, this.apiKey);
  }

  /**
   * Poll until the payer's step is settled for your page. Resolves `{ invoice, outcome }` with
   * outcome `paid`, `not_sent`, `unconfirmed` or `timeout`. `timeout` means "not paid YET", not
   * "failed": the webhook can still arrive, so never cancel the order or create a second invoice
   * because of it.
   *
   * A 429 whose Retry-After fits inside the deadline is waited out exactly (never shortened). One that
   * does not fit, or whose Retry-After is unusable, throws RateLimited (with `retryAt`) instead of
   * sleeping or hammering.
   */
  async waitForPayment(reference, { deadlineMs = 600000, firstDelayMs = 3000, maxDelayMs = 15000, maxConsecutiveErrors = 5, now = () => Date.now() } = {}) {
    const started = now();
    let delay = firstDelayMs;
    let errors = 0;
    let last = null;
    for (;;) {
      try {
        last = await this.getInvoice(reference);
        errors = 0;
      } catch (error) {
        if (error instanceof ApiError) {
          if (error.status === 404 || !RETRYABLE_STATUSES.has(error.status)) throw error;
          if (error instanceof RateLimited && (error.retryAfterRejected || (error.retryAfterSeconds !== null && now() - started + error.retryAfterSeconds * 1000 > deadlineMs))) throw error;
          delay = Math.max(delay, (error.retryAfterSeconds ?? 0) * 1000);
        } else if (!(error instanceof TransportError)) throw error;
        errors += 1;
      }
      if (errors > maxConsecutiveErrors) throw new Error("too many consecutive errors while polling");
      if (last !== null && errors === 0) {
        if (payerStep(last) === "paid") return { invoice: last, outcome: "paid" };
        if (last.invoice_state === "not_sent") return { invoice: last, outcome: "not_sent" };
        if (last.invoice_state === "unknown") return { invoice: last, outcome: "unconfirmed" };
      }
      if (now() - started + delay > deadlineMs) return { invoice: last, outcome: "timeout" };
      await this.sleep(delay);
      delay = Math.min(delay * 1.5, maxDelayMs);
    }
  }

  async #send(method, path, body, extra) {
    const headers = { Authorization: `Bearer ${this.apiKey}`, Accept: "application/json", ...extra };
    if (body !== null) headers["Content-Type"] = "application/json";
    try {
      return await this.fetchImpl(`${this.baseUrl}${path}`, {
        method,
        headers,
        body,
        redirect: "error", // an API redirect is always a mistake
        signal: AbortSignal.timeout(this.timeoutMs),
      });
    } catch (error) {
      throw new TransportError(`no response from Eleven Pay: ${error?.name ?? "error"}`);
    }
  }

  #backoffMs(attempt, retryAfterSeconds = null) {
    let delay = Math.min(1000 * 2 ** (attempt - 1), 20000) * (0.5 + this.random());
    if (retryAfterSeconds !== null) delay = Math.max(delay, retryAfterSeconds * 1000); // honoured in full; callers bound it first
    return delay;
  }
}

const INVOICE_STRING_FIELDS = ["reference", "status", "amount", "currency", "environment", "created_at", "invoice_state"];
const INVOICE_AMOUNT = /^[0-9]{1,17}\.[0-9]{2}$/;

/**
 * The documented invoice (openapi CashierInvoice), checked and never coerced. All ten fields must be
 * present; seven are strings, two are string-or-null, `settled` is a real boolean. Enum values are
 * NOT rejected when unrecognized (the contract says to treat an unknown `invoice_state` as
 * `unknown`; `payerStep` and the checkout adapter already fail closed on them).
 */
function toInvoice(data) {
  for (const field of [...INVOICE_STRING_FIELDS, "merchant_order_id", "payer_action", "settled"]) {
    if (!(field in data)) throw new ResponseFormatError(`unexpected response: missing ${field}`);
  }
  for (const field of INVOICE_STRING_FIELDS) {
    if (typeof data[field] !== "string") throw new ResponseFormatError(`unexpected response: ${field} must be a string`);
  }
  for (const field of ["merchant_order_id", "payer_action"]) {
    if (data[field] !== null && typeof data[field] !== "string") {
      throw new ResponseFormatError(`unexpected response: ${field} must be a string or null`);
    }
  }
  if (typeof data.settled !== "boolean") throw new ResponseFormatError("unexpected response: settled must be a boolean");
  if (!REFERENCE.test(data.reference)) throw new ResponseFormatError("unexpected response: reference is not an Eleven Pay payment reference");
  if (!INVOICE_AMOUNT.test(data.amount)) throw new ResponseFormatError("unexpected response: amount must be decimal text with two decimals");
  return {
    reference: data.reference,
    merchant_order_id: data.merchant_order_id,
    status: data.status,
    amount: data.amount,
    currency: data.currency,
    environment: data.environment,
    created_at: data.created_at,
    invoice_state: data.invoice_state,
    payer_action: data.payer_action,
    settled: data.settled,
  };
}

async function jsonOf(response) {
  try {
    const parsed = await response.json();
    if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) throw new Error("not an object");
    return parsed;
  } catch {
    throw new ResponseFormatError("response is not a valid JSON object");
  }
}

async function apiError(response, now, afterAmbiguousAttempt, redact = "") {
  let code = "unknown_error";
  let message = "unexpected response";
  try {
    const body = await response.json();
    if (body && typeof body === "object") {
      if (body.error && typeof body.error === "object") {
        code = safeCode(body.error.code, code);
        message = safeMessage(body.error.message, message, redact);
      } else if ("detail" in body) {
        // FastAPI request validation (422): {"detail": [{"loc": [...], "type": "..."}]}
        code = "validation_error";
        message = "request body failed validation";
      }
    }
  } catch {
    // keep the defaults
  }
  const rawRetry = response.headers.get("retry-after");
  const retryAfter = parseRetryAfter(rawRetry);
  const rejected = rawRetry !== null && retryAfter === null;
  if (response.status === 429) {
    const retryAt = retryAfter === null ? null : retryAtText(now, retryAfter);
    return new RateLimited(response.status, code, message, retryAfter, { retryAt, retryAfterRejected: rejected, afterAmbiguousAttempt });
  }
  return new ApiError(response.status, code, message, retryAfter, { retryAfterRejected: rejected, afterAmbiguousAttempt });
}

function safeCode(value, fallback) {
  return typeof value === "string" && ERROR_CODE.test(value) ? value : fallback;
}

function safeMessage(value, fallback, redact = "") {
  if (typeof value !== "string") return fallback;
  if (redact) value = value.split(redact).join("[redacted]"); // never echo our own API key
  // Printable characters only (no control characters), bounded.
  const printable = Array.from(value).filter((ch) => ch >= " " && ch !== "\u007f").join("");
  return printable.slice(0, MESSAGE_LIMIT) || fallback;
}
