"""Eleven Pay Merchant API client for Kaspi Cashier invoices (server-side only).

Dependency-free (standard library), Python 3.10+. Run it on YOUR SERVER. The API key is a secret and
must never reach a browser, a mobile app or a repository.

What this module gets right, because the integration depends on it:

* every create carries an ``Idempotency-Key`` that the caller persists BEFORE the first request and
  reuses on every retry of that attempt (see ``order_store.OrderStore.idempotency_key_for``);
* the amount is a whole number of tenge, validated before anything is sent;
* only outcomes that cannot have created a payment are retried automatically, and always with the
  SAME key; an ambiguous result is surfaced, never "fixed" by sending a new key;
* polling is bounded, backs off, honours ``Retry-After`` and treats "no answer yet" as "not failed".
"""

from __future__ import annotations

import json
import math
import random
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

API_PREFIX = "/v1/cashier/invoices"

# Mirrors the published contract (openapi/merchant-cashier-v1.openapi.json).
_ORDER_ID = re.compile(r"[A-Za-z0-9_.:-]{1,100}")
_PHONE = re.compile(r"[0-9]{10,15}")
_WHOLE_TENGE = re.compile(r"[0-9]{1,17}(\.0{1,2})?")
_IDEMPOTENCY_KEY = re.compile(r"[\x21-\x7e]{1,255}")
_REFERENCE = re.compile(r"ep1_[a-z2-7]{26}")
_INVOICE_AMOUNT = re.compile(r"[0-9]{1,17}\.[0-9]{2}")

#: Statuses after which retrying the SAME request (same Idempotency-Key) is safe and useful.
#: ``429`` is in the set for POLLING only: a create is never retried inline after a ``429`` (below).
RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})

#: The longest a synchronous call will sleep on a provider-specified ``Retry-After``. A longer
#: period is never shortened to fit: the call stops and reports it (``RateLimited`` / ``ApiError``).
MAX_INLINE_WAIT_SECONDS = 10.0

#: ``Retry-After`` is delta-seconds: 1-9 digits, at most a year. Anything else is unusable, and is
#: reported as unusable rather than guessed (HTTP-dates are not sent by Eleven Pay).
_RETRY_AFTER = re.compile(r"[0-9]{1,9}")
MAX_RETRY_AFTER_SECONDS = 31_536_000
_ERROR_CODE = re.compile(r"[a-z0-9_]{1,64}")
_MESSAGE_LIMIT = 200

Transport = Callable[[str, str, Mapping[str, str], bytes | None, float], tuple[int, dict, bytes]]


class ElevenPayError(Exception):
    """Base class for everything this client raises."""


class ResponseFormatError(ElevenPayError):
    """Eleven Pay answered 2xx, but the body is not the documented invoice.

    Not JSON, not an object, a field missing or of the wrong type. Nothing is coerced: a malformed
    answer is never read as a success. After a CREATE the invoice may nevertheless exist, so treat
    it like a missing answer: retry later with the SAME Idempotency-Key. The message names the
    field, never its value.
    """


class InputError(ElevenPayError, ValueError):
    """Your input is invalid. Nothing was sent."""


class TransportError(ElevenPayError):
    """No HTTP answer was received. The request MAY or MAY NOT have been processed.

    Never respond to this by creating a payment with a new Idempotency-Key. Retry with the SAME key.
    """


class ApiError(ElevenPayError):
    """Eleven Pay answered with an error.

    ``retry_after`` is the VALIDATED ``Retry-After`` in whole seconds, or None (absent or unusable;
    ``retry_after_rejected`` tells those apart). ``after_ambiguous_attempt`` is True when an earlier
    attempt of the same create got no clear answer, so this refusal does NOT prove that no payment
    exists: treat it as an unknown outcome and retry later with the SAME key.
    """

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        retry_after: int | None = None,
        *,
        retry_after_rejected: bool = False,
        after_ambiguous_attempt: bool = False,
    ) -> None:
        super().__init__(f"{status} {code}: {message}")
        self.status = status
        self.code = code
        self.message = message
        self.retry_after = retry_after
        self.retry_after_rejected = retry_after_rejected
        self.after_ambiguous_attempt = after_ambiguous_attempt


