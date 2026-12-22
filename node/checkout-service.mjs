// A reusable merchant-side checkout adapter for Eleven Pay Kaspi Cashier invoices (Node.js).
//
// The Node twin of ../python/checkout_service.py, held to the same rules by the shared lifecycle
// vectors (../test-vectors/lifecycle-vectors.json). It composes the pieces of this kit and decides
// nothing new about money: `ElevenPayClient` (talks to Eleven Pay), `OrderStore` (where "paid
// exactly once" is decided) and `handleDelivery` (verifies webhooks). Everything it needs from the
// outside is in the settings: the API base URL, the credentials and the timing policy. There is no
// default host and no credential in code.
//
// The lifecycle of one order, and who may move it:
//
//   placeOrder -> awaiting_payment --startPayment--> (invoice at Eleven Pay) --> paid
//                       |                               ^  settlement verified by
//                       +--expireStaleOrders (YOUR deadline)--> expired     webhook OR refreshPayment
//
//  * `paid` is reached ONLY from a verified settlement: a signed `payment.succeeded` webhook, or a
//    read of the invoice that says status "succeeded" AND settled. Never from the create response of
//    a pending invoice, never from the browser, never from a timeout.
//  * `expired` is YOUR decision (`orderTtlSeconds`). Eleven Pay does not expire or cancel a payment:
//    an invoice that was sent stays payable. Expiring an order here CANCELS NOTHING at Kaspi or at
//    Eleven Pay. If the payer pays after your deadline, the verified settlement becomes a *late
//    payment*, recorded for a human (default) or fulfilled (`latePaymentPolicy: "fulfil"`). It is
//    never lost and never silently ignored.
//  * An ambiguous create (no HTTP answer, or the invoice is "unknown") is never "fixed" with a new
//    Idempotency-Key. `startPayment` throws `StartUncertain`; calling it again reuses the SAME key,
//    and Eleven Pay answers with the original payment.

import {
  ElevenPayClient,
  InputError,
  RateLimited,
  ResponseFormatError,
  TransportError,
  formatTengeAmount,
  payerStep,
  stripPhoneFormatting,
} from "./elevenpay-client.mjs";
import { ALREADY_PAID, AWAITING, EXPIRED, FULFILLED, LATE_PAYMENT, OrderStore } from "./order-store.mjs";
import { handleDelivery } from "./webhook-receiver.mjs";

export const LATE_PAYMENT_POLICIES = ["review", "fulfil"];

/** The adapter is misconfigured. Thrown before anything is sent. */
export class SettingsError extends Error {}

/** `startPayment` was asked for an order that cannot take a payment now. `reason`: unknown_order | paid | expired */
export class OrderNotPayable extends Error {
  constructor(orderId, reason) {
    super(`order ${orderId} is not payable: ${reason}`);
    this.orderId = orderId;
    this.reason = reason;
  }
}

/**
 * No usable HTTP answer (none at all, or one that is not the documented invoice): the invoice may or may not exist. Call `startPayment` again LATER. The same
 * Idempotency-Key is reused, so the retry can only ever return the same payment. Do not create
 * another order, and never a second key, for this customer's attempt.
 */
export class StartUncertain extends Error {
  /** `retryNotBefore` (UTC text) is set when Eleven Pay also asked you to wait; a floor, not a schedule. */
  constructor(message, options = {}) {
    super(message, options);
    this.retryNotBefore = options.retryNotBefore ?? null;
  }
}

/**
 * Eleven Pay rate-limited the request BEFORE doing anything: nothing was created. Not a failure and not
 * an unknown outcome. The order stays payable and its Idempotency-Key is kept. Do not retry before
 * `retryAt` (null: unusable Retry-After, choose a conservative wait yourself); retrying is YOUR explicit
 * decision, with the same order and the same key.
 */
export class StartDeferred extends Error {
  constructor(orderId, retryAt, retryAfterSeconds, options = {}) {
    super(`order ${orderId} was rate limited; nothing was created`, options);
    this.orderId = orderId;
    this.retryAt = retryAt;
    this.retryAfterSeconds = retryAfterSeconds;
  }
}

/** Eleven Pay returned an invoice that does not belong to the order. Nothing was changed. */
export class ReconciliationError extends Error {}

