#!/usr/bin/env bash
# Send a correctly signed TEST payment.succeeded event to YOUR receiver (local testing only).
#
#   ELEVENPAY_WEBHOOK_SECRET=any-test-secret ./send-test-webhook.sh SHOP-10432 1500.00 [URL]
#
# It signs exactly as Eleven Pay does: HMAC-SHA256(secret, "<t>." + raw body), lowercase hex.
# Use a made-up secret for your LOCAL receiver. This tool never needs, and must never be given, the
# signing secret of a real endpoint.
set -euo pipefail

order_id="${1:?usage: send-test-webhook.sh ORDER_ID AMOUNT [URL]}"
amount="${2:?amount, e.g. 1500.00}"
url="${3:-http://127.0.0.1:8080/webhooks/eleven-pay}"
: "${ELEVENPAY_WEBHOOK_SECRET:?set a test secret that your local receiver also uses}"

now="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
t="$(date -u +%s)"
suffix="$(head -c 8 /dev/urandom | od -An -tx1 | tr -d ' \n')"
body="{\"created_at\":\"${now}\",\"data\":{\"payment\":{\"amount\":\"${amount}\",\"created_at\":\"${now}\",\"currency\":\"KZT\",\"merchant_order_id\":\"${order_id}\",\"reference\":\"ep1_aaaaaaaaaaaaaaaaaaaaaaaaaa\",\"status\":\"succeeded\"}},\"id\":\"evt_test${suffix}\",\"schema_version\":1,\"type\":\"payment.succeeded\"}"
# The key is the secret as text; the message is "<t>." followed by the exact body bytes.
signature="$(printf '%s.%s' "$t" "$body" | openssl dgst -sha256 -hmac "$ELEVENPAY_WEBHOOK_SECRET" -hex | sed 's/^.* //')"

curl --silent --show-error --max-time 10 \
  --header "Content-Type: application/json" \
  --header "User-Agent: ElevenPay-Webhook/1" \
  --header "X-ElevenPay-Event-Id: evt_test${suffix}" \
  --header "X-ElevenPay-Event-Type: payment.succeeded" \
  --header "X-ElevenPay-Signature: t=${t},v1=${signature}" \
  --write-out '\nHTTP %{http_code}\n' \
  --data-binary "$body" \
  "$url"
