"""A reusable merchant-side checkout adapter for Eleven Pay Kaspi Cashier invoices.

This is the piece a website embeds. It composes the pieces of this kit and decides nothing new about
money: ``ElevenPayClient`` (talks to Eleven Pay), ``OrderStore`` (where "paid exactly once" is
decided) and ``handle_delivery`` (verifies webhooks). Everything it needs from the outside is in
``AdapterSettings``: the API base URL, the credentials and the timing policy. There is no default
host and no credential in code.

The lifecycle of one order, and who may move it:

    place_order ──► awaiting_payment ──start_payment──► (invoice at Eleven Pay) ──► paid
                          │                                   ▲  settlement verified by
                          └──expire_stale (YOUR deadline)──► expired      webhook OR refresh()

* ``paid`` is reached ONLY from a verified settlement: a signed ``payment.succeeded`` webhook, or a
  read of the invoice that says ``status == "succeeded"`` and ``settled``. Never from the create
  response of a pending invoice, never from the browser, never from a timeout.
* ``expired`` is YOUR decision (``order_ttl_seconds``). Eleven Pay does not expire or cancel a
  payment: an invoice that was sent stays payable. If the payer pays after you expired the order,
  the verified settlement becomes a *late payment*, recorded for a human (default) or fulfilled
  (``late_payment_policy="fulfil"``). It is never lost and never silently ignored.
* An ambiguous create (no HTTP answer, or the invoice is ``unknown``) is never "fixed" with a new
  Idempotency-Key. ``start_payment`` raises ``StartUncertain``; calling it again reuses the SAME
  key, and Eleven Pay answers with the original payment.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from eleven_pay_client import (
    ElevenPayClient,
    ElevenPayError,
    InputError,
    Invoice,
    RateLimited,
    ResponseFormatError,
    TransportError,
    format_tenge_amount,
    payer_step,
    strip_phone_formatting,
)
from order_store import (
    ALREADY_PAID,
    AWAITING,
    EXPIRED,
    FULFILLED,
    LATE_PAYMENT,
    OrderStore,
    PaymentFact,
)
from webhook_receiver import handle_delivery

LATE_PAYMENT_POLICIES = ("review", "fulfil")


class SettingsError(ValueError):
    """The adapter is misconfigured. Raised before anything is sent."""


class OrderNotPayable(ElevenPayError):
    """``start_payment`` was asked for an order that cannot take a payment now."""

    def __init__(self, order_id: str, reason: str) -> None:
        super().__init__(f"order {order_id} is not payable: {reason}")
        self.order_id = order_id
        self.reason = reason  # unknown_order | paid | expired


class StartUncertain(ElevenPayError):
    """No usable HTTP answer: the invoice may or may not exist. Call ``start_payment`` again LATER.

    The same Idempotency-Key is reused, so the retry can only ever return the same payment. Do not
    create another order, and never a second key, for this customer's attempt.
    ``retry_not_before`` (UTC text) is set when Eleven Pay also asked you to wait; it is a floor,
    not a schedule.
    """

    def __init__(self, message: str, *, retry_not_before: str | None = None) -> None:
        super().__init__(message)
        self.retry_not_before = retry_not_before


class StartDeferred(ElevenPayError):
    """Eleven Pay rate-limited the request BEFORE doing anything: nothing was created.

    Not a failure and not an unknown outcome. The order stays payable and its Idempotency-Key is
    kept. Do not retry before ``retry_at`` (None: unusable ``Retry-After``, choose a conservative
    wait yourself); retrying is YOUR explicit decision, with the same order and the same key.
    """

    def __init__(self, order_id: str, retry_at: str | None, retry_after: int | None) -> None:
        super().__init__(f"order {order_id} was rate limited; nothing was created")
        self.order_id = order_id
        self.retry_at = retry_at
        self.retry_after = retry_after


class ReconciliationError(ElevenPayError):
    """Eleven Pay returned an invoice that does not belong to the order. Nothing was changed."""


@dataclass(frozen=True, slots=True)
class AdapterSettings:
    """Everything configurable. ``from_env`` is the normal way to build it."""

    base_url: str  # explicit: production is https://pay.eleven.kz/api
    api_key: str = ""
    webhook_secret: str = ""
    order_ttl_seconds: int = 1800
    poll_deadline_seconds: float = 600.0
    late_payment_policy: str = "review"  # review | fulfil
    orders_db: str = "orders.sqlite3"

    def __post_init__(self) -> None:
        if not self.base_url.startswith(("https://", "http://127.0.0.1")):
            raise SettingsError("ELEVENPAY_BASE_URL must be https (http only for 127.0.0.1)")
        if not self.api_key:
            raise SettingsError("ELEVENPAY_API_KEY is empty: load it from your secret store")
        if not self.webhook_secret:
            raise SettingsError("ELEVENPAY_WEBHOOK_SECRET is empty")
        if not 60 <= self.order_ttl_seconds <= 7 * 86400:
            raise SettingsError("order_ttl_seconds must be between 60 and 604800")
        if self.poll_deadline_seconds <= 0:
            raise SettingsError("poll_deadline_seconds must be positive")
        if self.late_payment_policy not in LATE_PAYMENT_POLICIES:
            raise SettingsError(f"late_payment_policy must be one of {LATE_PAYMENT_POLICIES}")

    def __repr__(self) -> str:  # a settings object must never put a secret in a log line
        return (
            f"AdapterSettings(base_url={self.base_url!r}, api_key=<redacted>, "
            f"webhook_secret=<redacted>, order_ttl_seconds={self.order_ttl_seconds}, "
            f"poll_deadline_seconds={self.poll_deadline_seconds}, "
            f"late_payment_policy={self.late_payment_policy!r})"
        )

    @classmethod
    def from_env(cls, environ: Mapping[str, str]) -> AdapterSettings:
        """Read ``ELEVENPAY_*`` variables. A missing required value stops the program."""
        try:
            base_url = environ["ELEVENPAY_BASE_URL"]
        except KeyError as error:
            raise SettingsError(
                "ELEVENPAY_BASE_URL is required (there is no default host)"
            ) from error
        try:
            return cls(
                base_url=base_url,
                api_key=environ.get("ELEVENPAY_API_KEY", ""),
                webhook_secret=environ.get("ELEVENPAY_WEBHOOK_SECRET", ""),
                order_ttl_seconds=int(environ.get("ELEVENPAY_ORDER_TTL_SECONDS", "1800")),
                poll_deadline_seconds=float(environ.get("ELEVENPAY_POLL_DEADLINE_SECONDS", "600")),
                late_payment_policy=environ.get("ELEVENPAY_LATE_PAYMENT_POLICY", "review"),
                orders_db=environ.get("ORDERS_DB", "orders.sqlite3"),
            )
        except ValueError as error:
            if isinstance(error, SettingsError):
                raise
            raise SettingsError(f"invalid numeric setting: {error}") from error


@dataclass(frozen=True, slots=True)
class StartResult:
    order_id: str
    reference: str
    #: stable UI key from ``payer_step``: sending_request | approve_in_kaspi | paid | not_sent |
    #: unconfirmed
    payer_step: str
    replayed: bool


@dataclass(frozen=True, slots=True)
class RefreshResult:
    order_id: str
    #: paid | already_paid | awaiting | not_sent | unconfirmed | late_payment | needs_review |
    #: expired | no_invoice
    outcome: str
    payer_step: str | None = None


class CheckoutService:
    def __init__(
        self,
        store: OrderStore,
        client: ElevenPayClient,
        settings: AdapterSettings,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._store = store
        self._client = client
        self._settings = settings
        self._clock = clock

    @property
    def honour_late_payment(self) -> bool:
        return self._settings.late_payment_policy == "fulfil"

    # -- 1. an order is recorded on YOUR side first ------------------------------------------

    def place_order(self, order_id: str, amount: int | str, currency: str = "KZT") -> str:
        """Record an order with YOUR amount and YOUR deadline. Returns the amount text stored.

        The amount comes from your catalogue, never from the browser. Only KZT is supported.
        """
        if currency != "KZT":
            raise InputError("only KZT is supported")
        text = format_tenge_amount(amount)
        deadline = int(self._clock()) + self._settings.order_ttl_seconds
        self._store.create_order(order_id, text, currency, expires_at=deadline)
        return text

    # -- 2. ask Eleven Pay to push the invoice -----------------------------------------------

    def start_payment(self, order_id: str, payer_phone: str) -> StartResult:
        """Create (or replay) the invoice for an order. Safe to call again with the same order."""
        self.expire_stale()
        status = self._store.status_of(order_id)
        if status is None:
            raise OrderNotPayable(order_id, "unknown_order")
        if status != AWAITING:
            raise OrderNotPayable(order_id, status)
        key = self._store.idempotency_key_for(order_id)  # chosen and stored BEFORE the request
        try:
            invoice = self._client.create_invoice(
                merchant_order_id=order_id,
                amount=self._store.amount_of(order_id),
                customer_phone=strip_phone_formatting(payer_phone),
                idempotency_key=key,
            )
        except RateLimited as error:
            if not error.after_ambiguous_attempt:
                raise StartDeferred(order_id, error.retry_at, error.retry_after) from error
            # An earlier attempt of this create got no clear answer: the payment may exist.
            self._store.note_invoice_state(order_id, "unknown")
            raise StartUncertain(
                f"no usable answer for order {order_id}; call start_payment again later (same key)",
                retry_not_before=error.retry_at,
            ) from error
        except (TransportError, ResponseFormatError) as error:
            # No answer, or an answer that is not the documented invoice: the invoice may exist.
            self._store.note_invoice_state(order_id, "unknown")
            raise StartUncertain(
                f"no usable answer for order {order_id}; call start_payment again later (same key)"
            ) from error
        # Never attach an invoice that Eleven Pay says belongs to another order.
        if invoice.merchant_order_id != order_id:
            raise ReconciliationError(f"invoice does not belong to order {order_id}")
        self._store.attach_reference(order_id, invoice.reference)
        self._store.note_invoice_state(order_id, invoice.invoice_state)
        if invoice.status == "succeeded":  # a replay of a payment that was already paid
            self._apply_verified(order_id, invoice)
        return StartResult(order_id, invoice.reference, payer_step(invoice), invoice.replayed)

    # -- 3. learn the outcome: polling path (the webhook is the other path) -----------------

    def refresh(self, order_id: str) -> RefreshResult:
        """Read the invoice once and apply it if (and only if) it is a verified settlement."""
        self.expire_stale()
        reference = self._store.reference_of(order_id)
        if reference is None:
            return RefreshResult(order_id, "no_invoice")
        invoice = self._client.get_invoice(reference)
        return self._interpret(order_id, invoice)

    def await_payment(self, order_id: str) -> RefreshResult:
        """Poll with the client's bounded back-off. ``awaiting`` after the deadline means NOT PAID
        YET, not failed: the webhook may still arrive, so nothing is cancelled and no second
        invoice is created."""
        reference = self._store.reference_of(order_id)
        if reference is None:
            return RefreshResult(order_id, "no_invoice")
        invoice, _outcome = self._client.wait_for_payment(
            reference, deadline_seconds=self._settings.poll_deadline_seconds
        )
        if invoice is None:
            return RefreshResult(order_id, "awaiting")
        return self._interpret(order_id, invoice)

    def _interpret(self, order_id: str, invoice: Invoice) -> RefreshResult:
        if invoice.merchant_order_id != order_id:
            raise ReconciliationError(f"invoice does not belong to order {order_id}")
        step = payer_step(invoice)
        if invoice.status == "succeeded":
            return RefreshResult(order_id, self._apply_verified(order_id, invoice), step)
        if invoice.invoice_state == "not_sent":
            return RefreshResult(order_id, "not_sent", step)
        if invoice.invoice_state == "unknown":
            self._store.note_invoice_state(order_id, "unknown")
            return RefreshResult(order_id, "unconfirmed", step)
        self._store.note_invoice_state(order_id, invoice.invoice_state)
        status = self._store.status_of(order_id)
        return RefreshResult(order_id, "expired" if status == EXPIRED else "awaiting", step)

    def _apply_verified(self, order_id: str, invoice: Invoice) -> str:
        """The one place the polling path turns an invoice into a paid order."""
        if not invoice.settled:  # status says succeeded but settlement is not confirmed: do not act
            return "awaiting"
        outcome = self._store.apply_payment(
            PaymentFact(order_id, invoice.reference, invoice.amount, invoice.currency),
            honour_late_payment=self.honour_late_payment,
        )
        if outcome == FULFILLED:
            return "paid"
        if outcome == ALREADY_PAID:
            return "already_paid"
        if outcome == LATE_PAYMENT:
            return "late_payment"
        return "needs_review"

    # -- 4. your deadline --------------------------------------------------------------------

    def expire_stale(self) -> list[str]:
        """Expire unpaid orders past YOUR deadline. Cancels nothing at Eleven Pay."""
        return self._store.expire_due(int(self._clock()))

    # -- 5. the webhook endpoint calls this with the RAW body --------------------------------

    def handle_webhook(self, headers: Mapping[str, str], raw_body: bytes) -> tuple[int, str]:
        return handle_delivery(
            self._store,
            self._settings.webhook_secret,
            headers,
            raw_body,
            now=int(self._clock()),
            honour_late_payment=self.honour_late_payment,
        )

    # -- reading ---------------------------------------------------------------------------

    def order_status(self, order_id: str) -> str | None:
        return self._store.status_of(order_id)


def build_service(
    environ: Mapping[str, str],
    *,
    store: OrderStore | None = None,
    client: ElevenPayClient | None = None,
    clock: Callable[[], float] = time.time,
    **client_options: Any,
) -> CheckoutService:
    """Wire a service from the environment. Tests inject ``store``, ``client`` and ``clock``."""
    settings = AdapterSettings.from_env(environ)
    return CheckoutService(
        store if store is not None else OrderStore(settings.orders_db),
        client
        if client is not None
        else ElevenPayClient(settings.base_url, settings.api_key, **client_options),
        settings,
        clock=clock,
    )


__all__ = [
    "AdapterSettings",
    "CheckoutService",
    "OrderNotPayable",
    "ReconciliationError",
    "StartDeferred",
    "RefreshResult",
    "SettingsError",
    "StartResult",
    "StartUncertain",
    "build_service",
]