/** Validated, immutable settings. `apiKey` and `webhookSecret` never appear in logs or JSON. */
export class AdapterSettings {
  constructor({
    baseUrl,
    apiKey = "",
    webhookSecret = "",
    orderTtlSeconds = 1800,
    pollDeadlineMs = 600000,
    latePaymentPolicy = "review",
  } = {}) {
    if (typeof baseUrl !== "string" || !(baseUrl.startsWith("https://") || baseUrl.startsWith("http://127.0.0.1"))) {
      throw new SettingsError("ELEVENPAY_BASE_URL must be https (http only for 127.0.0.1)");
    }
    if (!apiKey) throw new SettingsError("ELEVENPAY_API_KEY is empty: load it from your secret store");
    if (!webhookSecret) throw new SettingsError("ELEVENPAY_WEBHOOK_SECRET is empty");
    if (!Number.isInteger(orderTtlSeconds) || orderTtlSeconds < 60 || orderTtlSeconds > 7 * 86400) {
      throw new SettingsError("orderTtlSeconds must be between 60 and 604800");
    }
    if (!(pollDeadlineMs > 0)) throw new SettingsError("pollDeadlineMs must be positive");
    if (!LATE_PAYMENT_POLICIES.includes(latePaymentPolicy)) {
      throw new SettingsError(`latePaymentPolicy must be one of ${LATE_PAYMENT_POLICIES.join(", ")}`);
    }
    this.baseUrl = baseUrl;
    this.orderTtlSeconds = orderTtlSeconds;
    this.pollDeadlineMs = pollDeadlineMs;
    this.latePaymentPolicy = latePaymentPolicy;
    // Not enumerable: never lets a secret reach JSON.stringify, console.log or a crash dump.
    Object.defineProperty(this, "apiKey", { value: apiKey, enumerable: false });
    Object.defineProperty(this, "webhookSecret", { value: webhookSecret, enumerable: false });
    Object.freeze(this);
  }

  toString() {
    return (
      `AdapterSettings(baseUrl=${this.baseUrl}, apiKey=<redacted>, webhookSecret=<redacted>, ` +
      `orderTtlSeconds=${this.orderTtlSeconds}, pollDeadlineMs=${this.pollDeadlineMs}, ` +
      `latePaymentPolicy=${this.latePaymentPolicy})`
    );
  }

  /** Read `ELEVENPAY_*` variables. A missing required value stops the program. */
  static fromEnv(env) {
    if (!env.ELEVENPAY_BASE_URL) throw new SettingsError("ELEVENPAY_BASE_URL is required (there is no default host)");
    const ttl = env.ELEVENPAY_ORDER_TTL_SECONDS ?? "1800";
    const deadline = env.ELEVENPAY_POLL_DEADLINE_SECONDS ?? "600";
    if (!/^[0-9]+$/.test(ttl)) throw new SettingsError("invalid numeric setting: ELEVENPAY_ORDER_TTL_SECONDS");
    if (!/^[0-9]+(\.[0-9]+)?$/.test(deadline)) {
      throw new SettingsError("invalid numeric setting: ELEVENPAY_POLL_DEADLINE_SECONDS");
    }
    return new AdapterSettings({
      baseUrl: env.ELEVENPAY_BASE_URL,
      apiKey: env.ELEVENPAY_API_KEY ?? "",
      webhookSecret: env.ELEVENPAY_WEBHOOK_SECRET ?? "",
      orderTtlSeconds: Number(ttl),
      pollDeadlineMs: Number(deadline) * 1000,
      latePaymentPolicy: env.ELEVENPAY_LATE_PAYMENT_POLICY ?? "review",
    });
  }
}

export class CheckoutService {
  #store;
  #client;
  #settings;
  #clock;

  /** `clock` returns unix seconds (a number); tests inject a fake one. */
  constructor(store, client, settings, { clock = () => Date.now() / 1000 } = {}) {
    this.#store = store;
    this.#client = client;
    this.#settings = settings;
    this.#clock = clock;
  }

  get honourLatePayment() {
    return this.#settings.latePaymentPolicy === "fulfil";
  }

  // -- 1. an order is recorded on YOUR side first --------------------------------------------

