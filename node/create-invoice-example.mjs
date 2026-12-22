// End-to-end sketch: take an order, push a Kaspi invoice, wait for the payer, fulfil once.
//
//   ELEVENPAY_BASE_URL=https://pay.eleven.kz/api   # production
//   ELEVENPAY_API_KEY=...                           # from your server's secret store, never a file in git
//   node create-invoice-example.mjs SHOP-10432 1500 "+7 700 123 45 67"
//
// Invoices are accepted once your organization has connected its Kaspi Cashier in the cabinet
// (otherwise the request is refused, e.g. `cashier_not_authorized`). There is NO Cashier sandbox:
// a live key creates a REAL Kaspi invoice for real money.

import { pathToFileURL } from "node:url";

import { ApiError, ElevenPayClient, RateLimited, ResponseFormatError, TransportError, formatTengeAmount, payerStep, stripPhoneFormatting } from "./elevenpay-client.mjs";
import { ALREADY_PAID, FULFILLED, OrderStore } from "./order-store.mjs";

export const MESSAGES = {
  sending_request: "Sending the payment request to Kaspi...",
  approve_in_kaspi: "Open the Kaspi app and approve the payment request.",
  paid: "Paid. Thank you!",
  not_sent: "We could not send the request. Please try again with a new order.",
  unconfirmed: "We could not confirm the request. Check the Kaspi app before paying again.",
  rate_limited: "Too many requests for this phone number. Please try again later.",
};

export async function payOrder(client, store, orderId, phoneRaw) {
  const amount = store.amountOf(orderId); // from YOUR order, never from the browser
  // 1. The key is chosen and stored BEFORE the first request, and reused for every retry.
  const idempotencyKey = store.idempotencyKeyFor(orderId);
  let invoice;
  try {
    invoice = await client.createInvoice({
      merchantOrderId: orderId,
      amount,
      customerPhone: stripPhoneFormatting(phoneRaw),
      idempotencyKey,
    });
  } catch (error) {
    // No usable answer: we do not know whether it was created. Call again later with the SAME key.
    if (error instanceof TransportError || error instanceof ResponseFormatError) return "unconfirmed";
    if (error instanceof RateLimited) {
      if (error.afterAmbiguousAttempt) return "unconfirmed"; // an earlier attempt may have created it: same key, later
      // Nothing was created. error.retryAt is the earliest time to call again with the SAME key.
      console.error(`rate limited until ${error.retryAt}`);
      return "rate_limited";
    }
    if (error instanceof ApiError) {
      console.error(`refused: ${error.status} ${error.code}`);
      return error.afterAmbiguousAttempt ? "unconfirmed" : "not_sent";
    }
    throw error;
  }
  store.attachReference(orderId, invoice.reference);

  // 2. Poll politely. The webhook is the authority; polling only improves the page.
  let final = invoice;
  let outcome = "paid";
  if (invoice.status !== "succeeded") {
    if (invoice.invoice_state === "not_sent" || invoice.invoice_state === "unknown") return payerStep(invoice);
    ({ invoice: final, outcome } = await client.waitForPayment(invoice.reference));
  }
  if (outcome === "paid" && final !== null) {
    // 3. Polling and the webhook both go through the SAME conditional update: one fulfilment.
    const result = store.applyPayment({ orderId, reference: final.reference, amount: final.amount, currency: final.currency });
    // Anything but fulfilled/already-paid (an amount or reference mismatch) goes to a human.
    return result === FULFILLED || result === ALREADY_PAID ? "paid" : "unconfirmed";
  }
  return final === null ? "unconfirmed" : payerStep(final);
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const [orderId, amount, phone] = process.argv.slice(2);
  const store = new OrderStore();
  store.createOrder(orderId, formatTengeAmount(amount));
  const client = new ElevenPayClient(process.env.ELEVENPAY_BASE_URL, process.env.ELEVENPAY_API_KEY);
  const step = await payOrder(client, store, orderId, phone);
  console.log(MESSAGES[step] ?? step);
  process.exitCode = step === "paid" ? 0 : 1;
}
