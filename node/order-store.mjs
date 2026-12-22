// Where "no duplicate fulfilment" is decided: orders, idempotency keys and webhook events.
//
// This in-memory class shows the LOGIC; in production these are tables in YOUR database (the SQL
// is in ../python/order_store.py and is database-agnostic). The mechanisms matter:
//
//  * the Idempotency-Key is stored with the order BEFORE the first request, so a crash or a timeout
//    can always be retried with the SAME key (a lost response must never lead to a second payment);
//  * the payment is applied to the order by ONE conditional update
//      UPDATE orders SET status = 'paid', ... WHERE order_id = ? AND status = 'awaiting_payment'
//    so however many times and through however many paths (webhook, webhook retry, polling) the
//    news arrives, the order is fulfilled once;
//  * the webhook event id is recorded in the same transaction (UNIQUE), which makes a redelivery a
//    no-op;
//  * the fulfilment itself is an OUTBOX row written in the same transaction, never a side effect
//    inside it: a separate worker ships the goods and marks the row done;
//  * an order may EXPIRE on your side (`expiresAt`). Eleven Pay does not expire or cancel a payment
//    (an unpaid invoice stays `pending` and the payer can still pay it), so a verified settlement can
//    arrive for an order you already gave up on. That is a late payment: by default it is recorded
//    for a human (`late_payment_after_expiry`), never silently dropped and never silently fulfilled.
//
// `applyPayment` is synchronous on purpose: in one Node process it is atomic. With a database, run
// the same steps in ONE transaction (and rely on the UNIQUE constraints across processes).

import { randomUUID } from "node:crypto";

export const AWAITING = "awaiting_payment";
export const PAID = "paid";
export const EXPIRED = "expired";

export const FULFILLED = "fulfilled"; // this call moved the order to paid and queued the fulfilment
export const DUPLICATE = "duplicate"; // this event was already processed
export const ALREADY_PAID = "already_paid"; // the order was already paid by another path
export const NEEDS_REVIEW = "needs_review"; // unknown order, or amount/currency/reference mismatch
export const LATE_PAYMENT = "late_payment"; // verified settlement for an order that expired here

export class OrderStore {
  #orders = new Map();
  #events = new Set();
  #outbox = new Map(); // order_id -> done
  #review = [];

