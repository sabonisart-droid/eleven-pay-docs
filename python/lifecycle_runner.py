"""Run the shared merchant lifecycle vectors against the Python ``CheckoutService``.

    python lifecycle_runner.py        # prints the full transcript as JSON (for the parity test)

The same vectors (``../test-vectors/lifecycle-vectors.json``) are run by the Node.js twin
(``../node/lifecycle-runner.mjs``). Every ``expect`` in a vector must hold, and ``test_parity.py``
also requires the two transcripts to be IDENTICAL, so the two adapters cannot drift apart.
Offline: a scripted transport stands in for Eleven Pay; nothing is sent anywhere.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from checkout_service import (
    AdapterSettings,
    CheckoutService,
    OrderNotPayable,
)
from eleven_pay_client import ApiError, ElevenPayClient, TransportError
from order_store import OrderStore
from send_test_webhook import sign

VECTORS_PATH = Path(__file__).resolve().parents[1] / "test-vectors" / "lifecycle-vectors.json"


class VectorFailure(AssertionError):
    """A vector's expectation did not hold."""


class Clock:
    def __init__(self, now: float) -> None:
        self.now = float(now)

    def __call__(self) -> float:
        return self.now


class ScriptedTransport:
    """Eleven Pay, scripted per step. Records every request; refuses an unscripted one."""

    def __init__(self, reference: str, base_url: str) -> None:
        self.reference = reference
        self.base_url = base_url
        self.queue: list[dict[str, Any]] = []
        self.posts: list[dict[str, str]] = []
        self.order_default = ""

    def __call__(
        self, method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float
    ) -> Any:
        if method == "POST":
            sent = json.loads(body or b"{}")
            self.posts.append(
                {"order": sent["merchant_order_id"], "key": headers.get("Idempotency-Key", "")}
            )
        if not self.queue:
            raise VectorFailure(f"unscripted {method} {url}")
        spec = self.queue.pop(0)
        if spec.get("transport_error"):
            raise TransportError("scripted transport failure")
        if "error" in spec:
            payload: dict[str, Any] = {"error": {"code": spec["error"], "message": spec["error"]}}
        else:
            payload = {
                "reference": self.reference,
                "merchant_order_id": self.order_default,
                "status": "pending",
                "amount": "1500.00",
                "currency": "KZT",
                "environment": "live",
                "created_at": "2026-11-02T10:00:00Z",
                "invoice_state": "queued",
                "payer_action": None,
                "settled": False,
            }
            payload.update(spec.get("invoice", {}))
            for field in spec.get("omit", []):
                payload.pop(field, None)
        out_headers: dict[str, str] = {}
        if "replayed" in spec:
            out_headers["Idempotency-Replayed"] = "true" if spec["replayed"] else "false"
        if "retry_after" in spec:
            out_headers["Retry-After"] = spec["retry_after"]
        body = spec["raw"].encode() if "raw" in spec else json.dumps(payload).encode()
        return int(spec["status"]), out_headers, body


class Shop:
    def __init__(
        self, name: str, constants: Mapping[str, Any], settings: Mapping[str, Any], clock: Clock
    ) -> None:
        service = constants["services"][name]
        self.name = name
        self.reference = service["reference"]
        self.secret = service["webhook_secret"]
        self.transport = ScriptedTransport(self.reference, constants["base_url"])
        self.store = OrderStore()
        self.client = ElevenPayClient(
            constants["base_url"],
            service["api_key"],
            transport=self.transport,
            sleep=lambda _s: None,
            random_fraction=lambda: 0.5,
            wall_clock=clock,
        )
        self.settings = AdapterSettings(
            base_url=constants["base_url"],
            api_key=service["api_key"],
            webhook_secret=self.secret,
            order_ttl_seconds=settings["order_ttl_seconds"],
            poll_deadline_seconds=settings["poll_deadline_seconds"],
            late_payment_policy=settings["late_payment_policy"],
        )
        self.service = CheckoutService(self.store, self.client, self.settings, clock=clock)
        self.orders: list[str] = []