class RateLimited(ApiError):
    """``429``: Eleven Pay refused BEFORE doing anything (``rate_limited``, ``payer_rate_limited``).

    A deferral, not a failure and not an unknown outcome: nothing was created by THIS request. The
    client never waits it out by itself and never retries it by itself. ``retry_at`` is the earliest
    time (UTC, ``YYYY-MM-DDTHH:MM:SSZ``, rounded up) at which a retry is allowed, computed from the
    validated ``Retry-After``; it is None when the header was absent or unusable, and then YOU
    choose a conservative wait. When ``after_ambiguous_attempt`` is True the payment may already
    exist (see ``ApiError``): that is an unknown outcome, not a clean deferral.
    """

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        retry_after: int | None = None,
        *,
        retry_at: str | None = None,
        retry_after_rejected: bool = False,
        after_ambiguous_attempt: bool = False,
    ) -> None:
        super().__init__(
            status,
            code,
            message,
            retry_after,
            retry_after_rejected=retry_after_rejected,
            after_ambiguous_attempt=after_ambiguous_attempt,
        )
        self.retry_at = retry_at


# ---------------------------------------------------------------------------- input validation


def format_tenge_amount(value: int | str | Decimal) -> str:
    """Return the API amount text (``"1500.00"``) for a positive WHOLE number of tenge.

    A fraction is refused, never rounded: the Cashier wire carries whole tenge. ``float`` is refused
    because it cannot represent money exactly.
    """
    if isinstance(value, (bool, float)):
        raise InputError("amount must be an int, a Decimal or a string, never a float")
    if isinstance(value, int):
        whole = value
    elif isinstance(value, Decimal):
        if not value.is_finite() or value != value.to_integral_value():
            raise InputError("amount must be a whole number of tenge")
        whole = int(value)
    elif isinstance(value, str):
        if not _WHOLE_TENGE.fullmatch(value):
            raise InputError("amount must be a whole number of tenge such as '1500' or '1500.00'")
        whole = int(value.split(".", 1)[0])
    else:
        raise InputError("unsupported amount type")
    if whole <= 0:
        raise InputError("amount must be positive")
    if len(str(whole)) > 17:
        raise InputError("amount is too large")
    return f"{whole}.00"


def strip_phone_formatting(raw: str) -> str:
    """Remove spaces, dashes, parentheses and one leading ``+``. Nothing else is guessed.

    Eleven Pay does not repair phone numbers, and the exact national format Kaspi expects is an open
    question (see the guide, "Open questions"). This only removes presentation characters.
    """
    cleaned = re.sub(r"[\s\-()]", "", raw)
    return cleaned[1:] if cleaned.startswith("+") else cleaned


def validate_phone(digits: str) -> str:
    if not _PHONE.fullmatch(digits):
        raise InputError("customer_phone must be 10-15 digits")
    return digits


def validate_order_id(order_id: str) -> str:
    if not _ORDER_ID.fullmatch(order_id):
        raise InputError("merchant_order_id must be 1-100 characters of A-Z a-z 0-9 _ . : -")
    return order_id


def validate_idempotency_key(key: str) -> str:
    if not _IDEMPOTENCY_KEY.fullmatch(key):
        raise InputError("Idempotency-Key must be 1-255 visible ASCII characters (no spaces)")
    return key


# ---------------------------------------------------------------------------------- responses


@dataclass(frozen=True, slots=True)
class Invoice:
    """The invoice view returned by create and read. The payer's phone is never part of it."""

    reference: str
    merchant_order_id: str | None
    status: str
    amount: str
    currency: str
    environment: str
    created_at: str
    invoice_state: str
    payer_action: str | None
    settled: bool
    replayed: bool = False

    @classmethod
    def from_json(cls, data: Mapping[str, Any], *, replayed: bool = False) -> Invoice:
        """The documented invoice (openapi ``CashierInvoice``), checked and never coerced.

        All ten fields must be present; seven are strings, two are string-or-null and ``settled``
        is a real boolean. Enum values are NOT rejected when unrecognized (the contract says to
        treat an unknown ``invoice_state`` as ``unknown``; ``payer_step`` and the checkout adapter
        already fail closed on them).
        """
        for name in (*_STRING_FIELDS, "merchant_order_id", "payer_action", "settled"):
            if name not in data:
                raise ResponseFormatError(f"unexpected response: missing {name}")
        for name in _STRING_FIELDS:
            if not isinstance(data[name], str):
                raise ResponseFormatError(f"unexpected response: {name} must be a string")
        for name in ("merchant_order_id", "payer_action"):
            if data[name] is not None and not isinstance(data[name], str):
                raise ResponseFormatError(f"unexpected response: {name} must be a string or null")
        if not isinstance(data["settled"], bool):
            raise ResponseFormatError("unexpected response: settled must be a boolean")
        if not _REFERENCE.fullmatch(data["reference"]):
            raise ResponseFormatError(
                "unexpected response: reference is not an Eleven Pay payment reference"
            )
        if not _INVOICE_AMOUNT.fullmatch(data["amount"]):
            raise ResponseFormatError(
                "unexpected response: amount must be decimal text with two decimals"
            )
        return cls(
            reference=data["reference"],
            merchant_order_id=data["merchant_order_id"],
            status=data["status"],
            amount=data["amount"],
            currency=data["currency"],
            environment=data["environment"],
            created_at=data["created_at"],
            invoice_state=data["invoice_state"],
            payer_action=data["payer_action"],
            settled=data["settled"],
            replayed=replayed,
        )


