"""A local demonstration of the whole merchant flow, with MOCK services only.

    python offline_demo.py

It starts, on 127.0.0.1 and ephemeral ports:

* ``MockElevenPay`` - a stand-in for the Eleven Pay Merchant API (``POST /v1/cashier/invoices``,
  ``GET /v1/cashier/invoices/{reference}``, idempotent creates) that signs and POSTs a
  ``payment.succeeded`` webhook exactly as Eleven Pay does. It is a TEACHING MOCK, not Eleven Pay,
  and there is no Kaspi anywhere in this program;
* the merchant's own webhook receiver - the kit's real ``make_handler``;

and drives them with the kit's real client, order store and ``CheckoutService``. No network beyond
loopback, no credential, no file written (the order store is in memory).

What it shows, in order: order -> invoice -> payer pays -> verified webhook -> order PAID; a double
click and a duplicate webhook that change nothing; a forged webhook that is rejected; a lost
response that is recovered with the same Idempotency-Key; and an order that expired locally before
the payer paid (a late payment that is recorded, not lost).

This proves how the merchant side behaves against the published contract. It does NOT prove that
Kaspi, Eleven Pay's live Cashier route or any real payment works.
"""

from __future__ import annotations

import json
import re
import secrets
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from checkout_service import AdapterSettings, CheckoutService
from eleven_pay_client import ElevenPayClient, TransportError, urllib_transport
from order_store import OrderStore
from send_test_webhook import build_event, post, sign
from webhook_receiver import WEBHOOK_PATH, make_handler

DEMO_KEY = "ep_live_DEMO_ONLY_NOT_A_CREDENTIAL"
DEMO_SECRET = "demo-only-webhook-secret"
_ALPHABET = "abcdefghijklmnopqrstuvwxyz234567"


class MockElevenPay:
    """The smallest faithful stand-in for the Merchant API contract (see the OpenAPI file)."""

    def __init__(self, webhook_url: str, now: Callable[[], float] = time.time) -> None:
        self.webhook_url = webhook_url
        self._now = now
        self.invoices: dict[str, dict[str, Any]] = {}
        self._by_key: dict[str, str] = {}
        self._by_order: dict[str, str] = {}
        self.events: dict[str, bytes] = {}
        self.drop_next_response = False  # simulate a lost answer AFTER the invoice was created
        self.creates = 0
        self._lock = threading.Lock()

    # -- the HTTP side -------------------------------------------------------------------------

    def handle(self, method: str, path: str, headers: Any, body: bytes) -> tuple[int, dict, bytes]:
        if headers.get("Authorization") != f"Bearer {DEMO_KEY}":
            return self._error(401, "invalid_api_key")
        if method == "POST" and path == "/v1/cashier/invoices":
            return self._create(headers, body)
        match = re.fullmatch(r"/v1/cashier/invoices/(ep1_[a-z2-7]{26})", path)
        if method == "GET" and match:
            invoice = self.invoices.get(match.group(1))
            return self._json(200, invoice) if invoice else self._error(404, "invoice_not_found")
        return self._error(404, "not_found")

    def _create(self, headers: Any, body: bytes) -> tuple[int, dict, bytes]:
        key = headers.get("Idempotency-Key")
        if not key:
            return self._error(400, "idempotency_key_required")
        request = json.loads(body)
        with self._lock:
            if key in self._by_key:
                return self._json(200, self.invoices[self._by_key[key]], replayed=True)
            if request["merchant_order_id"] in self._by_order:
                return self._error(409, "cashier_order_not_unique")
            reference = "ep1_" + "".join(secrets.choice(_ALPHABET) for _ in range(26))
            invoice = {
                "reference": reference,
                "merchant_order_id": request["merchant_order_id"],
                "status": "pending",
                "amount": request["amount"],
                "currency": request["currency"],
                "environment": "live",
                "created_at": "2026-11-02T10:00:00Z",
                "invoice_state": "queued",
                "payer_action": None,
                "settled": False,
            }
            self.invoices[reference] = invoice
            self._by_key[key] = reference
            self._by_order[request["merchant_order_id"]] = reference
            self.creates += 1
        return self._json(201, invoice, replayed=False)

    @staticmethod
    def _json(status: int, body: Any, *, replayed: bool | None = None) -> tuple[int, dict, bytes]:
        headers = {"Content-Type": "application/json"}
        if replayed is not None:
            headers["Idempotency-Replayed"] = "true" if replayed else "false"
        return status, headers, json.dumps(body).encode()

    @staticmethod
    def _error(status: int, code: str) -> tuple[int, dict, bytes]:
        body = {"error": {"code": code, "message": code}}
        return status, {"Content-Type": "application/json"}, json.dumps(body).encode()

    # -- the "world" side: what Eleven Pay's workers and the payer would do ----------------------

    def send_to_payer(self, reference: str) -> None:
        """The create worker pushed the invoice to the payer's Kaspi app."""
        self.invoices[reference].update(invoice_state="sent", payer_action="approve_in_kaspi_app")

    def make_ambiguous(self, reference: str) -> None:
        """The create worker could not tell whether Kaspi created it: OUTCOME_UNKNOWN."""
        self.invoices[reference].update(invoice_state="unknown", payer_action=None)

    def payer_pays(self, reference: str) -> None:
        """Simulated settlement. In the real system the poller and applier do this after Kaspi."""
        self.invoices[reference].update(status="succeeded", settled=True, payer_action=None)

    def notify(self, reference: str) -> bytes:
        """Sign and deliver ``payment.succeeded`` to the merchant. Returns the exact bytes sent."""
        invoice = self.invoices[reference]
        body = build_event(invoice["merchant_order_id"], invoice["amount"], reference)
        self.events[reference] = body
        post(self.webhook_url, DEMO_SECRET, body, timestamp=int(self._now()))
        return body


