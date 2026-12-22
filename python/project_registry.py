"""Several websites, one discipline: a registry that keeps each owned project separate.

EP-CASHIER-33. ``CheckoutService`` serves ONE website. A group of owned sites (several brands, one
team) must not blur together: each project needs its own Eleven Pay organization, its own Kaspi
Cashier connection, its own API key and webhook secret, its own order namespace, its own order
database, its own webhook endpoint and its own settlement ownership. This module makes that
separation a checked, fail-closed fact instead of a convention.

It adds NO Eleven Pay behaviour and calls NOTHING itself: it validates a non-secret manifest, reads
secrets from per-project environment variables, and hands out one independent ``CheckoutService``
per project. Money rules (``paid`` only from a verified settlement, your own deadline, unknown
outcomes, late payments, idempotency) stay exactly where they are, in ``CheckoutService``.

THE RULES (each one is a refusal with a stable ``code``; the same table is enforced by the Node
twin and pinned by ``test-vectors/project-registry-vectors.json``):

* Nothing secret is ever in the manifest: unknown keys are refused, so an ``api_key`` field cannot
  be smuggled in. Secrets come from ``<env_prefix>_API_KEY`` and ``<env_prefix>_WEBHOOK_SECRET``.
* Every project has its OWN organization, connection, reference prefix, env prefix, webhook URL
  and order database. Two projects may share an organization, a connection or a settlement account
  ONLY through an explicit ``shared_binding`` naming the same verified legal merchant on both, with
  both settlements verified. A Cashier session belongs to one connection, so sharing a connection
  is sharing a session: it is never inferred and never silent.
* An API key or a webhook secret is never shared, not even inside a shared binding, and no secret
  equals another project's secret.
* A settlement is ``unverified`` until its legal entity, account label, date and evidence are
  recorded. A settlement account is an opaque LABEL, never a raw account number or IBAN.
* An order id is ``<REFERENCE_PREFIX>-<local id>``. A webhook for another project's order is
  refused (``wrong_project``) without touching this project's orders.

``Readiness`` reports CONFIGURATION readiness only. It does not know whether the Kaspi Cashier
session is usable; that is a separate, server-side fact.
"""

from __future__ import annotations

import hashlib
import json
import logging
import posixpath
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any

from checkout_service import AdapterSettings, CheckoutService, RefreshResult, StartResult
from eleven_pay_client import ElevenPayClient
from order_store import OrderStore
from webhook_verify import SIGNATURE_HEADER, verify_signature

SCHEMA_VERSION = 1

#: Every refusal this module can raise. The Node twin raises exactly these.
ERROR_CODES = (
    "manifest_invalid",
    "schema_version_unsupported",
    "project_key_invalid",
    "project_key_duplicate",
    "site_invalid",
    "site_duplicate",
    "binding_invalid",
    "organization_shared",
    "connection_shared",
    "settlement_account_shared",
    "shared_binding_invalid",
    "settlement_invalid",
    "raw_account_number",
    "reference_prefix_invalid",
    "reference_prefix_duplicate",
    "env_prefix_invalid",
    "env_prefix_duplicate",
    "webhook_url_invalid",
    "webhook_url_duplicate",
    "orders_db_duplicate",
    "credential_missing",
    "credential_shared",
)

_TOP_KEYS = frozenset({"schema_version", "base_url", "projects"})
_REQUIRED = frozenset(
    {
        "key",
        "site",
        "organization_id",
        "connection_id",
        "settlement",
        "reference_prefix",
        "env_prefix",
        "webhook_url",
        "orders_db",
    }
)
_OPTIONAL = frozenset({"shared_binding"})
_SETTLEMENT_KEYS = frozenset(
    {"status", "legal_entity_ref", "settlement_account_ref", "verified_on", "evidence_ref"}
)
_SHARED_KEYS = frozenset({"group", "legal_merchant_ref", "verified_on", "evidence_ref"})