_STRING_FIELDS = (
    "reference",
    "status",
    "amount",
    "currency",
    "environment",
    "created_at",
    "invoice_state",
)


def payer_step(invoice: Invoice) -> str:
    """What to show the payer, as a stable key your UI translates.

    Fails closed: anything unrecognized is ``unconfirmed``, never ``approve_in_kaspi``.
    """
    if invoice.status == "succeeded":
        return "paid"
    if invoice.invoice_state in ("queued", "sending"):
        return "sending_request"
    if invoice.invoice_state == "sent" and invoice.payer_action == "approve_in_kaspi_app":
        return "approve_in_kaspi"
    if invoice.invoice_state == "not_sent":
        return "not_sent"
    return "unconfirmed"


# -------------------------------------------------------------------------------- transport


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def urllib_transport(
    method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float
) -> tuple[int, dict, bytes]:
    """The default transport. Never follows redirects (an API redirect is always a mistake)."""
    request = urllib.request.Request(url, data=body, method=method, headers=dict(headers))
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=timeout) as response:
            return response.status, dict(response.headers.items()), response.read()
    except urllib.error.HTTPError as error:
        return error.code, dict(error.headers.items()), error.read()
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise TransportError(f"no response from Eleven Pay: {type(error).__name__}") from error


# ----------------------------------------------------------------------------------- client


