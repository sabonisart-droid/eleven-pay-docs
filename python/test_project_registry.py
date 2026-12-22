"""Tests for the four-project layer. Standard library only:  python -m unittest -v

Offline: a fake transport stands in for Eleven Pay; every identifier, key and secret is SYNTHETIC.
They pin the separation rules (``project_registry.py``), the shared contract with the Node twin
(``test-vectors/project-registry-vectors.json``), and that the money rules of ``CheckoutService``
still hold per project: nothing is paid from the wrong project, and a replay is harmless.
"""

from __future__ import annotations

import copy
import json
import unittest
from pathlib import Path

from checkout_service import StartUncertain
from eleven_pay_client import ElevenPayClient, TransportError
from order_store import FULFILLED, OrderStore
from project_registry import (
    ERROR_CODES,
    ProjectRegistry,
    RegistryError,
    WrongProject,
    validate_manifest,
)
from send_test_webhook import sign
from test_examples import BASE, FakeTransport, invoice_json

HERE = Path(__file__).resolve().parent
EXAMPLES = HERE.parent
VECTORS = json.loads(
    (EXAMPLES / "test-vectors" / "project-registry-vectors.json").read_text(encoding="utf-8")
)
T0 = 1_790_000_000
PHONE = "7700123456"


def _set(root: object, path: str, value: object) -> None:
    parts = path.split(".")
    node = root
    for part in parts[:-1]:
        node = node[int(part)] if isinstance(node, list) else node[part]  # type: ignore[index]
    last = parts[-1]
    if isinstance(node, list):
        node[int(last)] = value  # type: ignore[index]
    else:
        node[last] = value  # type: ignore[index]


def _delete(root: object, path: str) -> None:
    parts = path.split(".")
    node = root
    for part in parts[:-1]:
        node = node[int(part)] if isinstance(node, list) else node[part]  # type: ignore[index]
    del node[parts[-1]]  # type: ignore[arg-type]


def build_case(case: dict) -> tuple[dict, dict]:
    manifest = copy.deepcopy(VECTORS["base"])
    env = dict(VECTORS["base_env"])
    for step in case["mutations"]:
        op = step["op"]
        if op == "set":
            _set(manifest, step["path"], copy.deepcopy(step["value"]))
        elif op == "delete":
            _delete(manifest, step["path"])
        elif op == "env_set":
            env[step["name"]] = step["value"]
        elif op == "env_delete":
            env.pop(step["name"], None)
        else:  # pragma: no cover - a typo in the vector file
            raise AssertionError(op)
    return manifest, env


class SharedVectorTests(unittest.TestCase):
    """The same table is executed by node/test/project-registry.test.mjs."""

    def test_the_vector_table_covers_every_error_code(self) -> None:
        expected = {c["expect"]["error"] for c in VECTORS["cases"] if "error" in c["expect"]}
        self.assertEqual(expected, set(ERROR_CODES))

    def test_every_case_loads_or_fails_with_exactly_its_code(self) -> None:
        for case in VECTORS["cases"]:
            with self.subTest(case["name"]):
                manifest, env = build_case(case)
                expect = case["expect"]
                if "error" in expect:
                    with self.assertRaises(RegistryError) as raised:
                        ProjectRegistry.load(
                            manifest, env, require_credentials=case["require_credentials"]
                        )
                    self.assertEqual(raised.exception.code, expect["error"])
                    return_text = str(raised.exception)
                    for secret in list(env.values()) + ["x"]:
                        if len(secret) > 6:  # a secret value never appears in an error
                            self.assertNotIn(secret, return_text)
                else:
                    registry = ProjectRegistry.load(
                        manifest, env, require_credentials=case["require_credentials"]
                    )
                    for key, want in expect["readiness"].items():
                        got = registry.readiness(key)
                        self.assertEqual(
                            {
                                "settlement_verified": got.settlement_verified,
                                "credentials_present": got.credentials_present
                                or not case["require_credentials"],
                                "shares_resources": got.shares_resources,
                                "configuration_ready": got.configuration_ready,
                                "reasons": list(got.reasons),
                            },
                            want,
                            key,
                        )


