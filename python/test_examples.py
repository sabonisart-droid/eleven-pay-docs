"""Tests for the Python example kit. Standard library only:  python -m unittest -v

They run entirely offline (a fake transport stands in for Eleven Pay) and check the behaviours the
integration depends on: required Idempotency-Key reuse, whole-tenge validation, safe retries and
polling, verified webhooks, replay protection, and no duplicate fulfilment.
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from decimal import Decimal
from pathlib import Path

from create_invoice_example import pay_order
from eleven_pay_client import (
    ApiError,
    ElevenPayClient,
    ElevenPayError,
    InputError,
    RateLimited,
    ResponseFormatError,
    TransportError,
    format_tenge_amount,
    payer_step,
    strip_phone_formatting,
    validate_idempotency_key,
    validate_order_id,
    validate_phone,
)
from order_store import (
    ALREADY_PAID,
    DUPLICATE,
    FULFILLED,
    NEEDS_REVIEW,
    OrderStore,
    PaymentFact,
)
from webhook_receiver import handle_delivery
from webhook_verify import verify_signature

VECTORS = json.loads(
    (Path(__file__).resolve().parents[1] / "test-vectors" / "webhook-vectors.json").read_text(
        encoding="utf-8"
    )
)
REFERENCE = "ep1_" + "a" * 26
BASE = "https://pay.eleven.kz/api"
KEY = "ep_live_KEYID_SECRET"  # a placeholder, not a credential


def invoice_json(**overrides: object) -> bytes:
    body = {
        "reference": REFERENCE,
        "merchant_order_id": "SHOP-1",
        "status": "pending",
        "amount": "1500.00",
        "currency": "KZT",
        "environment": "live",
        "created_at": "2026-11-02T10:00:00Z",
        "invoice_state": "queued",
        "payer_action": None,
        "settled": False,
    }
    body.update(overrides)
    return json.dumps(body).encode()


def error_json(code: str) -> bytes:
    return json.dumps({"error": {"code": code, "message": "m"}}).encode()


class FakeTransport:
    """Scripted responses; an Exception in the script is raised instead of returned."""

    def __init__(self, *script: object) -> None:
        self.script = list(script)
        self.calls: list[dict] = []

    def __call__(self, method, url, headers, body, timeout):  # noqa: ANN001
        self.calls.append(
            {
                "method": method,
                "url": url,
                "headers": dict(headers),
                "body": body,
                "timeout": timeout,
            }
        )
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item  # type: ignore[return-value]


def client_with(transport: FakeTransport, sleeps: list[float] | None = None) -> ElevenPayClient:
    return ElevenPayClient(
        BASE,
        KEY,
        transport=transport,
        sleep=(sleeps.append if sleeps is not None else (lambda _s: None)),
        random_fraction=lambda: 0.5,
    )


CREATE_ARGS = {
    "merchant_order_id": "SHOP-1",
    "amount": 1500,
    "customer_phone": "7700123456",
    "idempotency_key": "11111111-2222-3333-4444-555555555555",
}


class InputValidationTests(unittest.TestCase):
    def test_whole_tenge_is_formatted_with_two_decimals(self) -> None:
        for value in (1500, "1500", "1500.00", "1500.0", Decimal("1500"), Decimal("1500.00")):
            self.assertEqual(format_tenge_amount(value), "1500.00", value)

    def test_fractions_zero_negative_floats_and_junk_are_refused_not_rounded(self) -> None:
        for value in ("100.50", "0.01", 0, "0", -5, "-5", "1e3", " 15", "", "abc", 1500.0, True):
            with self.assertRaises(InputError, msg=repr(value)):
                format_tenge_amount(value)  # type: ignore[arg-type]
        with self.assertRaises(InputError):
            format_tenge_amount(Decimal("100.5"))
        with self.assertRaises(InputError):
            format_tenge_amount(10**17)  # 18 digits

    def test_phone_is_cleaned_of_presentation_only_and_never_guessed(self) -> None:
        self.assertEqual(strip_phone_formatting("+7 (700) 123-45-67"), "77001234567")
        self.assertEqual(strip_phone_formatting("8 700 123 45 67"), "87001234567")  # not "fixed"
        for bad in ("abc", "12345", "7" * 16, "", "+7700123456a"):
            with self.assertRaises(InputError, msg=bad):
                validate_phone(strip_phone_formatting(bad))

    def test_order_id_and_idempotency_key_shapes(self) -> None:
        validate_order_id("SHOP-10432_a.b:c")
        for bad in ("", "has space", "x" * 101, "é"):
            with self.assertRaises(InputError):
                validate_order_id(bad)
        validate_idempotency_key("a" * 255)
        for bad in ("", "has space", "a" * 256, "tab\tkey"):
            with self.assertRaises(InputError):
                validate_idempotency_key(bad)


class CreateInvoiceTests(unittest.TestCase):
    def test_request_is_exactly_the_documented_contract(self) -> None:
        transport = FakeTransport((201, {"Idempotency-Replayed": "false"}, invoice_json()))
        invoice = client_with(transport).create_invoice(**CREATE_ARGS)
        [call] = transport.calls
        self.assertEqual((call["method"], call["url"]), ("POST", f"{BASE}/v1/cashier/invoices"))
        self.assertEqual(call["headers"]["Authorization"], f"Bearer {KEY}")
        self.assertEqual(call["headers"]["Idempotency-Key"], CREATE_ARGS["idempotency_key"])
        self.assertEqual(call["headers"]["Content-Type"], "application/json")
        self.assertEqual(
            json.loads(call["body"]),
            {
                "amount": "1500.00",
                "currency": "KZT",
                "merchant_order_id": "SHOP-1",
                "customer_phone": "7700123456",
            },
        )
        self.assertEqual((invoice.reference, invoice.replayed), (REFERENCE, False))

    def test_an_input_error_sends_nothing(self) -> None:
        transport = FakeTransport()
        with self.assertRaises(InputError):
            client_with(transport).create_invoice(**{**CREATE_ARGS, "amount": "100.50"})
        self.assertEqual(transport.calls, [])

    def test_replay_is_reported_and_is_the_same_payment(self) -> None:
        transport = FakeTransport((200, {"idempotency-replayed": "true"}, invoice_json()))
        invoice = client_with(transport).create_invoice(**CREATE_ARGS)
        self.assertTrue(invoice.replayed)  # header names are case-insensitive

    def test_retries_use_the_same_key_and_honour_retry_after(self) -> None:
        sleeps: list[float] = []
        transport = FakeTransport(
            (503, {"Retry-After": "7"}, error_json("service_unavailable")),
            TransportError("timeout"),
            (201, {}, invoice_json()),
        )
        invoice = client_with(transport, sleeps).create_invoice(**CREATE_ARGS)
        self.assertEqual(invoice.reference, REFERENCE)
        keys = {call["headers"]["Idempotency-Key"] for call in transport.calls}
        self.assertEqual(keys, {CREATE_ARGS["idempotency_key"]})  # ONE key across every attempt
        self.assertEqual(len(transport.calls), 3)
        self.assertGreaterEqual(sleeps[0], 7)  # Retry-After lengthens the wait

    def test_ambiguous_transport_failure_is_surfaced_never_papered_over(self) -> None:
        transport = FakeTransport(*[TransportError("timeout")] * 3)
        with self.assertRaises(TransportError):
            client_with(transport).create_invoice(**CREATE_ARGS, max_attempts=3)
        keys = {call["headers"]["Idempotency-Key"] for call in transport.calls}
        self.assertEqual(len(keys), 1)

    def test_definite_refusals_are_never_retried(self) -> None:
        for status, code in (
            (401, "invalid_api_key"),
            (403, "forbidden"),
            (409, "idempotency_conflict"),
            (409, "cashier_order_not_unique"),
            (409, "cashier_live_disabled"),
            (422, "amount_not_whole_tenge"),
        ):
            transport = FakeTransport((status, {}, error_json(code)))
            with self.assertRaises(ApiError) as caught:
                client_with(transport).create_invoice(**CREATE_ARGS)
            self.assertEqual((caught.exception.status, caught.exception.code), (status, code))
            self.assertEqual(len(transport.calls), 1, code)

    def test_fastapi_validation_body_is_not_mistaken_for_the_error_envelope(self) -> None:
        body = json.dumps({"detail": [{"type": "string_pattern_mismatch", "loc": ["body", "x"]}]})
        transport = FakeTransport((422, {}, body.encode()))
        with self.assertRaises(ApiError) as caught:
            client_with(transport).create_invoice(**CREATE_ARGS)
        self.assertEqual(caught.exception.code, "validation_error")

    def test_the_key_never_appears_in_repr_or_errors(self) -> None:
        client = client_with(FakeTransport((401, {}, error_json("invalid_api_key"))))
        self.assertNotIn(KEY, repr(client))
        with self.assertRaises(ApiError) as caught:
            client.create_invoice(**CREATE_ARGS)
        self.assertNotIn(KEY, str(caught.exception))

    def test_plain_http_and_empty_keys_are_refused(self) -> None:
        with self.assertRaises(InputError):
            ElevenPayClient("http://pay.eleven.kz/api", KEY)
        with self.assertRaises(InputError):
            ElevenPayClient(BASE, "")


class PayerStepTests(unittest.TestCase):
    def step(self, **fields: object) -> str:
        from eleven_pay_client import Invoice

        return payer_step(Invoice.from_json(json.loads(invoice_json(**fields))))

    def test_what_to_show_in_each_state(self) -> None:
        self.assertEqual(self.step(), "sending_request")
        self.assertEqual(self.step(invoice_state="sending"), "sending_request")
        self.assertEqual(
            self.step(invoice_state="sent", payer_action="approve_in_kaspi_app"), "approve_in_kaspi"
        )
        self.assertEqual(self.step(invoice_state="not_sent"), "not_sent")
        self.assertEqual(self.step(invoice_state="unknown"), "unconfirmed")
        self.assertEqual(self.step(status="succeeded", invoice_state="sent"), "paid")

    def test_unrecognized_values_fail_closed(self) -> None:
        self.assertEqual(self.step(invoice_state="something_new"), "unconfirmed")
        # "sent" without the payer action is NOT a reason to tell the payer to open Kaspi.
        self.assertEqual(self.step(invoice_state="sent", payer_action=None), "unconfirmed")


class PollingTests(unittest.TestCase):
    def poll(self, transport: FakeTransport, **kwargs: object):  # noqa: ANN202
        ticks = iter(range(0, 10_000, 1))
        client = client_with(transport)
        return client.wait_for_payment(REFERENCE, clock=lambda: float(next(ticks)), **kwargs)  # type: ignore[arg-type]

    def ok(self, **fields: object) -> tuple[int, dict, bytes]:
        return 200, {}, invoice_json(**fields)

    def test_returns_paid_when_the_payment_succeeds(self) -> None:
        transport = FakeTransport(
            self.ok(invoice_state="sent", payer_action="approve_in_kaspi_app"),
            self.ok(status="succeeded", invoice_state="sent", settled=True),
        )
        invoice, outcome = self.poll(transport)
        self.assertEqual((outcome, invoice.status), ("paid", "succeeded"))  # type: ignore[union-attr]

    def test_stops_on_states_that_will_not_change_by_waiting(self) -> None:
        self.assertEqual(self.poll(FakeTransport(self.ok(invoice_state="not_sent")))[1], "not_sent")
        self.assertEqual(
            self.poll(FakeTransport(self.ok(invoice_state="unknown")))[1], "unconfirmed"
        )

    def test_timeout_means_not_paid_yet_not_failed(self) -> None:
        transport = FakeTransport(
            *[self.ok(invoice_state="sent", payer_action="approve_in_kaspi_app")] * 50
        )
        invoice, outcome = self.poll(transport, deadline_seconds=20)
        self.assertEqual(outcome, "timeout")
        self.assertEqual(invoice.status, "pending")  # type: ignore[union-attr]

    def test_transient_errors_are_tolerated_a_wrong_reference_is_not(self) -> None:
        transport = FakeTransport(
            (503, {}, error_json("service_unavailable")),
            TransportError("timeout"),
            self.ok(status="succeeded"),
        )
        self.assertEqual(self.poll(transport)[1], "paid")
        with self.assertRaises(ApiError) as caught:
            self.poll(FakeTransport((404, {}, error_json("invoice_not_found"))))
        self.assertEqual(caught.exception.status, 404)

    def test_gives_up_after_too_many_consecutive_errors(self) -> None:
        from eleven_pay_client import ElevenPayError

        transport = FakeTransport(*[TransportError("down")] * 20)
        with self.assertRaises(ElevenPayError):
            self.poll(transport, max_consecutive_errors=3)

    def test_a_rate_limit_lengthens_the_wait(self) -> None:
        sleeps: list[float] = []
        transport = FakeTransport(
            (429, {"Retry-After": "40"}, error_json("rate_limited")), self.ok(status="succeeded")
        )
        client = client_with(transport, sleeps)
        ticks = iter(range(0, 10_000))
        client.wait_for_payment(REFERENCE, clock=lambda: float(next(ticks)))
        self.assertGreaterEqual(max(sleeps), 40)

    def test_a_malformed_reference_is_refused_before_any_request(self) -> None:
        transport = FakeTransport()
        with self.assertRaises(InputError):
            client_with(transport).get_invoice("../../etc/passwd")
        self.assertEqual(transport.calls, [])


class MalformedResponseTests(unittest.TestCase):
    """A 2xx answer that is not the documented invoice is never read as a success (finding P1)."""

    CANARY = "CANARY-9f3a-NOT-IN-ANY-MESSAGE"

    @staticmethod
    def body(*, omit: tuple[str, ...] = (), **overrides: object) -> bytes:
        data = json.loads(invoice_json())
        data.update(overrides)
        for name in omit:
            data.pop(name, None)
        return json.dumps(data).encode()

    def malformed_bodies(self) -> list[tuple[str, bytes]]:
        canary = self.CANARY
        return [
            ("settled is the text false", self.body(settled="false")),
            ("settled is the text true", self.body(settled="true", status="succeeded")),
            ("settled is a number", self.body(settled=1)),
            ("settled is null", self.body(settled=None)),
            ("settled is a canary text", self.body(settled=canary)),
            ("settled is missing", self.body(omit=("settled",))),
            ("status is a list", self.body(status=["succeeded"], settled=True)),
            ("status is a number", self.body(status=7)),
            ("status is null", self.body(status=None)),
            ("status is a canary list", self.body(status=[canary])),
            ("amount is a number", self.body(amount=1500)),
            ("amount has no decimals", self.body(amount="1500")),
            ("amount has one decimal", self.body(amount="1500.5")),
            ("amount is negative", self.body(amount="-5.00")),
            ("amount is a canary text", self.body(amount=canary)),
            ("reference is too short", self.body(reference="ep1_short")),
            ("reference is a number", self.body(reference=7)),
            ("reference has capitals", self.body(reference="ep1_" + "A" * 26)),
            ("merchant_order_id is a number", self.body(merchant_order_id=7)),
            ("merchant_order_id is missing", self.body(omit=("merchant_order_id",))),
            ("payer_action is a number", self.body(payer_action=7)),
            ("payer_action is a list", self.body(payer_action=[canary])),
            ("payer_action is missing", self.body(omit=("payer_action",))),
            ("currency is a list", self.body(currency=["KZT"])),
            ("environment is null", self.body(environment=None)),
            ("created_at is a number", self.body(created_at=1790000000)),
            ("invoice_state is a list", self.body(invoice_state=["sent"])),
            ("invoice_state is null", self.body(invoice_state=None)),
            ("body is a list", b"[]"),
            ("body is null", b"null"),
            ("body is a string", b'"text"'),
            ("body is a number", b"123"),
            ("body is not json", b"<html>gateway</html>"),
            ("body is empty", b""),
        ]

    def test_a_malformed_read_is_refused_and_never_applied(self) -> None:
        for label, raw in self.malformed_bodies():
            with self.subTest(label):
                transport = FakeTransport((200, {}, raw))
                with self.assertRaises(ResponseFormatError) as caught:
                    client_with(transport).get_invoice(REFERENCE)
                self.assertNotIn(self.CANARY, str(caught.exception))
                self.assertIsInstance(caught.exception, ElevenPayError)

    def test_a_malformed_create_answer_is_refused_without_a_retry_or_a_new_key(self) -> None:
        for label, raw in self.malformed_bodies():
            for status in (200, 201):
                with self.subTest(label, status=status):
                    transport = FakeTransport((status, {}, raw), (status, {}, invoice_json()))
                    with self.assertRaises(ResponseFormatError) as caught:
                        client_with(transport).create_invoice(**CREATE_ARGS)
                    self.assertNotIn(self.CANARY, str(caught.exception))
                    # One request only: the caller decides to retry LATER with the SAME key.
                    self.assertEqual(len(transport.calls), 1)

    def test_only_200_and_201_carry_an_invoice(self) -> None:
        transport = FakeTransport((409, {}, error_json("cashier_order_not_unique")))
        with self.assertRaises(ApiError):
            client_with(transport).create_invoice(**CREATE_ARGS)

    def test_a_different_reference_is_not_the_invoice_that_was_asked_for(self) -> None:
        other = "ep1_" + "c" * 26
        raw = invoice_json(reference=other, status="succeeded", settled=True)
        with self.assertRaises(ResponseFormatError):
            client_with(FakeTransport((200, {}, raw))).get_invoice(REFERENCE)

    def test_an_unrecognized_state_is_kept_but_never_means_paid_or_approve(self) -> None:
        raw = invoice_json(invoice_state="future_state", status="future_status")
        invoice = client_with(FakeTransport((200, {}, raw))).get_invoice(REFERENCE)
        self.assertEqual(
            (invoice.invoice_state, invoice.status, invoice.settled),
            ("future_state", "future_status", False),
        )
        self.assertEqual(payer_step(invoice), "unconfirmed")

    def test_the_documented_shapes_are_accepted_with_exact_types(self) -> None:
        sent = invoice_json(invoice_state="sent", payer_action="approve_in_kaspi_app")
        paid = invoice_json(status="succeeded", invoice_state="sent", settled=True)
        client = client_with(FakeTransport((200, {}, sent), (200, {}, paid)))
        self.assertEqual(client.get_invoice(REFERENCE).payer_action, "approve_in_kaspi_app")
        done = client.get_invoice(REFERENCE)
        self.assertIs(done.settled, True)
        self.assertEqual(done.merchant_order_id, "SHOP-1")

    def test_polling_does_not_swallow_a_malformed_answer_as_a_transient_error(self) -> None:
        transport = FakeTransport((200, {}, self.body(settled="true", status="succeeded")))
        ticks = iter(range(0, 10_000))
        with self.assertRaises(ResponseFormatError):
            client_with(transport).wait_for_payment(REFERENCE, clock=lambda: float(next(ticks)))


class RateLimitPolicyTests(unittest.TestCase):
    """429 is a typed deferral: never waited out, never shortened, never retried by the client."""

    NOW = 1_790_000_000.5  # fractional on purpose: retry_at is rounded UP

    def limited(self, retry_after: str | None, code: str = "payer_rate_limited") -> tuple:
        headers = {} if retry_after is None else {"Retry-After": retry_after}
        return 429, headers, error_json(code)

    def client(
        self, transport: FakeTransport, sleeps: list[float] | None = None
    ) -> ElevenPayClient:
        return ElevenPayClient(
            BASE,
            KEY,
            transport=transport,
            sleep=(sleeps.append if sleeps is not None else (lambda _s: None)),
            random_fraction=lambda: 0.5,
            wall_clock=lambda: self.NOW,
        )

    def test_a_429_is_a_deferral_with_the_validated_retry_time_and_is_not_retried(self) -> None:
        sleeps: list[float] = []
        transport = FakeTransport(self.limited("3600"), (201, {}, invoice_json()))
        with self.assertRaises(RateLimited) as caught:
            self.client(transport, sleeps).create_invoice(**CREATE_ARGS)
        error = caught.exception
        self.assertEqual(
            (
                error.status,
                error.code,
                error.retry_after,
                error.retry_at,
                error.retry_after_rejected,
                error.after_ambiguous_attempt,
            ),
            (429, "payer_rate_limited", 3600, "2026-09-21T15:13:21Z", False, False),
        )
        self.assertIsInstance(error, ApiError)  # existing `except ApiError` handlers still catch it
        self.assertEqual((len(transport.calls), sleeps), (1, []))  # no wait, no retry

    def test_a_later_explicit_retry_reuses_the_same_key_and_order(self) -> None:
        transport = FakeTransport(self.limited("60"), (201, {}, invoice_json()))
        client = self.client(transport)
        with self.assertRaises(RateLimited):
            client.create_invoice(**CREATE_ARGS)
        invoice = client.create_invoice(**CREATE_ARGS)  # the caller's explicit decision
        self.assertEqual(invoice.merchant_order_id, "SHOP-1")
        first, second = transport.calls
        self.assertEqual(first["headers"]["Idempotency-Key"], CREATE_ARGS["idempotency_key"])
        self.assertEqual(first["headers"]["Idempotency-Key"], second["headers"]["Idempotency-Key"])
        self.assertEqual(first["body"], second["body"])

    def test_retry_after_is_validated_and_a_bad_value_is_rejected_not_guessed(self) -> None:
        good = {"0": 0, "30": 30, " 30 ": 30, "31536000": 31536000}
        for raw, seconds in good.items():
            with self.subTest(raw):
                with self.assertRaises(RateLimited) as caught:
                    self.client(FakeTransport(self.limited(raw))).create_invoice(**CREATE_ARGS)
                self.assertEqual(
                    (caught.exception.retry_after, caught.exception.retry_after_rejected),
                    (seconds, False),
                )
        bad = [
            "abc", "-5", "1.5", "", "   ", "1e3", "+5", "0x10", "31536001", "9999999999",
            "Wed, 21 Oct 2026 07:28:00 GMT", "\u0663", "5 seconds", "5,5",
        ]  # fmt: skip
        for raw in bad:
            with self.subTest(raw):
                with self.assertRaises(RateLimited) as caught:
                    self.client(FakeTransport(self.limited(raw))).create_invoice(**CREATE_ARGS)
                error = caught.exception
                self.assertEqual(
                    (error.retry_after, error.retry_at, error.retry_after_rejected),
                    (None, None, True),
                )

    def test_a_429_without_retry_after_has_no_invented_wait(self) -> None:
        with self.assertRaises(RateLimited) as caught:
            self.client(FakeTransport(self.limited(None, "rate_limited"))).create_invoice(
                **CREATE_ARGS
            )
        error = caught.exception
        self.assertEqual(
            (error.code, error.retry_after, error.retry_at, error.retry_after_rejected),
            ("rate_limited", None, None, False),
        )

    def test_a_retry_after_is_never_shortened_and_a_long_one_stops_the_call(self) -> None:
        sleeps: list[float] = []
        transport = FakeTransport(
            (503, {"Retry-After": "7"}, error_json("service_unavailable")),
            (201, {}, invoice_json()),
        )
        self.client(transport, sleeps).create_invoice(**CREATE_ARGS)
        self.assertEqual(sleeps, [7])  # exactly the provider's period, not a capped or jittered one
        sleeps.clear()
        transport = FakeTransport(
            (503, {"Retry-After": "3600"}, error_json("service_unavailable")),
            (201, {}, invoice_json()),
        )
        with self.assertRaises(ApiError) as caught:
            self.client(transport, sleeps).create_invoice(**CREATE_ARGS)
        self.assertNotIsInstance(caught.exception, RateLimited)  # a 503 is not a rate limit
        self.assertEqual(
            (caught.exception.retry_after, len(transport.calls), sleeps), (3600, 1, [])
        )

    def test_a_429_after_an_unanswered_attempt_is_an_unknown_outcome_not_a_clean_deferral(
        self,
    ) -> None:
        for first in (TransportError("lost"), (503, {}, error_json("service_unavailable"))):
            with self.subTest(type(first).__name__):
                sleeps: list[float] = []
                transport = FakeTransport(first, self.limited("3600"))
                with self.assertRaises(RateLimited) as caught:
                    self.client(transport, sleeps).create_invoice(**CREATE_ARGS)
                self.assertTrue(caught.exception.after_ambiguous_attempt)
                self.assertEqual(len(transport.calls), 2)
                keys = {c["headers"]["Idempotency-Key"] for c in transport.calls}
                self.assertEqual(keys, {CREATE_ARGS["idempotency_key"]})

    def test_polling_waits_a_fitting_retry_after_exactly_and_defers_the_rest(self) -> None:
        def poll(transport: FakeTransport, sleeps: list[float]) -> object:
            ticks = iter(range(0, 10_000))
            return self.client(transport, sleeps).wait_for_payment(
                REFERENCE, clock=lambda: float(next(ticks))
            )

        sleeps: list[float] = []
        fits = FakeTransport(
            self.limited("40", "rate_limited"), (200, {}, invoice_json(status="succeeded"))
        )
        self.assertEqual(poll(fits, sleeps)[1], "paid")  # type: ignore[index]
        self.assertGreaterEqual(max(sleeps), 40)
        for raw in ("3600", "garbage"):
            with self.subTest(raw):
                sleeps = []
                transport = FakeTransport(self.limited(raw, "rate_limited"))
                with self.assertRaises(RateLimited) as caught:
                    poll(transport, sleeps)
                self.assertEqual(
                    (len(transport.calls), sleeps), (1, [])
                )  # no sleeping, no hammering
                self.assertEqual(caught.exception.retry_after_rejected, raw == "garbage")

    def test_error_text_is_bounded_and_secret_free(self) -> None:
        hostile = {"error": {"code": "Bad Code!", "message": "line\x00\nbreak " + "x" * 500}}
        raw = json.dumps(hostile).encode()
        with self.assertRaises(ApiError) as caught:
            self.client(FakeTransport((409, {}, raw))).create_invoice(**CREATE_ARGS)
        error = caught.exception
        self.assertEqual(error.code, "unknown_error")
        self.assertLessEqual(len(error.message), 200)
        self.assertTrue(error.message.isprintable())
        for text in (str(error), repr(self.client(FakeTransport()))):
            self.assertNotIn(KEY, text)
            self.assertNotIn(CREATE_ARGS["customer_phone"], text)


class WebhookVectorTests(unittest.TestCase):
    def test_every_vector_from_the_production_signing_code(self) -> None:
        self.assertGreaterEqual(len(VECTORS["cases"]), 15)
        for case in VECTORS["cases"]:
            result = verify_signature(
                case["secret"],
                case["signature_header"],
                case["body"].encode("utf-8"),
                now=case["now"],
                tolerance=VECTORS["tolerance_seconds"],
            )
            self.assertEqual(
                (result.valid, result.reason),
                (case["expected"]["valid"], case["expected"]["reason"]),
                case["name"],
            )


def fact(
    order_id: str = "SHOP-1", amount: str = "1500.00", reference: str = REFERENCE
) -> PaymentFact:
    return PaymentFact(order_id, reference, amount, "KZT")


class StoreTests(unittest.TestCase):
    def store(self, path: str = ":memory:") -> OrderStore:
        store = OrderStore(path)
        store.create_order("SHOP-1", "1500.00")
        return store

    def test_the_idempotency_key_is_chosen_once_and_never_changes(self) -> None:
        store = self.store()
        first = store.idempotency_key_for("SHOP-1")
        self.assertEqual({store.idempotency_key_for("SHOP-1") for _ in range(5)}, {first})

    def test_one_event_delivered_twice_fulfils_once(self) -> None:
        store = self.store()
        self.assertEqual(store.apply_payment(fact(), event_id="evt_1"), FULFILLED)
        self.assertEqual(store.apply_payment(fact(), event_id="evt_1"), DUPLICATE)
        self.assertEqual(store.pending_fulfilments(), ["SHOP-1"])

    def test_polling_and_webhook_in_either_order_fulfil_once(self) -> None:
        for first_is_poll in (True, False):
            store = self.store()
            order = [(None), ("evt_1")] if first_is_poll else [("evt_1"), (None)]
            outcomes = [store.apply_payment(fact(), event_id=event) for event in order]
            self.assertEqual(outcomes[0], FULFILLED)
            self.assertEqual(outcomes[1], ALREADY_PAID)
            self.assertEqual(store.pending_fulfilments(), ["SHOP-1"])

    def test_a_different_event_for_an_already_paid_order_does_not_fulfil_again(self) -> None:
        store = self.store()
        store.apply_payment(fact(), event_id="evt_1")
        self.assertEqual(store.apply_payment(fact(), event_id="evt_2"), ALREADY_PAID)
        self.assertEqual(store.pending_fulfilments(), ["SHOP-1"])

    def test_mismatches_go_to_review_and_never_mark_paid(self) -> None:
        for bad, reason in (
            (fact(amount="1.00"), "amount_or_currency_mismatch"),
            (PaymentFact("SHOP-1", REFERENCE, "1500.00", "USD"), "amount_or_currency_mismatch"),
            (fact(order_id="NOPE"), "unknown_order"),
        ):
            store = self.store()
            self.assertEqual(store.apply_payment(bad, event_id="evt_x"), NEEDS_REVIEW)
            self.assertEqual(store.review_reasons(), [reason])
            self.assertEqual(store.status_of("SHOP-1"), "awaiting_payment")
            self.assertEqual(store.pending_fulfilments(), [])

    def test_a_second_payment_reference_for_the_same_order_needs_review(self) -> None:
        store = self.store()
        store.attach_reference("SHOP-1", REFERENCE)
        other = fact(reference="ep1_" + "b" * 26)
        self.assertEqual(store.apply_payment(other, event_id="evt_9"), NEEDS_REVIEW)
        self.assertEqual(store.pending_fulfilments(), [])

    def test_concurrent_deliveries_of_the_same_event_fulfil_once(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = self.store(str(Path(directory) / "orders.sqlite3"))
            outcomes: list[str] = []
            gate = threading.Barrier(8)

            def worker() -> None:
                gate.wait()
                outcomes.append(store.apply_payment(fact(), event_id="evt_race"))

            threads = [threading.Thread(target=worker) for _ in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual(outcomes.count(FULFILLED), 1)
            self.assertEqual(outcomes.count(DUPLICATE), 7)
            self.assertEqual(store.pending_fulfilments(), ["SHOP-1"])
            store.close()


class ReceiverTests(unittest.TestCase):
    SECRET = "receiver-test-secret-public"

    def delivery(
        self,
        *,
        event_id: str = "evt_1",
        amount: str = "1500.00",
        order: str = "SHOP-1",
        t: int = 1_790_000_000,
        secret: str | None = None,
    ) -> tuple[dict, bytes]:
        from send_test_webhook import sign

        body = json.dumps(
            {
                "id": event_id,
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
        header = f"t={t},v1={sign(secret or self.SECRET, t, body)}"
        return {"x-elevenpay-signature": header, "Content-Type": "application/json"}, body

    def make(self) -> OrderStore:
        store = OrderStore()
        store.create_order("SHOP-1", "1500.00")
        return store

    def test_a_genuine_event_is_fulfilled_once_and_redelivery_is_harmless(self) -> None:
        store = self.make()
        headers, body = self.delivery()
        now = 1_790_000_005
        self.assertEqual(
            handle_delivery(store, self.SECRET, headers, body, now=now), (200, FULFILLED)
        )
        self.assertEqual(
            handle_delivery(store, self.SECRET, headers, body, now=now), (200, DUPLICATE)
        )
        self.assertEqual(store.pending_fulfilments(), ["SHOP-1"])

    def test_unauthentic_requests_change_nothing(self) -> None:
        store = self.make()
        headers, body = self.delivery(secret="not-the-secret")
        self.assertEqual(
            handle_delivery(store, self.SECRET, headers, body, now=1_790_000_005)[0], 401
        )
        self.assertEqual(handle_delivery(store, self.SECRET, {}, body, now=1_790_000_005)[0], 401)
        tampered = body.replace(b"1500.00", b"1.00")
        good_headers, _ = self.delivery()
        self.assertEqual(
            handle_delivery(store, self.SECRET, good_headers, tampered, now=1_790_000_005)[0], 401
        )
        self.assertEqual(store.pending_fulfilments(), [])

    def test_a_captured_delivery_replayed_later_is_rejected_before_the_store(self) -> None:
        store = self.make()
        headers, body = self.delivery()
        status, outcome = handle_delivery(
            store, self.SECRET, headers, body, now=1_790_000_000 + 3600
        )
        self.assertEqual((status, outcome), (401, "timestamp_out_of_tolerance"))
        self.assertEqual(store.status_of("SHOP-1"), "awaiting_payment")

    def test_a_retry_with_a_fresh_signature_is_accepted_once(self) -> None:
        # Eleven Pay re-signs each attempt, so the same event arrives with a new t and signature.
        store = self.make()
        first_headers, body = self.delivery(t=1_790_000_000)
        retry_headers, _ = self.delivery(t=1_790_001_000)
        self.assertEqual(
            handle_delivery(store, self.SECRET, first_headers, body, now=1_790_000_001)[1],
            FULFILLED,
        )
        self.assertEqual(
            handle_delivery(store, self.SECRET, retry_headers, body, now=1_790_001_001)[1],
            DUPLICATE,
        )

    def test_header_names_are_case_insensitive(self) -> None:
        store = self.make()
        headers, body = self.delivery()
        shouting = {key.upper(): value for key, value in headers.items()}
        self.assertEqual(
            handle_delivery(store, self.SECRET, shouting, body, now=1_790_000_005)[0], 200
        )

    def test_unmatched_orders_and_wrong_amounts_are_acknowledged_but_never_fulfilled(self) -> None:
        for kwargs in ({"order": "UNKNOWN"}, {"amount": "1.00"}):
            store = self.make()
            headers, body = self.delivery(**kwargs)
            status, outcome = handle_delivery(store, self.SECRET, headers, body, now=1_790_000_005)
            self.assertEqual((status, outcome), (200, NEEDS_REVIEW))
            self.assertEqual(store.pending_fulfilments(), [])

    def test_other_event_types_are_ignored_not_failed(self) -> None:
        from send_test_webhook import sign

        body = json.dumps({"id": "evt_r", "type": "refund.succeeded", "data": {}}).encode()
        headers = {
            "X-ElevenPay-Signature": f"t=1790000000,v1={sign(self.SECRET, 1_790_000_000, body)}"
        }
        self.assertEqual(
            handle_delivery(self.make(), self.SECRET, headers, body, now=1_790_000_001),
            (200, "ignored_event_type"),
        )

    def test_our_own_failure_asks_eleven_pay_to_retry(self) -> None:
        class Broken(OrderStore):
            def apply_payment(self, *args, **kwargs):  # noqa: ANN002, ANN003, ANN201
                raise RuntimeError("database is down")

        headers, body = self.delivery()
        status, outcome = handle_delivery(Broken(), self.SECRET, headers, body, now=1_790_000_005)
        self.assertEqual((status, outcome), (500, "processing_error"))


class EndToEndOrderTests(unittest.TestCase):
    def test_pay_order_persists_one_key_and_marks_paid_once(self) -> None:
        store = OrderStore()
        store.create_order("SHOP-1", "1500.00")
        transport = FakeTransport(
            (201, {}, invoice_json()),
            (200, {}, invoice_json(invoice_state="sent", payer_action="approve_in_kaspi_app")),
            (200, {}, invoice_json(status="succeeded", invoice_state="sent", settled=True)),
        )
        client = client_with(transport)
        self.assertEqual(pay_order(client, store, "SHOP-1", "+7 700 123 45 67"), "paid")
        self.assertEqual(store.status_of("SHOP-1"), "paid")
        self.assertEqual(store.pending_fulfilments(), ["SHOP-1"])
        self.assertEqual(json.loads(transport.calls[0]["body"])["customer_phone"], "77001234567")

    def test_a_lost_response_is_retried_later_with_the_same_key(self) -> None:
        store = OrderStore()
        store.create_order("SHOP-1", "1500.00")
        lost = FakeTransport(*[TransportError("timeout")] * 4)
        self.assertEqual(pay_order(client_with(lost), store, "SHOP-1", "7700123456"), "unconfirmed")
        again = FakeTransport(
            (200, {"Idempotency-Replayed": "true"}, invoice_json(invoice_state="not_sent"))
        )
        pay_order(client_with(again), store, "SHOP-1", "7700123456")
        self.assertEqual(
            {c["headers"]["Idempotency-Key"] for c in lost.calls + again.calls},
            {store.idempotency_key_for("SHOP-1")},
        )


if __name__ == "__main__":
    unittest.main()