def _serve(handler: type[BaseHTTPRequestHandler]) -> tuple[ThreadingHTTPServer, int]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, int(server.server_address[1])


def _mock_handler(mock: MockElevenPay) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def _go(self, method: str) -> None:
            length = int(self.headers.get("Content-Length", "0") or 0)
            body = self.rfile.read(length) if length else b""
            status, headers, payload = mock.handle(method, self.path, self.headers, body)
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_POST(self) -> None:
            self._go("POST")

        def do_GET(self) -> None:
            self._go("GET")

        def log_message(self, fmt: str, *args: Any) -> None:
            return None

    return Handler


class _Clock:
    """Real time plus an offset, so the demo can skip 30 minutes without waiting."""

    def __init__(self) -> None:
        self.offset = 0.0

    def __call__(self) -> float:
        return time.time() + self.offset


def run_demo(say: Any = print) -> dict[str, Any]:
    """Run the scenario. Returns the final facts so a test can assert them."""
    clock = _Clock()
    store = OrderStore()

    # The merchant's receiver (the kit's own HTTP handler) is wired first: the mock needs its URL.
    receiver, receiver_port = _serve(
        make_handler(store, DEMO_SECRET, clock, honour_late_payment=False)
    )
    mock = MockElevenPay(f"http://127.0.0.1:{receiver_port}{WEBHOOK_PATH}", now=clock)
    api, api_port = _serve(_mock_handler(mock))

    settings = AdapterSettings(
        base_url=f"http://127.0.0.1:{api_port}",
        api_key=DEMO_KEY,
        webhook_secret=DEMO_SECRET,
        order_ttl_seconds=1800,
        poll_deadline_seconds=0.05,
    )
    lost = {"armed": False}

    def flaky(method: str, url: str, headers: Any, body: bytes | None, timeout: float) -> Any:
        result = urllib_transport(method, url, headers, body, timeout)
        if method == "POST" and lost["armed"]:
            lost["armed"] = False
            raise TransportError("the answer was lost on the way back (simulated)")
        return result

    service = CheckoutService(
        store,
        ElevenPayClient(
            settings.base_url, DEMO_KEY, transport=flaky, sleep=lambda _s: None, timeout=5
        ),
        settings,
        clock=clock,
    )
    phone = "+7 700 100 00 01"
    facts: dict[str, Any] = {}
    try:
        say("1. A customer buys course EDU-1001 (500 tenge). The merchant records the order first.")
        service.place_order("EDU-1001", 500)
        started = service.start_payment("EDU-1001", phone)
        say(f"   invoice requested -> {started.reference} (customer sees: {started.payer_step})")
        mock.send_to_payer(started.reference)
        step = service.refresh("EDU-1001")
        say(f"   Eleven Pay pushed it to Kaspi -> {step.outcome}/{step.payer_step}; unpaid")
        facts["unpaid_status"] = store.status_of("EDU-1001")

        say("2. The customer double-clicks: the SAME Idempotency-Key is replayed, no new invoice.")
        again = service.start_payment("EDU-1001", phone)
        facts["replayed"] = again.replayed
        facts["creates_after_double_click"] = mock.creates
        say(f"   replayed={again.replayed}, invoices created at Eleven Pay: {mock.creates}")

        say("3. The customer approves in the Kaspi app; Eleven Pay settles and sends the webhook.")
        mock.payer_pays(started.reference)
        body = mock.notify(started.reference)
        facts["paid_status"] = store.status_of("EDU-1001")
        facts["fulfilments"] = store.pending_fulfilments()
        say(
            f"   order EDU-1001 is now {facts['paid_status']}; "
            f"fulfilment queued: {facts['fulfilments']}"
        )

        say(
            "4. The same webhook arrives again (a retry) and a forged one arrives: nothing changes."
        )
        stamp = int(clock())
        headers = {"X-ElevenPay-Signature": f"t={stamp},v1={sign(DEMO_SECRET, stamp, body)}"}
        facts["duplicate"] = service.handle_webhook(headers, body)
        forged = {"X-ElevenPay-Signature": f"t={stamp},v1={sign('attacker-guess', stamp, body)}"}
        facts["forged"] = service.handle_webhook(forged, body)
        facts["fulfilments_after_replays"] = store.pending_fulfilments()
        say(
            f"   duplicate -> {facts['duplicate']}; forged -> {facts['forged']}; "
            f"fulfilments still {facts['fulfilments_after_replays']}"
        )

        say("5. A lost response: Eleven Pay created the invoice, the answer never came back.")
        service.place_order("EDU-1002", 500)
        lost["armed"] = True
        recovered = service.start_payment("EDU-1002", phone)  # the client retries with the SAME key
        facts["recovered_replayed"] = recovered.replayed
        facts["creates_total"] = mock.creates
        say(f"   recovered (replayed={recovered.replayed}); invoices at Eleven Pay: {mock.creates}")

        say("6. Kaspi cannot say if EDU-1005's invoice exists (unknown outcome): nothing re-sent.")
        service.place_order("EDU-1005", 500)
        unsure = service.start_payment("EDU-1005", phone)
        mock.make_ambiguous(unsure.reference)
        facts["ambiguous"] = service.refresh("EDU-1005").outcome
        replay = service.start_payment("EDU-1005", phone)
        facts["ambiguous_replayed"] = replay.replayed
        facts["creates_after_ambiguity"] = mock.creates
        say(
            f"   outcome={facts['ambiguous']}; asking again replays (replayed={replay.replayed}); "
            f"invoices at Eleven Pay: {mock.creates}"
        )

        say("7. A customer starts EDU-1003 but pays AFTER the merchant's 30-minute order deadline.")
        service.place_order("EDU-1003", 500)
        late = service.start_payment("EDU-1003", phone)
        mock.send_to_payer(late.reference)
        clock.offset += 1801
        facts["expired"] = service.expire_stale()
        mock.payer_pays(late.reference)
        mock.notify(late.reference)
        facts["late_status"] = store.status_of("EDU-1003")
        facts["late_review"] = store.review_reasons()
        say(
            f"   expired (unpaid at the deadline)={facts['expired']}; EDU-1003 then paid -> "
            f"it stays {facts['late_status']}, recorded for a human: {facts['late_review']}"
        )
    finally:
        api.shutdown()
        receiver.shutdown()
    say("Done. Every number above came from mock services on 127.0.0.1; nothing here proves Kaspi.")
    return facts


if __name__ == "__main__":
    import logging
    import sys

    logging.basicConfig(
        level=logging.WARNING, format="   [receiver] %(message)s", stream=sys.stdout
    )
    run_demo()
