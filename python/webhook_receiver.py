"""A webhook receiver for Eleven Pay ``payment.succeeded`` events (standard library only).

Run it behind HTTPS (your reverse proxy terminates TLS; Eleven Pay only delivers to ``https://``
URLs on the default port, with a hostname, never an IP address, and never follows redirects).

Response policy, and why:

* bad or missing signature, or a stale timestamp  -> ``401``. Nothing is processed. Eleven Pay
  treats a 4xx as final, which is right for something that is not from Eleven Pay.
* verified, processed (or already processed)       -> ``200``. Eleven Pay stops retrying.
* verified but not about an order we can match     -> ``200`` and the event goes to a review queue.
  Failing it with a 4xx/5xx would not make the order appear, it would only burn retries.
* OUR failure (database down, bug)                 -> ``500``. Eleven Pay retries (up to 7 attempts
  over about 31 hours), and the event id makes the retry harmless.
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Callable, Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from order_store import LATE_PAYMENT, NEEDS_REVIEW, OrderStore, PaymentFact
from webhook_verify import SIGNATURE_HEADER, verify_signature

LOGGER = logging.getLogger("elevenpay.webhook")
EVENT_ID_HEADER = "X-ElevenPay-Event-Id"
MAX_BODY_BYTES = 1024 * 1024
WEBHOOK_PATH = "/webhooks/eleven-pay"


def handle_delivery(
    store: OrderStore,
    secret: str,
    headers: Mapping[str, str],
    raw_body: bytes,
    *,
    now: int,
    honour_late_payment: bool = False,
) -> tuple[int, str]:
    """Decide the response for one delivery. Returns ``(http_status, outcome)``.

    ``honour_late_payment`` is your policy for a verified payment on an order that already expired
    on your side: False records it for a human (``late_payment``), True fulfils it. The response is
    ``200`` either way: failing the delivery would not change what the customer paid.

    ``headers`` must be looked up case-insensitively by the caller's framework (HTTP header names
    are case-insensitive); here we normalize once.
    """
    lowered = {key.lower(): value for key, value in headers.items()}
    result = verify_signature(secret, lowered.get(SIGNATURE_HEADER.lower()), raw_body, now=now)
    if not result.valid:
        LOGGER.warning("webhook rejected: %s", result.reason)  # never log the body or the secret
        return 401, result.reason
    try:
        event = json.loads(raw_body.decode("utf-8"))
        event_type = event["type"]
        event_id = event["id"]
    except (UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError):
        return 400, "malformed_event"
    if event_type != "payment.succeeded":
        return 200, "ignored_event_type"  # new event types may be added: ignore what you don't use
    try:
        payment = event["data"]["payment"]
        fact = PaymentFact(
            order_id=str(payment["merchant_order_id"]),
            reference=str(payment["reference"]),
            amount=str(payment["amount"]),
            currency=str(payment["currency"]),
        )
        if payment["status"] != "succeeded":
            return 200, "ignored_status"
    except (KeyError, TypeError):
        return 400, "malformed_event"
    try:
        outcome = store.apply_payment(
            fact, event_id=str(event_id), honour_late_payment=honour_late_payment
        )
    except Exception:  # noqa: BLE001 - OUR failure: ask Eleven Pay to retry
        LOGGER.exception("webhook processing failed; Eleven Pay will retry")
        return 500, "processing_error"
    if outcome == NEEDS_REVIEW:
        LOGGER.error("payment event needs manual review (order %s)", fact.order_id)
    elif outcome == LATE_PAYMENT:
        LOGGER.error("verified payment for an expired order %s: refund or fulfil it", fact.order_id)
    return 200, outcome


def make_handler(
    store: OrderStore,
    secret: str,
    clock: Callable[[], float] = time.time,
    *,
    honour_late_payment: bool = False,
) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            if self.path != WEBHOOK_PATH:
                self._reply(404, "not_found")
                return
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length <= 0 or length > MAX_BODY_BYTES:
                self._reply(413 if length > MAX_BODY_BYTES else 400, "bad_length")
                return
            raw_body = self.rfile.read(length)  # RAW bytes: verified before anything parses them
            status, outcome = handle_delivery(
                store,
                secret,
                dict(self.headers.items()),
                raw_body,
                now=int(clock()),
                honour_late_payment=honour_late_payment,
            )
            self._reply(status, outcome)

        def _reply(self, status: int, outcome: str) -> None:
            body = json.dumps({"outcome": outcome}).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args: Any) -> None:  # keep access logs secret-free
            LOGGER.info("%s - %s", self.address_string(), fmt % args)

    return Handler


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    secret = os.environ["ELEVENPAY_WEBHOOK_SECRET"]  # shown once when you register the endpoint
    store = OrderStore(os.environ.get("ORDERS_DB", "orders.sqlite3"))
    port = int(os.environ.get("PORT", "8080"))
    honour_late = os.environ.get("ELEVENPAY_LATE_PAYMENT_POLICY", "review") == "fulfil"
    server = ThreadingHTTPServer(
        ("127.0.0.1", port), make_handler(store, secret, honour_late_payment=honour_late)
    )
    LOGGER.info("listening on 127.0.0.1:%d%s (put TLS in front of it)", port, WEBHOOK_PATH)
    server.serve_forever()


if __name__ == "__main__":
    main()