_KEY = re.compile(r"[a-z0-9][a-z0-9-]{1,31}")
_SITE = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+")
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_REF_PREFIX = re.compile(r"[A-Z0-9]{2,12}")
_ENV_PREFIX = re.compile(r"[A-Z][A-Z0-9_]{2,40}")
_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{1,63}")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_IBAN = re.compile(r"[A-Z]{2}[0-9]{2}[A-Z0-9]{10,30}")
_LONG_DIGITS = re.compile(r"[0-9]{12,}")
# https, a plain host (no userinfo, no port), an explicit path, no query and no fragment
_WEBHOOK_URL = re.compile(r"https://([^/?#@:\s]+)(/[^?#\s]*)")
_LOCAL_ID = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
_RESERVED_ENV_PREFIXES = frozenset({"ELEVENPAY"})  # the single-project names stay single-project


class RegistryError(ValueError):
    """The manifest or the environment breaks a separation rule. ``code`` is stable and bounded."""

    def __init__(self, code: str, detail: str) -> None:
        assert code in ERROR_CODES, code
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


class WrongProject(ValueError):
    """An order id (or webhook event) names another project's order namespace."""

    code = "wrong_project"

    def __init__(self, detail: str) -> None:
        super().__init__(f"wrong_project: {detail}")
        self.detail = detail


@dataclass(frozen=True, slots=True)
class Settlement:
    status: str  # unverified | verified
    legal_entity_ref: str | None = None
    settlement_account_ref: str | None = None
    verified_on: str | None = None
    evidence_ref: str | None = None


@dataclass(frozen=True, slots=True)
class SharedBinding:
    group: str
    legal_merchant_ref: str
    verified_on: str
    evidence_ref: str


@dataclass(frozen=True, slots=True)
class ProjectBinding:
    """One project's non-secret identity. Safe to log and to print."""

    key: str
    site: str
    organization_id: str
    connection_id: str
    settlement: Settlement
    reference_prefix: str
    env_prefix: str
    webhook_url: str
    orders_db: str
    shared_binding: SharedBinding | None = None

    @property
    def webhook_path(self) -> str:
        match = _WEBHOOK_URL.fullmatch(self.webhook_url)
        return match.group(2) if match else ""

    @property
    def webhook_host(self) -> str:
        match = _WEBHOOK_URL.fullmatch(self.webhook_url)
        return match.group(1).lower() if match else ""

    def describe(self) -> dict[str, Any]:
        """Loggable and printable: no secret, no phone, no raw account."""
        return {
            "project": self.key,
            "site": self.site,
            "organization_id": self.organization_id,
            "connection_id": self.connection_id,
            "reference_prefix": self.reference_prefix,
            "settlement_status": self.settlement.status,
            "shared_group": self.shared_binding.group if self.shared_binding else None,
        }


@dataclass(frozen=True, slots=True)
class Readiness:
    """CONFIGURATION readiness of one project. It says nothing about the Kaspi session."""

    project: str
    settlement_verified: bool
    credentials_present: bool
    shares_resources: bool
    reasons: tuple[str, ...]

    @property
    def configuration_ready(self) -> bool:
        return self.settlement_verified and self.credentials_present


# ──────────────────────────────── validation ────────────────────────────────


def _fail(code: str, detail: str) -> RegistryError:
    return RegistryError(code, detail)


def _expect_keys(
    value: Mapping[str, Any], required: frozenset[str], optional: frozenset[str], where: str
) -> None:
    extra = set(value) - required - optional
    missing = required - set(value)
    if extra or missing:
        # names only - a manifest must never carry a value worth echoing
        raise _fail(
            "manifest_invalid", f"{where}: unexpected {sorted(extra)} missing {sorted(missing)}"
        )


def _text(value: Any, where: str, pattern: re.Pattern[str] | None = None) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise _fail("manifest_invalid", f"{where} must be a non-empty string without edge spaces")
    if pattern is not None and not pattern.fullmatch(value):
        raise _fail("manifest_invalid", f"{where} has an unsupported shape")
    return value


