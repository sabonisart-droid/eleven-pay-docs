"""Send a correctly signed TEST ``payment.succeeded`` event to YOUR receiver (local testing only).

    ELEVENPAY_WEBHOOK_SECRET=any-test-secret python webhook_receiver.py          # terminal 1
    ELEVENPAY_WEBHOOK_SECRET=any-test-secret python send_test_webhook.py SHOP-10432 1500.00   # 2

It signs exactly as Eleven Pay does (``HMAC-SHA256(secret, "<t>." + raw body)``), so it exercises
your verification, your duplicate handling and your fulfilment path without touching Eleven Pay.
Use a made-up secret for your LOCAL receiver. This tool never needs, and must never be given, the
signing secret of a real endpoint.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.request


def build_event(order_id: str, amount: str, reference: str | None = None) -> bytes:
    """The compact, key-sorted JSON Eleven Pay sends (the signature covers these exact bytes)."""
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    suffix = secrets.token_hex(8)
    event = {
        "id": f"evt_test{suffix}",
        "type": "payment.succeeded",
        "schema_version": 1,
        "created_at": now,
        "data": {
            "payment": {
                "reference": reference
                or "ep1_"
                + "".join(secrets.choice("abcdefghijklmnopqrstuvwxyz234567") for _ in range(26)),
                "merchant_order_id": order_id,
                "status": "succeeded",
                "amount": amount,
                "currency": "KZT",
                "created_at": now,
            }
        },
    }
    return json.dumps(event, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def sign(secret: str, timestamp: int, raw_body: bytes) -> str:
    return hmac.new(
        secret.encode(), f"{timestamp}.".encode() + raw_body, hashlib.sha256
    ).hexdigest()


def post(url: str, secret: str, raw_body: bytes, *, timestamp: int | None = None) -> int:
    t = int(time.time()) if timestamp is None else timestamp
    event_id = json.loads(raw_body)["id"]
    request = urllib.request.Request(
        url,
        data=raw_body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "User-Agent": "ElevenPay-Webhook/1",
            "X-ElevenPay-Event-Id": event_id,
            "X-ElevenPay-Event-Type": "payment.succeeded",
            "X-ElevenPay-Signature": f"t={t},v1={sign(secret, t, raw_body)}",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310 - local test tool
            return response.status
    except urllib.error.HTTPError as error:
        return error.code


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("order_id")
    parser.add_argument("amount", help='e.g. "1500.00"')
    parser.add_argument("--url", default="http://127.0.0.1:8080/webhooks/eleven-pay")
    parser.add_argument("--replay", action="store_true", help="send the SAME event twice")
    parser.add_argument("--stale", action="store_true", help="sign with a timestamp 1 hour old")
    args = parser.parse_args()
    secret = os.environ["ELEVENPAY_WEBHOOK_SECRET"]
    body = build_event(args.order_id, args.amount)
    timestamp = int(time.time()) - 3600 if args.stale else None
    sys.stdout.write(
        f"first delivery  -> HTTP {post(args.url, secret, body, timestamp=timestamp)}\n"
    )
    if args.replay:
        sys.stdout.write(f"second delivery -> HTTP {post(args.url, secret, body)}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