class ElevenPayClient:
    """Create and read Kaspi Cashier invoices.

    ``base_url`` is explicit on purpose. Production is ``https://pay.eleven.kz/api``.
    """

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        transport: Transport = urllib_transport,
        timeout: float = 15.0,
        sleep: Callable[[float], None] = time.sleep,
        random_fraction: Callable[[], float] = random.random,
        wall_clock: Callable[[], float] = time.time,
        max_inline_wait: float = MAX_INLINE_WAIT_SECONDS,
    ) -> None:
        if not base_url.startswith("https://") and not base_url.startswith("http://127.0.0.1"):
            raise InputError("base_url must be https (plain http is allowed only for 127.0.0.1)")
        if not api_key:
            raise InputError("api_key is empty: load it from your server's secret store")
        self._base = base_url.rstrip("/")
        self._api_key = api_key
        self._transport = transport
        self._timeout = timeout
        self._sleep = sleep
        self._random = random_fraction
        self._wall_clock = wall_clock
        self._max_inline_wait = max_inline_wait

    def __repr__(self) -> str:  # never let the key reach a log line
        return f"ElevenPayClient(base_url={self._base!r}, api_key=<redacted>)"

    # -- create ---------------------------------------------------------------------------

    def create_invoice(
        self,
        *,
        merchant_order_id: str,
        amount: int | str | Decimal,
        customer_phone: str,
        idempotency_key: str,
        max_attempts: int = 4,
    ) -> Invoice:
        """Ask Eleven Pay to push a Kaspi invoice to ``customer_phone``.

        Safe to call again with the same arguments and the same ``idempotency_key``: a repeat
        returns the SAME payment (``Invoice.replayed`` is True). Retries only what cannot have
        created a second payment, always with the same key.

        A ``429`` is NEVER retried inline: it raises ``RateLimited`` carrying the validated retry
        time. A retryable refusal whose ``Retry-After`` is longer than ``max_inline_wait`` also
        stops the call at once (the period is never shortened). Once an attempt got no clear
        answer, every later refusal carries ``after_ambiguous_attempt=True`` (an unknown outcome).
        """
        if max_attempts < 1:
            raise InputError("max_attempts must be at least 1")
        body = {
            "amount": format_tenge_amount(amount),
            "currency": "KZT",
            "merchant_order_id": validate_order_id(merchant_order_id),
            "customer_phone": validate_phone(customer_phone),
        }
        key = validate_idempotency_key(idempotency_key)
        payload = json.dumps(body, separators=(",", ":")).encode("utf-8")
        last: ElevenPayError | None = None
        ambiguous = False
        for attempt in range(1, max_attempts + 1):
            try:
                status, headers, raw = self._send(
                    "POST", API_PREFIX, payload, {"Idempotency-Key": key}
                )
            except TransportError as error:
                last = error
                ambiguous = True
                if attempt < max_attempts:
                    self._sleep(self._backoff(attempt))
                continue
            if status in (200, 201):
                replayed = _header(headers, "Idempotency-Replayed") == "true"
                return Invoice.from_json(_json(raw), replayed=replayed)
            error = self._error(status, headers, raw, ambiguous)
            if isinstance(error, RateLimited):
                raise error  # a deferral: the caller decides, later, with the SAME key
            if status in RETRYABLE_STATUSES and attempt < max_attempts:
                if error.retry_after is not None and error.retry_after > self._max_inline_wait:
                    raise error  # never shorten the period, never block for minutes
                last = error
                ambiguous = True  # a retried refusal may still hide a payment
                self._sleep(self._backoff(attempt, error.retry_after))
                continue
            raise error
        raise last if last is not None else TransportError("no attempt was made")

    # -- read -----------------------------------------------------------------------------

    def get_invoice(self, reference: str) -> Invoice:
        if not re.fullmatch(r"ep1_[a-z2-7]{26}", reference):
            raise InputError("reference is not an Eleven Pay payment reference")
        status, headers, raw = self._send("GET", f"{API_PREFIX}/{reference}", None, {})
        if status == 200:
            invoice = Invoice.from_json(_json(raw))
            # An answer about a DIFFERENT payment must never be applied to this one.
            if invoice.reference != reference:
                raise ResponseFormatError(
                    "unexpected response: reference does not match the request"
                )
            return invoice
        raise self._error(status, headers, raw, False)

    # -- poll -----------------------------------------------------------------------------

    def wait_for_payment(
        self,
        reference: str,
        *,
        deadline_seconds: float = 600.0,
        first_delay: float = 3.0,
        max_delay: float = 15.0,
        max_consecutive_errors: int = 5,
        clock: Callable[[], float] = time.monotonic,
    ) -> tuple[Invoice | None, str]:
        """Poll until the payer's step is settled for your page. Returns ``(invoice, outcome)``.

        ``outcome`` is ``paid``, ``not_sent``, ``unconfirmed`` or ``timeout``. ``timeout`` means
        "not paid YET", not "failed": the webhook can still arrive, so never cancel the order or
        create a second invoice because of it.

        A ``429`` whose ``Retry-After`` fits inside the deadline is waited out exactly (never
        shortened). One that does not fit, or whose ``Retry-After`` is unusable, raises
        ``RateLimited`` (with ``retry_at``) instead of sleeping or hammering.
        """
        started = clock()
        delay = first_delay
        errors = 0
        last: Invoice | None = None
        while True:
            try:
                last = self.get_invoice(reference)
                errors = 0
            except ApiError as error:
                if error.status == 404:
                    raise  # a wrong reference never becomes right by waiting
                if error.status not in RETRYABLE_STATUSES:
                    raise
                if isinstance(error, RateLimited) and (
                    error.retry_after_rejected
                    or (
                        error.retry_after is not None
                        and clock() - started + error.retry_after > deadline_seconds
                    )
                ):
                    raise
                errors += 1
                delay = max(delay, error.retry_after or 0)
            except TransportError:
                errors += 1
            if errors > max_consecutive_errors:
                raise ElevenPayError("too many consecutive errors while polling")
            if last is not None and errors == 0:
                if payer_step(last) == "paid":
                    return last, "paid"
                if last.invoice_state == "not_sent":
                    return last, "not_sent"
                if last.invoice_state == "unknown":
                    return last, "unconfirmed"
            if clock() - started + delay > deadline_seconds:
                return last, "timeout"
            self._sleep(delay)
            delay = min(delay * 1.5, max_delay)

    # -- internals ------------------------------------------------------------------------

    def _send(
        self, method: str, path: str, body: bytes | None, extra: Mapping[str, str]
    ) -> tuple[int, dict, bytes]:
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Accept": "application/json",
            **extra,
        }
        if body is not None:
            headers["Content-Type"] = "application/json"
        return self._transport(method, f"{self._base}{path}", headers, body, self._timeout)

    def _backoff(self, attempt: int, retry_after: float | None = None) -> float:
        delay = min(1.0 * (2 ** (attempt - 1)), 20.0) * (0.5 + self._random())
        if retry_after is not None:
            delay = max(delay, retry_after)  # honoured in full; callers bound it first
        return delay

    def _error(
        self, status: int, headers: Mapping[str, str], raw: bytes, ambiguous: bool
    ) -> ApiError:
        return _api_error(
            status,
            headers,
            raw,
            now=self._wall_clock(),
            after_ambiguous_attempt=ambiguous,
            redact=self._api_key,
        )