def _real_date(value: str) -> bool:
    if not _DATE.fullmatch(value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _label(value: Any, where: str) -> str:
    text = _text(value, where)
    compact = re.sub(r"[ \-]", "", text)
    if _IBAN.fullmatch(compact.upper()) or _LONG_DIGITS.search(compact):
        raise _fail("raw_account_number", f"{where} looks like a raw account number")
    if not _LABEL.fullmatch(text):
        raise _fail("settlement_invalid", f"{where} must be a short opaque label")
    return text


def _settlement(raw: Any, where: str) -> Settlement:
    if not isinstance(raw, Mapping):
        raise _fail("settlement_invalid", f"{where} must be an object")
    extra = set(raw) - _SETTLEMENT_KEYS
    if extra or "status" not in raw:
        raise _fail("settlement_invalid", f"{where}: unexpected {sorted(extra)} or no status")
    status = raw["status"]
    if status not in ("unverified", "verified"):
        raise _fail("settlement_invalid", f"{where}.status must be unverified or verified")
    fields = {k: raw.get(k) for k in _SETTLEMENT_KEYS - {"status"}}
    if status == "verified":
        if not all(fields.values()):
            raise _fail("settlement_invalid", f"{where}: a verified settlement needs all fields")
        if not _real_date(str(fields["verified_on"])):
            raise _fail("settlement_invalid", f"{where}.verified_on must be a real YYYY-MM-DD date")
    for name in ("legal_entity_ref", "settlement_account_ref", "evidence_ref"):
        if fields[name] is not None:
            _label(fields[name], f"{where}.{name}")
    if fields["verified_on"] is not None and not _real_date(str(fields["verified_on"])):
        raise _fail("settlement_invalid", f"{where}.verified_on must be a real YYYY-MM-DD date")
    return Settlement(
        status,
        fields["legal_entity_ref"],
        fields["settlement_account_ref"],
        fields["verified_on"],
        fields["evidence_ref"],
    )


def _shared(raw: Any, where: str) -> SharedBinding | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping) or set(raw) != _SHARED_KEYS:
        raise _fail("shared_binding_invalid", f"{where} must carry exactly {sorted(_SHARED_KEYS)}")
    for name in ("group", "legal_merchant_ref", "evidence_ref"):
        _label(raw[name], f"{where}.{name}")
    if not isinstance(raw["verified_on"], str) or not _real_date(raw["verified_on"]):
        raise _fail("shared_binding_invalid", f"{where}.verified_on must be a real date")
    return SharedBinding(
        raw["group"], raw["legal_merchant_ref"], raw["verified_on"], raw["evidence_ref"]
    )


def _binding(raw: Any, index: int) -> ProjectBinding:
    where = f"projects[{index}]"
    if not isinstance(raw, Mapping):
        raise _fail("manifest_invalid", f"{where} must be an object")
    _expect_keys(raw, _REQUIRED, _OPTIONAL, where)
    key = _text(raw["key"], f"{where}.key")
    if not _KEY.fullmatch(key):
        raise _fail("project_key_invalid", f"{where}.key must be 2-32 of a-z 0-9 -")
    site = _text(raw["site"], f"{where}.site")
    if not _SITE.fullmatch(site):
        raise _fail("site_invalid", f"{where}.site must be a lowercase host name")
    for name in ("organization_id", "connection_id"):
        if not isinstance(raw[name], str) or not _UUID.fullmatch(raw[name]):
            raise _fail("binding_invalid", f"{where}.{name} must be a lowercase UUID")
    prefix = _text(raw["reference_prefix"], f"{where}.reference_prefix")
    if not _REF_PREFIX.fullmatch(prefix):
        raise _fail("reference_prefix_invalid", f"{where}.reference_prefix must be 2-12 of A-Z 0-9")
    env_prefix = _text(raw["env_prefix"], f"{where}.env_prefix")
    if not _ENV_PREFIX.fullmatch(env_prefix) or env_prefix in _RESERVED_ENV_PREFIXES:
        raise _fail("env_prefix_invalid", f"{where}.env_prefix is not a usable project prefix")
    url = _text(raw["webhook_url"], f"{where}.webhook_url")
    url_match = _WEBHOOK_URL.fullmatch(url)
    host = url_match.group(1).lower() if url_match else ""
    if url_match is None or not (host == site or host.endswith("." + site)):
        raise _fail(
            "webhook_url_invalid", f"{where}.webhook_url must be https on the project's own site"
        )
    orders_db = _text(raw["orders_db"], f"{where}.orders_db")
    return ProjectBinding(
        key,
        site,
        raw["organization_id"],
        raw["connection_id"],
        _settlement(raw["settlement"], f"{where}.settlement"),
        prefix,
        env_prefix,
        url,
        orders_db,
        _shared(raw.get("shared_binding"), f"{where}.shared_binding"),
    )