  /** Record an order with YOUR amount and YOUR deadline. Returns the amount text stored (KZT only). */
  placeOrder(orderId, amount, currency = "KZT") {
    if (currency !== "KZT") throw new InputError("only KZT is supported");
    const text = formatTengeAmount(amount);
    const deadline = Math.floor(this.#clock()) + this.#settings.orderTtlSeconds;
    this.#store.createOrder(orderId, text, currency, { expiresAt: deadline });
    return text;
  }

  // -- 2. ask Eleven Pay to push the invoice --------------------------------------------------

  /** Create (or replay) the invoice for an order. Safe to call again with the same order. */
  async startPayment(orderId, payerPhone) {
    this.expireStaleOrders();
    const status = this.#store.statusOf(orderId);
    if (status === null) throw new OrderNotPayable(orderId, "unknown_order");
    if (status !== AWAITING) throw new OrderNotPayable(orderId, status);
    const key = this.#store.idempotencyKeyFor(orderId); // chosen and stored BEFORE the request
    let invoice;
    try {
      invoice = await this.#client.createInvoice({
        merchantOrderId: orderId,
        amount: this.#store.amountOf(orderId),
        customerPhone: stripPhoneFormatting(payerPhone),
        idempotencyKey: key,
      });
    } catch (error) {
      if (error instanceof RateLimited) {
        if (!error.afterAmbiguousAttempt) throw new StartDeferred(orderId, error.retryAt, error.retryAfterSeconds, { cause: error });
        // An earlier attempt of this create got no clear answer: the payment may exist.
        this.#store.noteInvoiceState(orderId, "unknown");
        throw new StartUncertain(`no usable answer for order ${orderId}; call startPayment again later (same key)`, { cause: error, retryNotBefore: error.retryAt });
      }
      // No answer, or an answer that is not the documented invoice: either way the invoice may exist.
      if (!(error instanceof TransportError || error instanceof ResponseFormatError)) throw error;
      this.#store.noteInvoiceState(orderId, "unknown");
      throw new StartUncertain(`no usable answer for order ${orderId}; call startPayment again later (same key)`, { cause: error });
    }
    // Never attach an invoice that Eleven Pay says belongs to another order.
    if (invoice.merchant_order_id !== orderId) throw new ReconciliationError(`invoice does not belong to order ${orderId}`);
    this.#store.attachReference(orderId, invoice.reference);
    this.#store.noteInvoiceState(orderId, invoice.invoice_state);
    if (invoice.status === "succeeded") this.#applyVerified(orderId, invoice); // a replay of a paid payment
    return { orderId, reference: invoice.reference, payerStep: payerStep(invoice), replayed: invoice.replayed === true };
  }

  // -- 3. learn the outcome: polling path (the webhook is the other path) -------------------

  /** Read the invoice once and apply it if (and only if) it is a verified settlement. */
  async refreshPayment(orderId) {
    this.expireStaleOrders();
    const reference = this.#store.referenceOf(orderId);
    if (reference === null) return { orderId, outcome: "no_invoice", payerStep: null };
    return this.#interpret(orderId, await this.#client.getInvoice(reference));
  }

  /**
   * Poll with the client's bounded back-off. "awaiting" after the deadline means NOT PAID YET, not
   * failed: the webhook may still arrive, so nothing is cancelled and no second invoice is created.
   */
  async awaitPayment(orderId, pollOptions = {}) {
    const reference = this.#store.referenceOf(orderId);
    if (reference === null) return { orderId, outcome: "no_invoice", payerStep: null };
    const { invoice } = await this.#client.waitForPayment(reference, { deadlineMs: this.#settings.pollDeadlineMs, ...pollOptions });
    if (invoice === null) return { orderId, outcome: "awaiting", payerStep: null };
    return this.#interpret(orderId, invoice);
  }

  #interpret(orderId, invoice) {
    if (invoice.merchant_order_id !== orderId) throw new ReconciliationError(`invoice does not belong to order ${orderId}`);
    const step = payerStep(invoice);
    if (invoice.status === "succeeded") return { orderId, outcome: this.#applyVerified(orderId, invoice), payerStep: step };
    if (invoice.invoice_state === "not_sent") return { orderId, outcome: "not_sent", payerStep: step };
    if (invoice.invoice_state === "unknown") {
      this.#store.noteInvoiceState(orderId, "unknown");
      return { orderId, outcome: "unconfirmed", payerStep: step };
    }
    this.#store.noteInvoiceState(orderId, invoice.invoice_state);
    const outcome = this.#store.statusOf(orderId) === EXPIRED ? "expired" : "awaiting";
    return { orderId, outcome, payerStep: step };
  }

  /** The one place the polling path turns an invoice into a paid order. */
  #applyVerified(orderId, invoice) {
    if (!invoice.settled) return "awaiting"; // status says succeeded but settlement is not confirmed: do not act
    const outcome = this.#store.applyPayment(
      { orderId, reference: invoice.reference, amount: invoice.amount, currency: invoice.currency },
      { honourLatePayment: this.honourLatePayment },
    );
    if (outcome === FULFILLED) return "paid";
    if (outcome === ALREADY_PAID) return "already_paid";
    if (outcome === LATE_PAYMENT) return "late_payment";
    return "needs_review";
  }

  // -- 4. your deadline ----------------------------------------------------------------------

  /** Expire unpaid orders past YOUR deadline. Cancels nothing at Eleven Pay or Kaspi. */
  expireStaleOrders() {
    return this.#store.expireDue(Math.floor(this.#clock()));
  }

  // -- 5. the webhook endpoint calls this with the RAW body -----------------------------------

  /** `headers` as Node gives them; `rawBody` the untouched Buffer. Returns `{ status, outcome }`. */
  handleWebhook(headers, rawBody) {
    return handleDelivery(this.#store, this.#settings.webhookSecret, headers, rawBody, {
      now: Math.floor(this.#clock()),
      honourLatePayment: this.honourLatePayment,
    });
  }

  orderStatus(orderId) {
    return this.#store.statusOf(orderId);
  }
}

/** Wire a service from the environment. Tests inject `store`, `client` and `clock`. */
export function buildService(env, { store = new OrderStore(), client = null, clock, ...clientOptions } = {}) {
  const settings = AdapterSettings.fromEnv(env);
  return new CheckoutService(store, client ?? new ElevenPayClient(settings.baseUrl, settings.apiKey, clientOptions), settings, { clock });
}
