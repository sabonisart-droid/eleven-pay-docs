"""Tests for the reusable checkout adapter. Standard library only:  python -m unittest -v

Offline: a fake transport stands in for Eleven Pay. They pin the rules the adapter exists for:
``paid`` only from a verified settlement, an order deadline that is YOURS, a late payment that is
never lost, and an ambiguous create that is never answered with a new Idempotency-Key.
"""

from __future__ import annotations

import json
import unittest

from checkout_service import (
    AdapterSettings,
    CheckoutService,
    OrderNotPayable,
    ReconciliationError,
    SettingsError,
    StartUncertain,
    build_service,
)
from eleven_pay_client import ApiError, ElevenPayClient, InputError, TransportError
from order_store import LATE_PAYMENT, NEEDS_REVIEW, OrderStore
from send_test_webhook import sign
from test_examples import BASE, KEY, REFERENCE, FakeTransport, error_json, invoice_json

SECRET = "adapter-test-secret-public"
T0 = 1_790_000_000
PHONE = "+7 700 123 45 67"


class Clock:
    def __init__(self, now: float = T0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def settings(**overrides: object) -> AdapterSettings:
    values: dict[str, object] = {
        "base_url": BASE,
        "api_key": KEY,
        "webhook_secret": SECRET,
        "order_ttl_seconds": 1800,
    }
    values.update(overrides)
    return AdapterSettings(**values)  # type: ignore[arg-type]


def service(
    transport: FakeTransport, *, clock: Clock | None = None, **overrides: object
) -> tuple[CheckoutService, OrderStore, Clock]:
    clock = clock or Clock()
    store = OrderStore()
    client = ElevenPayClient(
        BASE, KEY, transport=transport, sleep=lambda _s: None, random_fraction=lambda: 0.5
    )
    return CheckoutService(store, client, settings(**overrides), clock=clock), store, clock


def webhook(
    order: str = "SHOP-1", *, event: str = "evt_1", amount: str = "1500.00", t: int = T0
) -> tuple:
    body = json.dumps(
        {
            "id": event,
            "type": "payment.succeeded",
            "schema_version": 1,
            "created_at": "2026-11-02T10:05:00Z",
            "data": {
                "payment": {
                    "reference": REFERENCE,
                    "merchant_order_id": order,
                    "status": "succeeded",
                    "amount": amount,
                    "currency": "KZT",
                    "created_at": "2026-11-02T10:00:00Z",
                }
            },
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return {"X-ElevenPay-Signature": f"t={t},v1={sign(SECRET, t, body)}"}, body


SENT = invoice_json(invoice_state="sent", payer_action="approve_in_kaspi_app")
PAID_BODY = invoice_json(status="succeeded", invoice_state="sent", settled=True)


class SettingsTests(unittest.TestCase):
    ENV = {
        "ELEVENPAY_BASE_URL": BASE,
        "ELEVENPAY_API_KEY": KEY,
        "ELEVENPAY_WEBHOOK_SECRET": SECRET,
    }

    def test_defaults_and_overrides_come_from_the_environment(self) -> None:
        s = AdapterSettings.from_env({**self.ENV, "ELEVENPAY_ORDER_TTL_SECONDS": "900"})
        self.assertEqual(
            (s.base_url, s.order_ttl_seconds, s.late_payment_policy), (BASE, 900, "review")
        )
        s = AdapterSettings.from_env({**self.ENV, "ELEVENPAY_LATE_PAYMENT_POLICY": "fulfil"})
        self.assertEqual(s.late_payment_policy, "fulfil")

    def test_there_is_no_default_host_and_no_default_credential(self) -> None:
        for missing in self.ENV:
            env = {k: v for k, v in self.ENV.items() if k != missing}
            with self.assertRaises(SettingsError, msg=missing):
                AdapterSettings.from_env(env)

    def test_bad_values_are_refused_before_anything_is_sent(self) -> None:
        for bad in (
            {"ELEVENPAY_BASE_URL": "http://shop.example/api"},
            {"ELEVENPAY_ORDER_TTL_SECONDS": "5"},
            {"ELEVENPAY_ORDER_TTL_SECONDS": "soon"},
            {"ELEVENPAY_POLL_DEADLINE_SECONDS": "0"},
            {"ELEVENPAY_LATE_PAYMENT_POLICY": "ignore"},
        ):
            with self.assertRaises(SettingsError, msg=bad):
                AdapterSettings.from_env({**self.ENV, **bad})

    def test_the_repr_never_carries_a_secret(self) -> None:
        text = repr(settings())
        self.assertNotIn(KEY, text)
        self.assertNotIn(SECRET, text)
        self.assertIn("<redacted>", text)

    def test_build_service_wires_the_client_from_the_base_url(self) -> None:
        built = build_service(self.ENV, store=OrderStore())
        self.assertIsInstance(built, CheckoutService)


class StartPaymentTests(unittest.TestCase):
    def test_the_amount_and_deadline_are_yours_and_the_phone_is_cleaned(self) -> None:
        transport = FakeTransport((201, {}, invoice_json()))
        svc, store, clock = service(transport)
        self.assertEqual(svc.place_order("SHOP-1", 1500), "1500.00")
        result = svc.start_payment("SHOP-1", PHONE)
        self.assertEqual(
            (result.reference, result.payer_step, result.replayed),
            (REFERENCE, "sending_request", False),
        )
        sent = json.loads(transport.calls[0]["body"])
        self.assertEqual((sent["amount"], sent["customer_phone"]), ("1500.00", "77001234567"))
        self.assertEqual(store.reference_of("SHOP-1"), REFERENCE)
        self.assertEqual(store.invoice_state_of("SHOP-1"), "queued")
        self.assertEqual(clock.now, T0)  # nothing here moved the clock

    def test_a_fractional_amount_is_refused_and_nothing_is_recorded(self) -> None:
        svc, store, _ = service(FakeTransport())
        with self.assertRaises(InputError):
            svc.place_order("SHOP-1", "1500.50")
        self.assertIsNone(store.status_of("SHOP-1"))

    def test_the_same_key_is_used_for_every_call_for_the_order(self) -> None:
        transport = FakeTransport(
            (201, {}, invoice_json()),
            (200, {"Idempotency-Replayed": "true"}, invoice_json()),
        )
        svc, _, _ = service(transport)
        svc.place_order("SHOP-1", 1500)
        first = svc.start_payment("SHOP-1", PHONE)
        again = svc.start_payment("SHOP-1", PHONE)
        self.assertEqual(
            (first.reference, again.reference, again.replayed), (REFERENCE, REFERENCE, True)
        )
        keys = {c["headers"]["Idempotency-Key"] for c in transport.calls}
        self.assertEqual(len(keys), 1)

    def test_an_unknown_paid_or_expired_order_cannot_start(self) -> None:
        svc, store, clock = service(FakeTransport((201, {}, invoice_json())))
        with self.assertRaises(OrderNotPayable) as unknown:
            svc.start_payment("NOPE", PHONE)
        self.assertEqual(unknown.exception.reason, "unknown_order")
        svc.place_order("SHOP-1", 1500)
        clock.now = T0 + 1800  # the deadline itself counts as expired
        with self.assertRaises(OrderNotPayable) as expired:
            svc.start_payment("SHOP-1", PHONE)
        self.assertEqual(expired.exception.reason, "expired")
        self.assertEqual(store.status_of("SHOP-1"), "expired")

    def test_no_answer_is_uncertain_and_a_later_retry_reuses_the_same_key(self) -> None:
        lost = FakeTransport(*[TransportError("timeout")] * 4)
        svc, store, _ = service(lost)
        svc.place_order("SHOP-1", 1500)
        with self.assertRaises(StartUncertain):
            svc.start_payment("SHOP-1", PHONE)
        self.assertEqual(store.invoice_state_of("SHOP-1"), "unknown")
        self.assertEqual(store.status_of("SHOP-1"), "awaiting_payment")
        later = FakeTransport((200, {"Idempotency-Replayed": "true"}, invoice_json()))
        svc2 = CheckoutService(
            store,
            ElevenPayClient(BASE, KEY, transport=later, sleep=lambda _s: None),
            settings(),
            clock=Clock(),
        )
        self.assertTrue(svc2.start_payment("SHOP-1", PHONE).replayed)
        keys = {c["headers"]["Idempotency-Key"] for c in lost.calls + later.calls}
        self.assertEqual(keys, {store.idempotency_key_for("SHOP-1")})

    def test_a_refusal_from_eleven_pay_surfaces_and_leaves_the_order_unpaid(self) -> None:
        svc, store, _ = service(FakeTransport((409, {}, error_json("cashier_order_not_unique"))))
        svc.place_order("SHOP-1", 1500)
        with self.assertRaises(ApiError) as refused:
            svc.start_payment("SHOP-1", PHONE)
        self.assertEqual(refused.exception.code, "cashier_order_not_unique")
        self.assertEqual(store.status_of("SHOP-1"), "awaiting_payment")
        self.assertEqual(store.pending_fulfilments(), [])


class RefreshTests(unittest.TestCase):
    def started(
        self, *script: object, **overrides: object
    ) -> tuple[CheckoutService, OrderStore, Clock]:
        svc, store, clock = service(FakeTransport((201, {}, invoice_json()), *script), **overrides)
        svc.place_order("SHOP-1", 1500)
        svc.start_payment("SHOP-1", PHONE)
        return svc, store, clock

    def test_a_pending_invoice_is_not_a_payment(self) -> None:
        svc, store, _ = self.started((200, {}, SENT))
        result = svc.refresh("SHOP-1")
        self.assertEqual((result.outcome, result.payer_step), ("awaiting", "approve_in_kaspi"))
        self.assertEqual(store.status_of("SHOP-1"), "awaiting_payment")
        self.assertEqual(store.pending_fulfilments(), [])

    def test_a_verified_settlement_pays_once_and_a_second_read_changes_nothing(self) -> None:
        svc, store, _ = self.started((200, {}, PAID_BODY), (200, {}, PAID_BODY))
        self.assertEqual(svc.refresh("SHOP-1").outcome, "paid")
        self.assertEqual(svc.refresh("SHOP-1").outcome, "already_paid")
        self.assertEqual(store.pending_fulfilments(), ["SHOP-1"])

    def test_succeeded_without_confirmed_settlement_is_not_acted_on(self) -> None:
        unsettled = invoice_json(status="succeeded", invoice_state="sent", settled=False)
        svc, store, _ = self.started((200, {}, unsettled))
        self.assertEqual(svc.refresh("SHOP-1").outcome, "awaiting")
        self.assertEqual(store.status_of("SHOP-1"), "awaiting_payment")

    def test_not_sent_and_unknown_are_reported_and_never_paid(self) -> None:
        svc, store, _ = self.started(
            (200, {}, invoice_json(invoice_state="not_sent")),
            (200, {}, invoice_json(invoice_state="unknown")),
        )
        self.assertEqual(svc.refresh("SHOP-1").outcome, "not_sent")
        self.assertEqual(svc.refresh("SHOP-1").outcome, "unconfirmed")
        self.assertEqual(store.invoice_state_of("SHOP-1"), "unknown")
        self.assertEqual(store.status_of("SHOP-1"), "awaiting_payment")

    def test_an_invoice_for_another_order_changes_nothing(self) -> None:
        other = invoice_json(merchant_order_id="SHOP-2", status="succeeded", settled=True)
        svc, store, _ = self.started((200, {}, other))
        with self.assertRaises(ReconciliationError):
            svc.refresh("SHOP-1")
        self.assertEqual(store.status_of("SHOP-1"), "awaiting_payment")

    def test_a_wrong_amount_goes_to_review_not_to_paid(self) -> None:
        wrong = invoice_json(status="succeeded", settled=True, amount="1.00")
        svc, store, _ = self.started((200, {}, wrong))
        self.assertEqual(svc.refresh("SHOP-1").outcome, "needs_review")
        self.assertEqual(store.status_of("SHOP-1"), "awaiting_payment")
        self.assertEqual(store.review_reasons(), ["amount_or_currency_mismatch"])

    def test_an_order_with_no_invoice_has_nothing_to_refresh(self) -> None:
        svc, _, _ = service(FakeTransport())
        svc.place_order("SHOP-1", 1500)
        self.assertEqual(svc.refresh("SHOP-1").outcome, "no_invoice")
        self.assertEqual(svc.await_payment("SHOP-1").outcome, "no_invoice")


class DeadlineAndLatePaymentTests(unittest.TestCase):
    def test_only_unpaid_orders_past_the_deadline_expire(self) -> None:
        svc, store, clock = service(FakeTransport((201, {}, invoice_json())))
        svc.place_order("OLD", 1500)
        svc.place_order("PAID", 1500)
        store.apply_payment(
            __import__("order_store").PaymentFact("PAID", "ep1_" + "b" * 26, "1500.00", "KZT")
        )
        clock.now = T0 + 1799
        self.assertEqual(svc.expire_stale(), [])
        clock.now = T0 + 1800
        self.assertEqual(svc.expire_stale(), ["OLD"])
        self.assertEqual(store.status_of("PAID"), "paid")
        self.assertEqual(svc.expire_stale(), [])  # idempotent

    def test_a_late_verified_payment_is_recorded_for_a_human_and_not_fulfilled(self) -> None:
        svc, store, clock = service(FakeTransport((201, {}, invoice_json())))
        svc.place_order("SHOP-1", 1500)
        svc.start_payment("SHOP-1", PHONE)
        clock.now = T0 + 2000
        svc.expire_stale()
        headers, body = webhook(t=T0 + 2000)
        self.assertEqual(svc.handle_webhook(headers, body), (200, LATE_PAYMENT))
        self.assertEqual(svc.handle_webhook(headers, body), (200, "duplicate"))
        self.assertEqual(store.status_of("SHOP-1"), "expired")
        self.assertEqual(store.pending_fulfilments(), [])
        self.assertEqual(store.review_reasons(), ["late_payment_after_expiry"])

    def test_a_late_payment_found_by_polling_is_treated_the_same_way(self) -> None:
        svc, store, clock = service(FakeTransport((201, {}, invoice_json()), (200, {}, PAID_BODY)))
        svc.place_order("SHOP-1", 1500)
        svc.start_payment("SHOP-1", PHONE)
        clock.now = T0 + 2000
        self.assertEqual(svc.refresh("SHOP-1").outcome, "late_payment")
        self.assertEqual(store.status_of("SHOP-1"), "expired")
        self.assertEqual(store.review_reasons(), ["late_payment_after_expiry"])

    def test_the_fulfil_policy_ships_a_late_paid_order_exactly_once(self) -> None:
        svc, store, clock = service(
            FakeTransport((201, {}, invoice_json()), (200, {}, PAID_BODY)),
            late_payment_policy="fulfil",
        )
        svc.place_order("SHOP-1", 1500)
        svc.start_payment("SHOP-1", PHONE)
        clock.now = T0 + 2000
        headers, body = webhook(t=T0 + 2000)
        self.assertEqual(svc.handle_webhook(headers, body), (200, "fulfilled"))
        self.assertEqual(svc.handle_webhook(headers, body), (200, "duplicate"))
        self.assertEqual(svc.refresh("SHOP-1").outcome, "already_paid")
        self.assertEqual(store.status_of("SHOP-1"), "paid")
        self.assertEqual(store.pending_fulfilments(), ["SHOP-1"])
        self.assertEqual(store.review_reasons(), [])

    def test_a_payment_before_the_deadline_wins_over_a_later_expiry(self) -> None:
        svc, store, clock = service(FakeTransport((201, {}, invoice_json())))
        svc.place_order("SHOP-1", 1500)
        svc.start_payment("SHOP-1", PHONE)
        headers, body = webhook()
        self.assertEqual(svc.handle_webhook(headers, body), (200, "fulfilled"))
        clock.now = T0 + 99999
        self.assertEqual(svc.expire_stale(), [])
        self.assertEqual(store.status_of("SHOP-1"), "paid")


class WebhookTests(unittest.TestCase):
    def test_a_forged_or_stale_delivery_never_reaches_the_store(self) -> None:
        svc, store, clock = service(FakeTransport((201, {}, invoice_json())))
        svc.place_order("SHOP-1", 1500)
        svc.start_payment("SHOP-1", PHONE)
        headers, body = webhook()
        forged = {"X-ElevenPay-Signature": f"t={T0},v1={sign('not-the-secret', T0, body)}"}
        self.assertEqual(svc.handle_webhook(forged, body)[0], 401)
        self.assertEqual(svc.handle_webhook(headers, body.replace(b"1500.00", b"1.00"))[0], 401)
        clock.now = T0 + 3600
        self.assertEqual(svc.handle_webhook(headers, body), (401, "timestamp_out_of_tolerance"))
        self.assertEqual(store.status_of("SHOP-1"), "awaiting_payment")
        self.assertEqual(store.pending_fulfilments(), [])

    def test_an_event_for_an_unknown_order_is_acknowledged_and_reviewed(self) -> None:
        svc, store, _ = service(FakeTransport())
        headers, body = webhook(order="OTHER-SHOP-ORDER")
        self.assertEqual(svc.handle_webhook(headers, body), (200, NEEDS_REVIEW))
        self.assertEqual(store.review_reasons(), ["unknown_order"])


if __name__ == "__main__":
    unittest.main()