def _unique(
    bindings: list[ProjectBinding], attr: str, code: str, value: Callable[[ProjectBinding], Any]
) -> None:
    seen: dict[Any, str] = {}
    for binding in bindings:
        item = value(binding)
        if item in seen:
            raise _fail(code, f"{attr} is used by both {seen[item]} and {binding.key}")
        seen[item] = binding.key


def _check_sharing(bindings: list[ProjectBinding]) -> None:
    """Reusing an organization, connection or settlement account needs a verified merchant."""
    resources: tuple[tuple[str, str, Callable[[ProjectBinding], str | None]], ...] = (
        ("organization_id", "organization_shared", lambda b: b.organization_id),
        ("connection_id", "connection_shared", lambda b: b.connection_id),
        (
            "settlement_account_ref",
            "settlement_account_shared",
            lambda b: b.settlement.settlement_account_ref,
        ),
    )
    for name, code, getter in resources:
        groups: dict[str, list[ProjectBinding]] = {}
        for binding in bindings:
            value = getter(binding)
            if value is not None:
                groups.setdefault(value, []).append(binding)
        for members in groups.values():
            if len(members) < 2:
                continue
            bound = [m.shared_binding for m in members]
            verified = all(m.settlement.status == "verified" for m in members)
            same = (
                all(b is not None for b in bound)
                and len({(b.group, b.legal_merchant_ref) for b in bound if b}) == 1
                and len({m.settlement.legal_entity_ref for m in members}) == 1
            )
            if not (verified and same):
                keys = ", ".join(m.key for m in members)
                raise _fail(
                    code, f"{name} is shared by {keys} without a verified shared legal merchant"
                )
    groups_by_name: dict[str, list[ProjectBinding]] = {}
    for binding in bindings:
        if binding.shared_binding is not None:
            groups_by_name.setdefault(binding.shared_binding.group, []).append(binding)
    for group, members in groups_by_name.items():
        if len(members) < 2:
            raise _fail("shared_binding_invalid", f"shared group {group} has a single member")
        if len({(m.shared_binding.legal_merchant_ref) for m in members if m.shared_binding}) != 1:
            raise _fail("shared_binding_invalid", f"shared group {group} names different merchants")


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _credentials(
    bindings: list[ProjectBinding], environ: Mapping[str, str]
) -> dict[str, tuple[str, str]]:
    found: dict[str, tuple[str, str]] = {}
    owners: dict[str, str] = {}
    for binding in bindings:
        values = []
        for suffix in ("API_KEY", "WEBHOOK_SECRET"):
            name = f"{binding.env_prefix}_{suffix}"
            value = environ.get(name, "")
            if not value:
                raise _fail(
                    "credential_missing", f"{name} is empty: load it from your secret store"
                )
            digest = _digest(value)
            if digest in owners:
                raise _fail("credential_shared", f"{name} equals a secret of {owners[digest]}")
            owners[digest] = binding.key
            values.append(value)
        found[binding.key] = (values[0], values[1])
    return found


def validate_manifest(manifest: Any) -> tuple[str, tuple[ProjectBinding, ...]]:
    """Validate the NON-secret manifest. Returns ``(base_url, bindings)`` or raises."""
    if not isinstance(manifest, Mapping):
        raise _fail("manifest_invalid", "the manifest must be an object")
    if "_comment" in manifest:  # the one free-text key allowed, only at the top, only as a string
        if not isinstance(manifest["_comment"], str):
            raise _fail("manifest_invalid", "_comment must be a string")
        manifest = {k: v for k, v in manifest.items() if k != "_comment"}
    if "schema_version" in manifest and manifest["schema_version"] != SCHEMA_VERSION:
        raise _fail(
            "schema_version_unsupported", f"only schema_version {SCHEMA_VERSION} is supported"
        )
    _expect_keys(manifest, _TOP_KEYS, frozenset(), "manifest")
    base_url = manifest["base_url"]
    if not isinstance(base_url, str) or not base_url.startswith(("https://", "http://127.0.0.1")):
        raise _fail("manifest_invalid", "base_url must be https (http only for 127.0.0.1)")
    projects = manifest["projects"]
    if not isinstance(projects, list) or not projects:
        raise _fail("manifest_invalid", "projects must be a non-empty list")
    bindings = [_binding(raw, index) for index, raw in enumerate(projects)]
    _unique(bindings, "project key", "project_key_duplicate", lambda b: b.key)
    _unique(bindings, "site", "site_duplicate", lambda b: b.site)
    _unique(
        bindings, "reference prefix", "reference_prefix_duplicate", lambda b: b.reference_prefix
    )
    _unique(bindings, "env prefix", "env_prefix_duplicate", lambda b: b.env_prefix)
    _unique(bindings, "webhook url", "webhook_url_duplicate", lambda b: b.webhook_url)
    _unique(
        bindings,
        "orders database",
        "orders_db_duplicate",
        lambda b: posixpath.normpath(b.orders_db.replace("\\", "/")),
    )
    _check_sharing(bindings)
    return base_url, tuple(bindings)


