#!/usr/bin/env bash
# Create a Kaspi Cashier invoice with cURL.
#
#   export ELEVENPAY_BASE_URL=https://pay.eleven.kz/api   # production
#   export ELEVENPAY_API_KEY=...                           # from your secret store, never typed in a shared shell
#   ./create-invoice.sh SHOP-10432 1500 77001234567 [IDEMPOTENCY_KEY]
#
# SAVE the Idempotency-Key the script prints, next to the order, BEFORE you rely on the result. If
# the call times out, run the script again with THE SAME key: you get the same payment back, never a
# second one. Never generate a new key for the same order after a timeout.
#
# Until your organization has connected its Kaspi Cashier in the cabinet this answers 409
# (e.g. cashier_not_authorized). There is NO Cashier sandbox: a live key creates a REAL Kaspi invoice.
set -euo pipefail

order_id="${1:?usage: create-invoice.sh ORDER_ID AMOUNT_TENGE PHONE_DIGITS [IDEMPOTENCY_KEY]}"
amount="${2:?amount in whole tenge, e.g. 1500}"
phone="${3:?phone digits only, 10-15 digits, e.g. 77001234567}"

# A random v4 UUID from whatever this machine has (Linux, macOS, Git Bash on Windows).
new_uuid() {
  if [ -r /proc/sys/kernel/random/uuid ]; then cat /proc/sys/kernel/random/uuid
  elif command -v uuidgen >/dev/null 2>&1; then uuidgen | tr 'A-Z' 'a-z'
  elif command -v openssl >/dev/null 2>&1; then
    h="$(openssl rand -hex 16)"
    v="$(printf '%x' $(( (0x${h:16:1} & 3) | 8 )))"   # RFC 4122 variant: 8, 9, a or b
    printf '%s-%s-4%s-%s%s-%s\n' "${h:0:8}" "${h:8:4}" "${h:13:3}" "$v" "${h:17:3}" "${h:20:12}"
  else echo "no UUID source found: pass an Idempotency-Key as the 4th argument" >&2; return 1
  fi
}
key="${4:-$(new_uuid)}"

: "${ELEVENPAY_BASE_URL:?set ELEVENPAY_BASE_URL (production: https://pay.eleven.kz/api)}"
: "${ELEVENPAY_API_KEY:?set ELEVENPAY_API_KEY from your secret store}"

case "$ELEVENPAY_BASE_URL" in
  https://*|http://127.0.0.1*) ;;
  *) echo "ELEVENPAY_BASE_URL must be https (http only for 127.0.0.1)" >&2; exit 2 ;;
esac

# Validate BEFORE sending. A fraction is refused, never rounded.
printf '%s' "$amount" | grep -Eq '^[1-9][0-9]{0,16}(\.0{1,2})?$' \
  || { echo "amount must be a whole number of tenge, e.g. 1500 or 1500.00" >&2; exit 2; }
printf '%s' "$phone" | grep -Eq '^[0-9]{10,15}$' \
  || { echo "phone must be 10-15 digits (no +, spaces or dashes)" >&2; exit 2; }
printf '%s' "$order_id" | grep -Eq '^[A-Za-z0-9_.:-]{1,100}$' \
  || { echo "order id must be 1-100 characters of A-Z a-z 0-9 _ . : -" >&2; exit 2; }
printf '%s' "$key" | grep -Eq '^[!-~]{1,255}$' \
  || { echo "idempotency key must be 1-255 visible ASCII characters" >&2; exit 2; }
whole="${amount%%.*}"

# The key goes through a private file, so it never appears in the process list or shell history.
header_file="$(umask 077; mktemp)"
trap 'rm -f "$header_file"' EXIT
printf 'Authorization: Bearer %s\n' "$ELEVENPAY_API_KEY" > "$header_file"

echo "Idempotency-Key: $key   <- keep this with order $order_id" >&2
curl --silent --show-error --max-time 20 \
  --header @"$header_file" \
  --header "Idempotency-Key: $key" \
  --header "Content-Type: application/json" \
  --write-out '\nHTTP %{http_code}\n' \
  --data "{\"amount\":\"${whole}.00\",\"currency\":\"KZT\",\"merchant_order_id\":\"${order_id}\",\"customer_phone\":\"${phone}\"}" \
  "${ELEVENPAY_BASE_URL%/}/v1/cashier/invoices"