def _header(headers: Mapping[str, str], name: str) -> str | None:
    lowered = name.lower()
    for key, value in headers.items():
        if key.lower() == lowered:
            return value
    return None


def _json(raw: bytes) -> Mapping[str, Any]:
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ResponseFormatError("response is not valid JSON") from error
    if not isinstance(parsed, dict):
        raise ResponseFormatError("response is not a JSON object")
    return parsed


def parse_retry_after(raw: str | None) -> int | None:
    """The validated ``Retry-After`` in whole seconds, or None when absent or unusable.

    Only delta-seconds are accepted: 1-9 ASCII digits, at most one year. A negative, fractional,
    non-numeric, HTTP-date, empty or absurd value is rejected (never guessed, never "fixed").
    """
    if raw is None:
        return None
    text = raw.strip()
    if not _RETRY_AFTER.fullmatch(text):
        return None
    seconds = int(text)
    return seconds if seconds <= MAX_RETRY_AFTER_SECONDS else None


def retry_at_text(now: float, retry_after: int) -> str:
    """UTC ``YYYY-MM-DDTHH:MM:SSZ`` of ``now + retry_after``, rounded UP to the next second."""
    # timezone.utc, not datetime.UTC: the kit supports Python 3.10
    moment = datetime.fromtimestamp(math.ceil(now + retry_after), timezone.utc)  # noqa: UP017
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _api_error(
    status: int,
    headers: Mapping[str, str],
    raw: bytes,
    *,
    now: float | None = None,
    after_ambiguous_attempt: bool = False,
    redact: str = "",
) -> ApiError:
    code, message = "unknown_error", "unexpected response"
    try:
        body = json.loads(raw.decode("utf-8")) if raw else {}
    except (UnicodeDecodeError, json.JSONDecodeError):
        body = {}
    if isinstance(body, dict):
        envelope = body.get("error")
        if isinstance(envelope, dict):
            code = _safe_code(envelope.get("code"), code)
            message = _safe_message(envelope.get("message"), message, redact)
        elif "detail" in body:
            # FastAPI request validation (422): {"detail": [{"loc": [...], "type": "..."}]}
            code, message = "validation_error", "request body failed validation"
    raw_retry = _header(headers, "Retry-After")
    retry_after = parse_retry_after(raw_retry)
    rejected = raw_retry is not None and retry_after is None
    if status == 429:
        retry_at = (
            retry_at_text(time.time() if now is None else now, retry_after)
            if retry_after is not None
            else None
        )
        return RateLimited(
            status,
            code,
            message,
            retry_after,
            retry_at=retry_at,
            retry_after_rejected=rejected,
            after_ambiguous_attempt=after_ambiguous_attempt,
        )
    return ApiError(
        status,
        code,
        message,
        retry_after,
        retry_after_rejected=rejected,
        after_ambiguous_attempt=after_ambiguous_attempt,
    )


def _safe_code(value: object, default: str) -> str:
    return value if isinstance(value, str) and _ERROR_CODE.fullmatch(value) else default


def _safe_message(value: object, default: str, redact: str = "") -> str:
    if not isinstance(value, str):
        return default
    if redact:
        value = value.replace(redact, "[redacted]")  # never echo our own API key
    printable = "".join(ch for ch in value if ch.isprintable())
    return printable[:_MESSAGE_LIMIT] or default