  /** `expiresAt` (unix seconds) is YOUR deadline, not Eleven Pay's. `null` = never expires here. */
  createOrder(orderId, amount, currency = "KZT", { expiresAt = null } = {}) {
    if (this.#orders.has(orderId)) throw new Error("order exists");
    this.#orders.set(orderId, {
      amount,
      currency,
      status: AWAITING,
      idempotencyKey: null,
      reference: null,
      expiresAt,
      invoiceState: null,
    });
  }

  /** The order's Idempotency-Key, chosen and stored on first use. Call BEFORE the first create request. */
  idempotencyKeyFor(orderId) {
    const order = this.#must(orderId);
    order.idempotencyKey ??= randomUUID();
    return order.idempotencyKey;
  }

  /** The amount YOU recorded for the order: what you charge, never what a request claims. */
  amountOf(orderId) {
    return this.#must(orderId).amount;
  }

  attachReference(orderId, reference) {
    const order = this.#must(orderId);
    if (order.reference === null || order.reference === reference) order.reference = reference;
  }

  referenceOf(orderId) {
    return this.#orders.get(orderId)?.reference ?? null;
  }

  noteInvoiceState(orderId, invoiceState) {
    this.#must(orderId).invoiceState = invoiceState;
  }

  invoiceStateOf(orderId) {
    return this.#orders.get(orderId)?.invoiceState ?? null;
  }

  statusOf(orderId) {
    return this.#orders.get(orderId)?.status ?? null;
  }

  /**
   * Expire every UNPAID order whose deadline has passed; returns the order ids (sorted).
   * Only `awaiting_payment` orders move, so a paid order can never be expired. This does NOT cancel
   * anything at Eleven Pay: an invoice already sent stays payable there.
   */
  expireDue(now) {
    const due = [];
    for (const [orderId, order] of this.#orders) {
      if (order.status === AWAITING && order.expiresAt !== null && order.expiresAt <= now) due.push(orderId);
    }
    due.sort();
    for (const orderId of due) this.#orders.get(orderId).status = EXPIRED;
    return due;
  }

  /**
   * Apply a verified payment to its order exactly once. Used by the webhook handler AND the poller.
   * `honourLatePayment`: what to do with a verified payment for an order that already expired here.
   * false (default) records it for a human and returns LATE_PAYMENT; true fulfils the order.
   */
  applyPayment({ orderId, reference, amount, currency }, { eventId = null, honourLatePayment = false } = {}) {
    if (eventId !== null) {
      if (this.#events.has(eventId)) return DUPLICATE;
      this.#events.add(eventId);
    }
    const order = this.#orders.get(orderId);
    if (order === undefined) return this.#flag(eventId, orderId, "unknown_order");
    if (order.currency !== currency || !sameAmount(order.amount, amount)) {
      return this.#flag(eventId, orderId, "amount_or_currency_mismatch");
    }
    if (order.reference !== null && order.reference !== reference) {
      return this.#flag(eventId, orderId, "reference_mismatch");
    }
    if (order.status === EXPIRED && !honourLatePayment) {
      this.#flag(eventId, orderId, "late_payment_after_expiry");
      return LATE_PAYMENT;
    }
    if (order.status === PAID) {
      return order.reference === reference ? ALREADY_PAID : this.#flag(eventId, orderId, "paid_by_a_different_payment");
    }
    order.status = PAID; // the conditional update: only an awaiting (or, by policy, expired) order
    order.reference = reference;
    if (!this.#outbox.has(orderId)) this.#outbox.set(orderId, false);
    return FULFILLED;
  }

  pendingFulfilments() {
    return [...this.#outbox].filter(([, done]) => !done).map(([orderId]) => orderId).sort();
  }

  markFulfilled(orderId) {
    this.#outbox.set(orderId, true);
  }

  reviewReasons() {
    return this.#review.map((entry) => entry.reason);
  }

  /**
   * A plain-data snapshot that survives JSON. In production these are your database tables; this
   * lets a test or a demo move the same state between processes (see `fromState`).
   */
  exportState() {
    return {
      orders: [...this.#orders].map(([orderId, order]) => [orderId, { ...order }]),
      events: [...this.#events],
      outbox: [...this.#outbox],
      review: this.#review.map((entry) => ({ ...entry })),
    };
  }

  /** Rebuild a store from `exportState()`. Idempotency keys, references and event ids are kept. */
  static fromState(state) {
    const store = new OrderStore();
    for (const [orderId, order] of state.orders) store.#orders.set(orderId, { ...order });
    for (const eventId of state.events) store.#events.add(eventId);
    for (const [orderId, done] of state.outbox) store.#outbox.set(orderId, done);
    store.#review = state.review.map((entry) => ({ ...entry }));
    return store;
  }

  #flag(eventId, orderId, reason) {
    this.#review.push({ eventId, orderId, reason });
    return NEEDS_REVIEW;
  }

  #must(orderId) {
    const order = this.#orders.get(orderId);
    if (order === undefined) throw new Error(`unknown order ${orderId}`);
    return order;
  }
}

function sameAmount(stored, received) {
  // Both are decimal strings such as "1500.00"; compare as integers of tiyn, never as floats.
  const toTiyn = (text) => {
    const match = /^([0-9]+)(?:\.([0-9]{1,2}))?$/.exec(String(text));
    if (match === null) return null;
    return BigInt(match[1]) * 100n + BigInt((match[2] ?? "").padEnd(2, "0") || "0");
  };
  const a = toTiyn(stored);
  const b = toTiyn(received);
  return a !== null && b !== null && a === b;
}