class ExampleManifestTests(unittest.TestCase):
    def test_the_template_validates_and_has_four_separate_unverified_projects(self) -> None:
        manifest = json.loads((EXAMPLES / "projects.example.json").read_text(encoding="utf-8"))
        _base, bindings = validate_manifest(manifest)
        self.assertEqual(
            [b.site for b in bindings],
            ["bala.example", "baikau.example", "abyroi.example", "atamura.example"],
        )
        for attr in (
            "organization_id",
            "connection_id",
            "reference_prefix",
            "env_prefix",
            "orders_db",
            "webhook_url",
        ):
            self.assertEqual(len({getattr(b, attr) for b in bindings}), 4, attr)
        self.assertTrue(all(b.settlement.status == "unverified" for b in bindings))
        self.assertTrue(all(b.shared_binding is None for b in bindings))

    def test_the_template_carries_no_secret_and_no_phone(self) -> None:
        text = (EXAMPLES / "projects.example.json").read_text(encoding="utf-8").lower()
        for forbidden in (
            'api_key"',
            'secret"',
            "password",
            "token",
            "bearer",
            "ep_live_",
            "ep_test_",
        ):
            self.assertNotIn(forbidden, text)


def registry_with_fakes(
    scripts: dict[str, list[object]] | None = None,
) -> tuple[ProjectRegistry, dict[str, FakeTransport], dict[str, OrderStore], dict]:
    env = dict(VECTORS["base_env"])
    registry = ProjectRegistry.load(copy.deepcopy(VECTORS["base"]), env)
    transports: dict[str, FakeTransport] = {}
    stores: dict[str, OrderStore] = {}
    for key in registry.keys:
        transports[key] = FakeTransport(*(scripts or {}).get(key, []))
        stores[key] = OrderStore()
        api_key = env[f"{registry.binding(key).env_prefix}_API_KEY"]
        registry.checkout(
            key,
            store=stores[key],
            client=ElevenPayClient(
                BASE,
                api_key,
                transport=transports[key],
                sleep=lambda _s: None,
                random_fraction=lambda: 0.5,
            ),
            clock=lambda: float(T0),
        )
    return registry, transports, stores, env


