"""Where "no duplicate fulfilment" is decided: orders, idempotency keys and webhook events.

This is a SQLite sketch of the tables and transactions YOUR database needs. The mechanisms matter,
not SQLite:

* the Idempotency-Key is stored with the order BEFORE the first request, so a crash or a timeout can
  always be retried with the SAME key (a lost response must never lead to a second payment);
* the payment is applied to the order by ONE conditional update
  (``... WHERE status = 'awaiting_payment'``), so however many times and through however many paths
  (webhook, webhook retry, polling) the news arrives, the order is fulfilled once;
* the webhook ``event id`` is recorded in the same transaction, which makes a redelivery a no-op;
* the fulfilment itself is an OUTBOX row written in the same transaction, never a side effect inside
  it: a separate worker ships the goods and marks the row done;
* an order may EXPIRE on your side (``expires_at``). Eleven Pay does not expire or cancel a payment
  (an unpaid invoice stays ``pending`` and the payer can still pay it), so a verified settlement can
  arrive for an order you already gave up on. That is a late payment: by default it is recorded for
  a human (``late_payment_after_expiry``), never silently dropped and never silently fulfilled.
"""

from __future__ import annotations

import sqlite3
import threading
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

AWAITING = "awaiting_payment"
PAID = "paid"
EXPIRED = "expired"