def _error_name(error: BaseException) -> str:
    if isinstance(error, ApiError):
        return f"ApiError:{error.status}:{error.code}"
    if isinstance(error, OrderNotPayable):
        return f"OrderNotPayable:{error.reason}"
    return type(error).__name__


def _event_body(order: str, event: str, amount: str, reference: str) -> bytes:
    payload = {
        "id": event,
        "type": "payment.succeeded",
        "schema_version": 1,
        "created_at": "2026-11-02T10:05:00Z",
        "data": {
            "payment": {
                "reference": reference,
                "merchant_order_id": order,
                "status": "succeeded",
                "amount": amount,
                "currency": "KZT",
                "created_at": "2026-11-02T10:00:00Z",
            }
        },
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()


def run_scenario(scenario: Mapping[str, Any], constants: Mapping[str, Any]) -> dict[str, Any]:
    settings = {**constants["default_settings"], **scenario.get("settings", {})}
    clock = Clock(constants["t0"])
    shops = {name: Shop(name, constants, settings, clock) for name in constants["services"]}
    refs = {"ref_a": shops["a"].reference, "ref_b": shops["b"].reference}
    labelled: dict[str, tuple[str, bytes]] = {}
    transcript: list[dict[str, Any]] = []

    def fail(index: int, step: Mapping[str, Any], why: str) -> VectorFailure:
        return VectorFailure(f"{scenario['name']} step {index} ({step['do']}): {why}")

    for index, step in enumerate(scenario["steps"]):
        kind = step["do"]
        shop = shops[step.get("service", "a")]
        order = step.get("order", "")
        shop.transport.order_default = order
        shop.transport.queue = list(step.get("responses", []))
        if order and order not in shop.orders and kind == "place_order":
            shop.orders.append(order)
        result: dict[str, Any] = {}
        error: str | None = None
        try:
            if kind == "place_order":
                result = {"amount": shop.service.place_order(order, step["amount"])}
            elif kind == "start_payment":
                started = shop.service.start_payment(order, step["phone"])
                result = {
                    "payer_step": started.payer_step,
                    "replayed": started.replayed,
                    "reference": _symbolic(started.reference, refs),
                }
            elif kind in ("refresh", "await"):
                if kind == "refresh":
                    got = shop.service.refresh(order)
                else:
                    shop.settings = AdapterSettings(  # per-step poll deadline, same credentials
                        base_url=shop.settings.base_url,
                        api_key=shop.settings.api_key,
                        webhook_secret=shop.settings.webhook_secret,
                        order_ttl_seconds=shop.settings.order_ttl_seconds,
                        poll_deadline_seconds=step.get(
                            "poll_deadline_seconds", settings["poll_deadline_seconds"]
                        ),
                        late_payment_policy=shop.settings.late_payment_policy,
                    )
                    awaiting = CheckoutService(shop.store, shop.client, shop.settings, clock=clock)
                    got = awaiting.await_payment(order)
                result = {"outcome": got.outcome, "payer_step": got.payer_step}
            elif kind == "read_foreign":
                shop.client.get_invoice(refs[step["reference"]])
            elif kind == "webhook":
                result = _webhook(step, shops, shop, clock, labelled)
            elif kind == "advance":
                clock.now += step["seconds"]
            elif kind == "expire":
                result = {"expired": shop.service.expire_stale()}
            elif kind == "assert":
                result = _assert(index, step, shop, order, fail)
            else:
                raise fail(index, step, "unknown step kind")
        except VectorFailure:
            raise
        except Exception as caught:  # noqa: BLE001 - the vector says whether this was expected
            error = _error_name(caught)
            retry_at = getattr(caught, "retry_at", None) or getattr(
                caught, "retry_not_before", None
            )
        if shop.transport.queue:
            raise fail(index, step, f"{len(shop.transport.queue)} scripted answers were never used")
        expected_error = step.get("expect_error")
        if expected_error is not None:
            if error != expected_error:
                raise fail(index, step, f"expected error {expected_error}, got {error}")
            result = (
                {"error": error} if retry_at is None else {"error": error, "retry_at": retry_at}
            )
        elif error is not None:
            raise fail(index, step, f"unexpected error {error}")
        if kind == "expire":
            if result["expired"] != step["expect"]:
                raise fail(
                    index, step, f"expected expired {step['expect']}, got {result['expired']}"
                )
        else:
            for key, wanted in step.get("expect", {}).items():
                if result.get(key) != wanted:
                    raise fail(index, step, f"expected {key}={wanted!r}, got {result.get(key)!r}")
        transcript.append({"step": index, "do": kind, "result": result})

    final = {
        name: {order: _snapshot(shop, order) for order in sorted(shop.orders)}
        for name, shop in shops.items()
    }
    return {"name": scenario["name"], "steps": transcript, "final": final}


def _symbolic(reference: str, refs: Mapping[str, str]) -> str:
    for name, value in refs.items():
        if reference == value:
            return name
    return reference


def _snapshot(shop: Shop, order: str) -> dict[str, Any]:
    posts = [p for p in shop.transport.posts if p["order"] == order]
    return {
        "status": shop.store.status_of(order),
        "invoice_state": shop.store.invoice_state_of(order),
        "create_requests": len(posts),
        "distinct_keys": len({p["key"] for p in posts}),
    }


def _assert(
    index: int, step: Mapping[str, Any], shop: Shop, order: str, fail: Any
) -> dict[str, Any]:
    actual = {
        "status": shop.store.status_of(order),
        "fulfilments": shop.store.pending_fulfilments(),
        "review": shop.store.review_reasons(),
        "invoice_state": shop.store.invoice_state_of(order),
        "reference": shop.store.reference_of(order),
        **{
            k: v
            for k, v in _snapshot(shop, order).items()
            if k in ("create_requests", "distinct_keys")
        },
    }
    for key in (
        "status",
        "fulfilments",
        "review",
        "invoice_state",
        "reference",
        "create_requests",
        "distinct_keys",
    ):
        if key in step and actual[key] != step[key]:
            raise fail(index, step, f"expected {key}={step[key]!r}, got {actual[key]!r}")
    return {"checked": {key: actual[key] for key in actual if key in step}}


def _webhook(
    step: Mapping[str, Any],
    shops: Mapping[str, Shop],
    shop: Shop,
    clock: Clock,
    labelled: dict[str, tuple[str, bytes]],
) -> dict[str, Any]:
    if "replay" in step:
        event_id, body = labelled[step["replay"]]
    else:
        body = _event_body(
            step["order"],
            step["event"],
            step.get("amount", "1500.00"),
            step.get("reference", shop.reference),
        )
        event_id = step["event"]
        if "label" in step:
            labelled[step["label"]] = (event_id, body)
    signer = shops[step.get("signed_by", shop.name)]
    now = int(clock())
    mode = step["sign"]
    stamp = now - 3600 if mode == "stale" else now
    secret = "not-the-secret" if mode == "wrong_secret" else signer.secret
    headers: dict[str, str] = {}
    if mode != "missing":
        headers["X-ElevenPay-Signature"] = f"t={stamp},v1={sign(secret, stamp, body)}"
    delivered = (
        body.replace(b'"amount":"1500.00"', b'"amount":"1.00"') if mode == "tampered" else body
    )
    status, outcome = shop.service.handle_webhook(headers, delivered)
    return {"status": status, "outcome": outcome}


def load_vectors() -> dict[str, Any]:
    return json.loads(VECTORS_PATH.read_text(encoding="utf-8"))


def run_all() -> list[dict[str, Any]]:
    vectors = load_vectors()
    for service in vectors["constants"]["services"].values():
        if not service["reference"].startswith("ep1_") or len(service["reference"]) != 30:
            raise VectorFailure("a vector reference is not shaped like an Eleven Pay reference")
    return [run_scenario(scenario, vectors["constants"]) for scenario in vectors["scenarios"]]


if __name__ == "__main__":
    print(json.dumps(run_all(), sort_keys=True, indent=1))