def signed(secret: str, order_id: str, *, event: str = "evt_1") -> tuple[dict[str, str], bytes]:
    body = json.dumps(
        {
            "id": event,
            "type": "payment.succeeded",
            "schema_version": 1,
            "created_at": "2026-11-02T10:05:00Z",
            "data": {
                "payment": {
                    "reference": "ep1_" + "a" * 26,
                    "merchant_order_id": order_id,
                    "status": "succeeded",
                    "amount": "1500.00",
                    "currency": "KZT",
                    "created_at": "2026-11-02T10:00:00Z",
                }
            },
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return {"X-ElevenPay-Signature": f"t={T0},v1={sign(secret, T0, body)}"}, body


class SeparationTests(unittest.TestCase):
    def test_each_project_has_its_own_service_store_key_and_namespace(self) -> None:
        registry, transports, stores, env = registry_with_fakes(
            {
                "1000bala": [(201, {}, invoice_json(merchant_order_id="BALA-42"))],
                "baikau": [(201, {}, invoice_json(merchant_order_id="BAIKAU-42"))],
            }
        )
        bala, baikau = registry.checkout("1000bala"), registry.checkout("baikau")
        self.assertIsNot(bala, baikau)
        self.assertEqual(bala.place_order("42", 1500), "BALA-42")
        self.assertEqual(baikau.place_order("42", 1500), "BAIKAU-42")  # same local id, no clash
        bala.start_payment("BALA-42", PHONE)
        baikau.start_payment("BAIKAU-42", PHONE)
        # each request was authorised with that project's OWN key, and with nobody else's
        auth = {k: t.calls[0]["headers"]["Authorization"] for k, t in transports.items() if t.calls}
        self.assertEqual(auth["1000bala"], "Bearer " + env["ELEVENPAY_1000BALA_API_KEY"])
        self.assertEqual(auth["baikau"], "Bearer " + env["ELEVENPAY_BAIKAU_API_KEY"])
        self.assertEqual(len(transports["abyroi"].calls) + len(transports["atamura"].calls), 0)
        # each project's orders live only in its own store
        self.assertIsNotNone(stores["1000bala"].status_of("BALA-42"))
        self.assertIsNone(stores["1000bala"].status_of("BAIKAU-42"))
        self.assertIsNone(stores["baikau"].status_of("BALA-42"))

    def test_a_project_refuses_another_projects_order_id(self) -> None:
        registry, transports, _stores, _env = registry_with_fakes()
        bala = registry.checkout("1000bala")
        bala.place_order("1", 1500)
        for call in (
            lambda: registry.checkout("baikau").start_payment("BALA-1", PHONE),
            lambda: registry.checkout("baikau").refresh("BALA-1"),
            lambda: registry.checkout("baikau").order_status("BALA-1"),
        ):
            with self.assertRaises(WrongProject):
                call()
        self.assertEqual(sum(len(t.calls) for t in transports.values()), 0)  # nothing was sent
        self.assertEqual(registry.project_of_order("BALA-1"), "1000bala")
        self.assertIsNone(registry.project_of_order("UNKNOWN-1"))

    def test_a_bad_local_order_id_is_refused(self) -> None:
        registry, *_ = registry_with_fakes()
        for bad in ("", "a b", "x" * 65, "ok/not"):
            with self.assertRaises(ValueError):
                registry.checkout("1000bala").place_order(bad, 1500)

    def test_a_webhook_is_verified_with_the_projects_own_secret_and_applied_once(self) -> None:
        registry, _t, stores, env = registry_with_fakes()
        registry.checkout("1000bala").place_order("7", 1500)
        registry.checkout("baikau").place_order("7", 1500)
        headers, body = signed(env["ELEVENPAY_1000BALA_WEBHOOK_SECRET"], "BALA-7")
        path = registry.binding("1000bala").webhook_path
        host = registry.binding("1000bala").webhook_host
        self.assertEqual(
            registry.route_webhook(host, path, headers, body, now=T0), (200, FULFILLED)
        )
        self.assertEqual(
            registry.route_webhook(host, path, headers, body, now=T0)[1], "duplicate"
        )  # replay
        self.assertEqual(stores["1000bala"].status_of("BALA-7"), "paid")
        self.assertEqual(stores["baikau"].status_of("BAIKAU-7"), "awaiting_payment")  # untouched

    def test_project_a_secret_is_useless_against_project_b(self) -> None:
        registry, _t, stores, env = registry_with_fakes()
        registry.checkout("baikau").place_order("9", 1500)
        headers, body = signed(env["ELEVENPAY_1000BALA_WEBHOOK_SECRET"], "BAIKAU-9")
        path = registry.binding("baikau").webhook_path
        host = registry.binding("baikau").webhook_host
        status, reason = registry.route_webhook(host, path, headers, body, now=T0)
        self.assertEqual(status, 401)
        self.assertEqual(stores["baikau"].status_of("BAIKAU-9"), "awaiting_payment")

    def test_a_verified_event_for_another_projects_order_is_refused_not_applied(self) -> None:
        registry, _t, stores, env = registry_with_fakes()
        registry.checkout("baikau").place_order("5", 1500)
        # correctly signed by 1000bala's secret, but naming a baikau order, delivered to 1000bala
        headers, body = signed(env["ELEVENPAY_1000BALA_WEBHOOK_SECRET"], "BAIKAU-5")
        path = registry.binding("1000bala").webhook_path
        host = registry.binding("1000bala").webhook_host
        self.assertEqual(
            registry.route_webhook(host, path, headers, body, now=T0), (409, "wrong_project")
        )
        self.assertEqual(stores["baikau"].status_of("BAIKAU-5"), "awaiting_payment")
        self.assertEqual(stores["1000bala"].status_of("BAIKAU-5"), None)

    def test_the_same_path_on_two_hosts_reaches_two_different_projects(self) -> None:
        registry, _t, stores, env = registry_with_fakes()
        self.assertEqual(
            registry.binding("1000bala").webhook_path, registry.binding("baikau").webhook_path
        )
        registry.checkout("baikau").place_order("11", 1500)
        headers, body = signed(env["ELEVENPAY_BAIKAU_WEBHOOK_SECRET"], "BAIKAU-11")
        path = registry.binding("baikau").webhook_path
        self.assertEqual(
            registry.route_webhook("baikau.example", path, headers, body, now=T0), (200, FULFILLED)
        )
        self.assertEqual(stores["baikau"].status_of("BAIKAU-11"), "paid")
        self.assertEqual(
            registry.route_webhook("unknown.example", path, headers, body, now=T0),
            (404, "unknown_endpoint"),
        )

    def test_an_unknown_endpoint_is_a_404_and_touches_nothing(self) -> None:
        registry, _t, stores, env = registry_with_fakes()
        headers, body = signed(env["ELEVENPAY_1000BALA_WEBHOOK_SECRET"], "BALA-1")
        self.assertEqual(
            registry.route_webhook("bala.example", "/somewhere/else", headers, body, now=T0),
            (404, "unknown_endpoint"),
        )

    def test_an_unknown_outcome_is_handled_per_project_with_the_same_key(self) -> None:
        registry, transports, _stores, _env = registry_with_fakes(
            {
                "abyroi": [
                    *[TransportError("no answer")] * 4,
                    (
                        200,
                        {"Idempotency-Replayed": "true"},
                        invoice_json(merchant_order_id="ABYROI-3"),
                    ),
                ]
            }
        )
        abyroi = registry.checkout("abyroi")
        abyroi.place_order("3", 1500)
        with self.assertRaises(StartUncertain):
            abyroi.start_payment("ABYROI-3", PHONE)
        result = abyroi.start_payment("ABYROI-3", PHONE)  # later, same order
        self.assertTrue(result.replayed)
        keys = {c["headers"]["Idempotency-Key"] for c in transports["abyroi"].calls}
        self.assertEqual(len(keys), 1)  # one key, reused - never a second invoice for the attempt
        self.assertEqual(sum(len(t.calls) for k, t in transports.items() if k != "abyroi"), 0)


class ReadinessAndLoggingTests(unittest.TestCase):
    def test_readiness_is_configuration_only_and_names_what_is_missing(self) -> None:
        registry, *_ = registry_with_fakes()
        for key in registry.keys:
            readiness = registry.readiness(key)
            self.assertFalse(readiness.configuration_ready)
            self.assertEqual(readiness.reasons, ("settlement_unverified",))

    def test_a_manifest_only_registry_cannot_build_a_checkout(self) -> None:
        registry = ProjectRegistry.load(
            copy.deepcopy(VECTORS["base"]), {}, require_credentials=False
        )
        self.assertEqual(
            registry.readiness("baikau").reasons,
            ("settlement_unverified", "credentials_not_loaded"),
        )
        with self.assertRaises(RegistryError) as raised:
            registry.checkout("baikau")
        self.assertEqual(raised.exception.code, "credential_missing")

    def test_descriptions_are_loggable_and_secret_free(self) -> None:
        registry, _t, _s, env = registry_with_fakes()
        text = json.dumps(registry.describe_all())
        for value in env.values():
            self.assertNotIn(value, text)
        self.assertEqual({d["project"] for d in registry.describe_all()}, set(registry.keys))
        for binding in (registry.binding(k) for k in registry.keys):
            self.assertNotIn("secret", json.dumps(binding.describe()).lower())

    def test_a_rejected_webhook_is_logged_with_the_project_and_never_the_body(self) -> None:
        registry, _t, _s, env = registry_with_fakes()
        headers, body = signed("wrong-secret", "BALA-1")
        with self.assertLogs("elevenpay.project.1000bala", level="WARNING") as captured:
            registry.route_webhook(
                "bala.example", registry.binding("1000bala").webhook_path, headers, body, now=T0
            )
        joined = " ".join(captured.output)
        self.assertIn("webhook rejected", joined)
        self.assertNotIn("BALA-1", joined)
        self.assertNotIn(env["ELEVENPAY_1000BALA_WEBHOOK_SECRET"], joined)
        self.assertNotIn("wrong-secret", joined)


if __name__ == "__main__":
    unittest.main()
