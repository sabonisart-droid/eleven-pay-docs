"""Verify an Eleven Pay webhook signature. Pure functions, standard library only.

The rule, in full:

1. Take the RAW request body bytes. Do not parse and re-encode them first: the signature covers the
   exact bytes Eleven Pay sent.
2. Parse ``X-ElevenPay-Signature``: ``t=<unix seconds>,v1=<hex>[,v1=<hex>...]``. During a secret
   rotation there are two ``v1`` values (new first, previous second); accept the delivery if ANY
   matches. Ignore signature schemes you do not know (``v2=...``).
3. Reject if ``|now - t|`` is more than 300 seconds. Eleven Pay signs every delivery attempt at the
   moment it sends it, so a genuine retry always carries a fresh ``t``; an old ``t`` is a replay.
4. Compute ``HMAC-SHA256(key = your signing secret as UTF-8, message = "<t>." + raw body)`` as
   lowercase hex and compare in CONSTANT time.
5. Only after all of that, parse the JSON.
"""

from __future__ import annotations

import hashlib
import hmac
import re
from dataclasses import dataclass

TOLERANCE_SECONDS = 300
SIGNATURE_HEADER = "X-ElevenPay-Signature"

_TIMESTAMP = re.compile(r"[0-9]{1,12}")


@dataclass(frozen=True, slots=True)
class VerifyResult:
    valid: bool
    #: ok | missing_header | malformed_header | timestamp_out_of_tolerance | signature_mismatch
    reason: str


def _parse(header: str) -> tuple[int, list[str]] | None:
    timestamps: list[str] = []
    signatures: list[str] = []
    for part in header.split(","):
        key, separator, value = part.strip().partition("=")
        if not separator:
            return None
        if key == "t":
            timestamps.append(value)
        elif key == "v1":
            signatures.append(value)
        # any other key (a future v2, ...) is ignored
    if len(timestamps) != 1 or not _TIMESTAMP.fullmatch(timestamps[0]) or not signatures:
        return None
    return int(timestamps[0]), signatures


def verify_signature(
    secret: str | bytes,
    signature_header: str | None,
    raw_body: bytes,
    *,
    now: int,
    tolerance: int = TOLERANCE_SECONDS,
) -> VerifyResult:
    """Return whether the delivery is authentic and fresh. Never raises on bad input."""
    if signature_header is None:
        return VerifyResult(False, "missing_header")
    parsed = _parse(signature_header)
    if parsed is None:
        return VerifyResult(False, "malformed_header")
    timestamp, candidates = parsed
    if abs(now - timestamp) > tolerance:
        return VerifyResult(False, "timestamp_out_of_tolerance")
    key = secret.encode("utf-8") if isinstance(secret, str) else secret
    expected = hmac.new(key, f"{timestamp}.".encode() + raw_body, hashlib.sha256).hexdigest()
    matched = False
    for candidate in candidates:  # no early exit: the time taken must not depend on which matched
        matched |= hmac.compare_digest(expected.encode("ascii"), candidate.encode("utf-8"))
    return VerifyResult(True, "ok") if matched else VerifyResult(False, "signature_mismatch")
