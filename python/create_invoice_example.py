"""End-to-end sketch: take an order, push a Kaspi invoice, wait for the payer, fulfil once.

    ELEVENPAY_BASE_URL=https://pay.eleven.kz/api   # production
    ELEVENPAY_API_KEY=...                           # from your secret store, never a file in git
    python create_invoice_example.py SHOP-10432 1500 "+7 700 123 45 67"

Invoices are accepted once your organization has connected its Kaspi Cashier in the cabinet
(otherwise the request is refused, e.g. ``cashier_not_authorized``). There is NO Cashier sandbox:
a live key creates a REAL Kaspi invoice for real money.
"""

from __future__ import annotations

import os
import sys

from eleven_pay_client import (
    ApiError,
    ElevenPayClient,
    RateLimited,
    ResponseFormatError,
    TransportError,
    format_tenge_amount,
    payer_step,
    strip_phone_formatting,
)
from order_store import ALREADY_PAID, FULFILLED, OrderStore, PaymentFact

MESSAGES = {  # your UI strings: translate these keys
    "sending_request": "Sending the payment request to Kaspi...",
    "approve_in_kaspi": "Open the Kaspi app and approve the payment request.",
    "paid": "Paid. Thank you!",
    "not_sent": "We could not send the request. Please try again with a new order.",
    "unconfirmed": "We could not confirm the request. Check the Kaspi app before paying again.",
    "rate_limited": "Too many requests for this phone number. Please try again later.",
}


def pay_order(client: ElevenPayClient, store: OrderStore, order_id: str, phone_raw: str) -> str:
    amount = store.amount_of(order_id)  # from YOUR order, never from the browser
    # 1. The key is chosen and stored BEFORE the first request, and reused for every retry.
    key = store.idempotency_key_for(order_id)
    try:
        invoice = client.create_invoice(
            merchant_order_id=order_id,
            amount=amount,
            customer_phone=strip_phone_formatting(phone_raw),
            idempotency_key=key,
        )
    except (TransportError, ResponseFormatError):
        # We do not know whether it was created. Do NOT make a new key: call again later with the
        # SAME key (an order retry job does exactly that).
        return "unconfirmed"
    except RateLimited as error:
        if error.after_ambiguous_attempt:
            return "unconfirmed"  # an earlier attempt may have created it: same key, later
        # Nothing was created. error.retry_at is the earliest time to call again with the SAME key.
        sys.stderr.write(f"rate limited until {error.retry_at}\n")
        return "rate_limited"
    except ApiError as error:
        sys.stderr.write(f"refused: {error.status} {error.code}\n")
        return "unconfirmed" if error.after_ambiguous_attempt else "not_sent"
    store.attach_reference(order_id, invoice.reference)

    # 2. Poll politely. The webhook is the authority; polling only improves the page. There is
    #    nothing to wait for if the create response (or a replay of it) already settled the matter.
    if invoice.status != "succeeded" and invoice.invoice_state in ("not_sent", "unknown"):
        return payer_step(invoice)
    final, outcome = client.wait_for_payment(invoice.reference)
    if invoice.status == "succeeded":  # a replay of a payment that was already paid
        final, outcome = invoice, "paid"
    if outcome == "paid" and final is not None:
        # 3. Polling and the webhook both go through the SAME conditional update: one fulfilment.
        result = store.apply_payment(
            PaymentFact(order_id, final.reference, final.amount, final.currency)
        )
        # Anything but fulfilled/already-paid (an amount or reference mismatch) goes to a human.
        return "paid" if result in (FULFILLED, ALREADY_PAID) else "unconfirmed"
    return payer_step(final) if final is not None else "unconfirmed"


def main(argv: list[str]) -> int:
    order_id, amount, phone = argv[1], argv[2], argv[3]
    store = OrderStore(os.environ.get("ORDERS_DB", ":memory:"))
    store.create_order(order_id, format_tenge_amount(amount))
    client = ElevenPayClient(os.environ["ELEVENPAY_BASE_URL"], os.environ["ELEVENPAY_API_KEY"])
    step = pay_order(client, store, order_id, phone)
    sys.stdout.write(MESSAGES.get(step, step) + "\n")
    return 0 if step == "paid" else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
