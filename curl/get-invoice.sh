#!/usr/bin/env bash
# Read an invoice's status with cURL.
#
#   ./get-invoice.sh ep1_xxxxxxxxxxxxxxxxxxxxxxxxxx
#
# Poll politely: every 3-5 seconds while the payer is on your page, with a deadline, honouring
# Retry-After on 429. The webhook is the authority; polling only improves your page.
set -euo pipefail

reference="${1:?usage: get-invoice.sh PAYMENT_REFERENCE}"
: "${ELEVENPAY_BASE_URL:?set ELEVENPAY_BASE_URL (production: https://pay.eleven.kz/api)}"
: "${ELEVENPAY_API_KEY:?set ELEVENPAY_API_KEY from your secret store}"

case "$ELEVENPAY_BASE_URL" in
  https://*|http://127.0.0.1*) ;;
  *) echo "ELEVENPAY_BASE_URL must be https (http only for 127.0.0.1)" >&2; exit 2 ;;
esac
printf '%s' "$reference" | grep -Eq '^ep1_[a-z2-7]{26}$' \
  || { echo "not an Eleven Pay payment reference (ep1_ + 26 characters)" >&2; exit 2; }

header_file="$(umask 077; mktemp)"
trap 'rm -f "$header_file"' EXIT
printf 'Authorization: Bearer %s\n' "$ELEVENPAY_API_KEY" > "$header_file"

curl --silent --show-error --max-time 20 \
  --header @"$header_file" \
  --header "Accept: application/json" \
  --write-out '\nHTTP %{http_code}\n' \
  "${ELEVENPAY_BASE_URL%/}/v1/cashier/invoices/${reference}"