# ──────────────────────────────── the registry ────────────────────────────────


class ProjectCheckout:
    """One project's checkout. Order ids are namespaced; nothing is shared with other projects."""

    def __init__(self, binding: ProjectBinding, service: CheckoutService) -> None:
        self.binding = binding
        self._service = service
        self._log = logging.LoggerAdapter(
            logging.getLogger(f"elevenpay.project.{binding.key}"), {"project": binding.key}
        )

    def order_id(self, local_id: str) -> str:
        if not isinstance(local_id, str) or not _LOCAL_ID.fullmatch(local_id):
            raise ValueError("local order id must be 1-64 of A-Z a-z 0-9 _ . : -")
        return f"{self.binding.reference_prefix}-{local_id}"

    def owns(self, order_id: str) -> bool:
        return order_id.startswith(f"{self.binding.reference_prefix}-")

    def _own(self, order_id: str) -> str:
        if not self.owns(order_id):
            raise WrongProject(f"order does not belong to project {self.binding.key}")
        return order_id

    def place_order(self, local_id: str, amount: int | str, currency: str = "KZT") -> str:
        """Record an order in THIS project's namespace and database. Returns the full order id."""
        order_id = self.order_id(local_id)
        self._service.place_order(order_id, amount, currency)
        return order_id

    def start_payment(self, order_id: str, payer_phone: str) -> StartResult:
        return self._service.start_payment(self._own(order_id), payer_phone)

    def refresh(self, order_id: str) -> RefreshResult:
        return self._service.refresh(self._own(order_id))

    def await_payment(self, order_id: str) -> RefreshResult:
        return self._service.await_payment(self._own(order_id))

    def order_status(self, order_id: str) -> str | None:
        return self._service.order_status(self._own(order_id))

    def expire_stale(self) -> list[str]:
        return self._service.expire_stale()

    def handle_webhook(
        self, headers: Mapping[str, str], raw_body: bytes, *, now: int | None = None
    ) -> tuple[int, str]:
        """Verify with THIS project's secret, refuse another project's order, then apply once."""
        moment = int(time.time()) if now is None else now
        lowered = {k.lower(): v for k, v in headers.items()}
        verdict = verify_signature(
            self._service._settings.webhook_secret,  # noqa: SLF001 - same package, same secret
            lowered.get(SIGNATURE_HEADER.lower()),
            raw_body,
            now=moment,
        )
        if not verdict.valid:
            self._log.warning("webhook rejected: %s", verdict.reason)
            return 401, verdict.reason
        try:
            payment = json.loads(raw_body.decode("utf-8"))["data"]["payment"]
            order_id = str(payment["merchant_order_id"])
        except (UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError):
            order_id = ""
        if order_id and not self.owns(order_id):
            self._log.error("verified event for another project's order was refused")
            return 409, "wrong_project"
        return self._service.handle_webhook(headers, raw_body)