# Outcomes of applying a payment to an order.
FULFILLED = "fulfilled"  # this call moved the order to paid and queued the fulfilment
DUPLICATE = "duplicate"  # this event was already processed
ALREADY_PAID = "already_paid"  # the order was already paid by another path; nothing to do
NEEDS_REVIEW = "needs_review"  # unknown order, or amount/currency/reference does not match
LATE_PAYMENT = "late_payment"  # verified settlement for an order that expired here; money was taken

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    order_id          TEXT PRIMARY KEY,
    amount            TEXT NOT NULL,                  -- "1500.00"
    currency          TEXT NOT NULL,
    status            TEXT NOT NULL CHECK (status IN ('awaiting_payment', 'paid', 'expired')),
    idempotency_key   TEXT UNIQUE,                    -- chosen BEFORE the first create request
    payment_reference TEXT UNIQUE,                    -- ep1_..., from the create response
    paid_at           TEXT,
    expires_at        INTEGER,                        -- unix seconds; NULL = never expires here
    invoice_state     TEXT                            -- last invoice_state seen (queued/sent/...)
);
CREATE TABLE IF NOT EXISTS processed_events (
    event_id    TEXT PRIMARY KEY,                     -- X-ElevenPay-Event-Id / body "id"
    received_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS fulfilment_outbox (
    order_id TEXT PRIMARY KEY,                        -- at most ONE fulfilment per order
    done     INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS review_queue (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id   TEXT,
    order_id   TEXT,
    reason     TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


@dataclass(frozen=True, slots=True)
class PaymentFact:
    """What a verified source (webhook or poll) says was paid."""

    order_id: str
    reference: str
    amount: str
    currency: str


def _now() -> str:
    return datetime.now(UTC).isoformat()


class OrderStore:
    def __init__(self, path: str = ":memory:") -> None:
        # isolation_level=None: we issue BEGIN IMMEDIATE ourselves, so a writer locks first.
        self._connection = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._connection.execute("PRAGMA foreign_keys = ON")
        self._lock = threading.Lock()  # one connection shared between threads in this sketch
        self._connection.executescript(SCHEMA)

    def close(self) -> None:
        self._connection.close()

    # -- orders and keys ---------------------------------------------------------------------

    def create_order(
        self,
        order_id: str,
        amount: str,
        currency: str = "KZT",
        *,
        expires_at: int | None = None,
    ) -> None:
        """Record an order. ``expires_at`` (unix seconds) is YOUR deadline, not Eleven Pay's."""
        self._connection.execute(
            "INSERT INTO orders (order_id, amount, currency, status, expires_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (order_id, amount, currency, AWAITING, expires_at),
        )

    def idempotency_key_for(self, order_id: str) -> str:
        """Return the order's Idempotency-Key, choosing and storing it on first use.

        Call this BEFORE the first create request and reuse the result for every retry.
        """
        with self._lock:
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                self._connection.execute(
                    "UPDATE orders SET idempotency_key = ? "
                    "WHERE order_id = ? AND idempotency_key IS NULL",
                    (str(uuid.uuid4()), order_id),
                )
                row = self._connection.execute(
                    "SELECT idempotency_key FROM orders WHERE order_id = ?", (order_id,)
                ).fetchone()
                self._connection.execute("COMMIT")
            except BaseException:
                self._connection.execute("ROLLBACK")
                raise
        if row is None:
            raise KeyError(order_id)
        return str(row[0])

    def attach_reference(self, order_id: str, reference: str) -> None:
        """Remember the payment reference from the create response."""
        self._connection.execute(
            "UPDATE orders SET payment_reference = ? "
            "WHERE order_id = ? AND (payment_reference IS NULL OR payment_reference = ?)",
            (reference, order_id, reference),
        )

    def amount_of(self, order_id: str) -> str:
        """The amount YOU recorded for the order: what you charge, never what a request claims."""
        row = self._connection.execute(
            "SELECT amount FROM orders WHERE order_id = ?", (order_id,)
        ).fetchone()
        if row is None:
            raise KeyError(order_id)
        return str(row[0])

    def reference_of(self, order_id: str) -> str | None:
        row = self._connection.execute(
            "SELECT payment_reference FROM orders WHERE order_id = ?", (order_id,)
        ).fetchone()
        return None if row is None or row[0] is None else str(row[0])

    def note_invoice_state(self, order_id: str, invoice_state: str) -> None:
        self._connection.execute(
            "UPDATE orders SET invoice_state = ? WHERE order_id = ?", (invoice_state, order_id)
        )

    def invoice_state_of(self, order_id: str) -> str | None:
        row = self._connection.execute(
            "SELECT invoice_state FROM orders WHERE order_id = ?", (order_id,)
        ).fetchone()
        return None if row is None or row[0] is None else str(row[0])

    def expire_due(self, now: int) -> list[str]:
        """Expire every UNPAID order whose deadline has passed. Returns the order ids.

        Only ``awaiting_payment`` orders move, in one conditional update, so a paid order can never
        be expired and a concurrent payment either wins before it or lands as a late payment.
        This does NOT cancel anything at Eleven Pay: an invoice already sent stays payable there.
        """
        with self._lock:
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                rows = self._connection.execute(
                    "SELECT order_id FROM orders WHERE status = ? AND expires_at IS NOT NULL "
                    "AND expires_at <= ? ORDER BY order_id",
                    (AWAITING, now),
                ).fetchall()
                for (order_id,) in rows:
                    self._connection.execute(
                        "UPDATE orders SET status = ? WHERE order_id = ? AND status = ?",
                        (EXPIRED, order_id, AWAITING),
                    )
                self._connection.execute("COMMIT")
            except BaseException:
                self._connection.execute("ROLLBACK")
                raise
        return [str(r[0]) for r in rows]

    def status_of(self, order_id: str) -> str | None:
        row = self._connection.execute(
            "SELECT status FROM orders WHERE order_id = ?", (order_id,)
        ).fetchone()
        return None if row is None else str(row[0])

    # -- applying a payment ------------------------------------------------------------------

    def apply_payment(
        self,
        fact: PaymentFact,
        *,
        event_id: str | None = None,
        honour_late_payment: bool = False,
    ) -> str:
        """Apply a verified payment to its order exactly once. Returns an outcome constant.

        Used by BOTH the webhook handler and the poller: the conditional update, not the event id,
        is what guarantees a single fulfilment however the news arrives.

        ``honour_late_payment``: what to do with a verified payment for an order that has already
        expired here. False (default) records it for a human and returns ``LATE_PAYMENT``; True
        fulfils the order (policy "the customer paid, ship it"). Either way the money is never lost.
        """
        with self._lock:
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                outcome = self._apply(fact, event_id, honour_late_payment)
                self._connection.execute("COMMIT")
            except BaseException:
                self._connection.execute("ROLLBACK")
                raise
        return outcome

    def _apply(self, fact: PaymentFact, event_id: str | None, honour_late_payment: bool) -> str:
        c = self._connection
        if event_id is not None:
            try:
                c.execute(
                    "INSERT INTO processed_events (event_id, received_at) VALUES (?, ?)",
                    (event_id, _now()),
                )
            except sqlite3.IntegrityError:
                return DUPLICATE
        row = c.execute(
            "SELECT amount, currency, status, payment_reference FROM orders WHERE order_id = ?",
            (fact.order_id,),
        ).fetchone()
        if row is None:
            return self._review(event_id, fact.order_id, "unknown_order")
        amount, currency, status, known_reference = row
        if currency != fact.currency or not _same_amount(amount, fact.amount):
            return self._review(event_id, fact.order_id, "amount_or_currency_mismatch")
        if known_reference is not None and known_reference != fact.reference:
            return self._review(event_id, fact.order_id, "reference_mismatch")
        if status == EXPIRED and not honour_late_payment:
            self._review(event_id, fact.order_id, "late_payment_after_expiry")
            return LATE_PAYMENT
        if status == PAID:
            # Paid already (e.g. polling got there first). Verify it was THIS payment.
            return (
                ALREADY_PAID
                if known_reference == fact.reference
                else self._review(event_id, fact.order_id, "paid_by_a_different_payment")
            )
        changed = c.execute(
            "UPDATE orders SET status = ?, payment_reference = ?, paid_at = ? "
            "WHERE order_id = ? AND status IN (?, ?)",
            (PAID, fact.reference, _now(), fact.order_id, AWAITING, EXPIRED),
        ).rowcount
        if changed != 1:  # pragma: no cover - BEGIN IMMEDIATE makes this unreachable here
            return ALREADY_PAID
        c.execute("INSERT OR IGNORE INTO fulfilment_outbox (order_id) VALUES (?)", (fact.order_id,))
        return FULFILLED

    def _review(self, event_id: str | None, order_id: str, reason: str) -> str:
        self._connection.execute(
            "INSERT INTO review_queue (event_id, order_id, reason, created_at) VALUES (?, ?, ?, ?)",
            (event_id, order_id, reason, _now()),
        )
        return NEEDS_REVIEW

    # -- reading back ------------------------------------------------------------------------

    def pending_fulfilments(self) -> list[str]:
        rows = self._connection.execute(
            "SELECT order_id FROM fulfilment_outbox WHERE done = 0 ORDER BY order_id"
        ).fetchall()
        return [str(r[0]) for r in rows]

    def mark_fulfilled(self, order_id: str) -> None:
        self._connection.execute(
            "UPDATE fulfilment_outbox SET done = 1 WHERE order_id = ?", (order_id,)
        )

    def review_reasons(self) -> list[str]:
        rows = self._connection.execute("SELECT reason FROM review_queue ORDER BY id").fetchall()
        return [str(r[0]) for r in rows]


def _same_amount(stored: str, received: str) -> bool:
    try:
        return Decimal(stored) == Decimal(received)
    except InvalidOperation:
        return False