class ProjectRegistry:
    def __init__(
        self,
        base_url: str,
        bindings: tuple[ProjectBinding, ...],
        credentials: Mapping[str, tuple[str, str]],
        environ: Mapping[str, str],
    ) -> None:
        self._base_url = base_url
        self._bindings = {b.key: b for b in bindings}
        self._credentials = dict(credentials)
        self._environ = dict(environ)
        self._checkouts: dict[str, ProjectCheckout] = {}

    @classmethod
    def load(
        cls,
        manifest: Any,
        environ: Mapping[str, str],
        *,
        require_credentials: bool = True,
    ) -> ProjectRegistry:
        """Validate the manifest, then (by default) the per-project secrets in ``environ``."""
        base_url, bindings = validate_manifest(manifest)
        credentials = _credentials(list(bindings), environ) if require_credentials else {}
        return cls(base_url, bindings, credentials, environ)

    @classmethod
    def load_file(
        cls, path: str, environ: Mapping[str, str], *, require_credentials: bool = True
    ) -> ProjectRegistry:
        with open(path, encoding="utf-8") as handle:
            return cls.load(json.load(handle), environ, require_credentials=require_credentials)

    # -- reading -----------------------------------------------------------------------------

    @property
    def keys(self) -> tuple[str, ...]:
        return tuple(self._bindings)

    def binding(self, key: str) -> ProjectBinding:
        try:
            return self._bindings[key]
        except KeyError as error:
            raise KeyError(f"unknown project {key!r}") from error

    def describe_all(self) -> list[dict[str, Any]]:
        return [b.describe() for b in self._bindings.values()]

    def readiness(self, key: str) -> Readiness:
        binding = self.binding(key)
        shared = any(
            other.key != key
            and (
                other.organization_id == binding.organization_id
                or other.connection_id == binding.connection_id
                or (
                    binding.settlement.settlement_account_ref is not None
                    and other.settlement.settlement_account_ref
                    == binding.settlement.settlement_account_ref
                )
            )
            for other in self._bindings.values()
        )
        reasons = []
        verified = binding.settlement.status == "verified"
        present = key in self._credentials
        if not verified:
            reasons.append("settlement_unverified")
        if not present:
            reasons.append("credentials_not_loaded")
        return Readiness(key, verified, present, shared, tuple(reasons))

    def project_of_order(self, order_id: str) -> str | None:
        for binding in self._bindings.values():
            if order_id.startswith(f"{binding.reference_prefix}-"):
                return binding.key
        return None

    # -- one independent checkout per project --------------------------------------------------

    def checkout(
        self,
        key: str,
        *,
        store: OrderStore | None = None,
        client: ElevenPayClient | None = None,
        clock: Callable[[], float] = time.time,
        **client_options: Any,
    ) -> ProjectCheckout:
        """The project's own service: its own store, client, key and secret. Cached per project."""
        if key in self._checkouts:
            return self._checkouts[key]
        binding = self.binding(key)
        if key not in self._credentials:
            raise RegistryError("credential_missing", f"credentials for {key} were not loaded")
        api_key, secret = self._credentials[key]
        scoped = {
            "ELEVENPAY_BASE_URL": self._base_url,
            "ELEVENPAY_API_KEY": api_key,
            "ELEVENPAY_WEBHOOK_SECRET": secret,
            "ORDERS_DB": binding.orders_db,
        }
        for suffix, name in (
            ("ORDER_TTL_SECONDS", "ELEVENPAY_ORDER_TTL_SECONDS"),
            ("POLL_DEADLINE_SECONDS", "ELEVENPAY_POLL_DEADLINE_SECONDS"),
            ("LATE_PAYMENT_POLICY", "ELEVENPAY_LATE_PAYMENT_POLICY"),
        ):
            value = self._environ.get(f"{binding.env_prefix}_{suffix}")
            if value is not None:
                scoped[name] = value
        settings = AdapterSettings.from_env(scoped)
        service = CheckoutService(
            store if store is not None else OrderStore(settings.orders_db),
            client
            if client is not None
            else ElevenPayClient(settings.base_url, settings.api_key, **client_options),
            settings,
            clock=clock,
        )
        self._checkouts[key] = ProjectCheckout(binding, service)
        return self._checkouts[key]

    def route_webhook(
        self,
        host: str,
        path: str,
        headers: Mapping[str, str],
        raw_body: bytes,
        *,
        now: int | None = None,
    ) -> tuple[int, str]:
        """Dispatch a delivery to the one project that registered this host AND path.

        Two projects may use the same path on different hosts, so the path alone is ambiguous.
        """
        for binding in self._bindings.values():
            if binding.webhook_host == host.lower() and binding.webhook_path == path:
                return self.checkout(binding.key).handle_webhook(headers, raw_body, now=now)
        return 404, "unknown_endpoint"


__all__ = [
    "ERROR_CODES",
    "SCHEMA_VERSION",
    "ProjectBinding",
    "ProjectCheckout",
    "ProjectRegistry",
    "Readiness",
    "RegistryError",
    "SharedBinding",
    "Settlement",
    "WrongProject",
    "validate_manifest",
]
