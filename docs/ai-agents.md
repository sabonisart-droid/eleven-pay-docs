# Eleven Pay: AI agent integration guide

Source: https://pay.eleven.kz/docs/ru/ai-agents (the guide body is in English on the site too).

**Audience:** an AI coding agent (or a developer) integrating a merchant website with Eleven Pay
without access to the Eleven Pay source repository. Language of this guide: English (identifiers are exact).
Human documentation in Kazakh and Russian starts at [Quickstart](https://pay.eleven.kz/docs/ru/quickstart).

> [!WARNING] Status — read first
> - Real payment acceptance through Kaspi Cashier invoices is **live** for organizations that connected
>   their Cashier in the merchant cabinet. The `v1` API changes additively (see the
>   [Changelog](https://pay.eleven.kz/docs/ru/changelog)); Kaspi may restrict Kaspi Pay acceptance on its side.
> - There is **no sandbox with real money**: a live invoice sends a real payment request to a real phone.
>   Validate everything you build **offline with mocks** first.
> - The API base URL is **`https://pay.eleven.kz/api`**. Keep it a **configurable** value (`ELEVENPAY_BASE_URL`), never
>   a literal in code; do not use any other host.
> - This documentation is served from `https://pay.eleven.kz/docs/`; the machine-readable contract is
>   `/docs/openapi.json` on the same host. The portal is static: it is **not** the API and accepts no calls.
> - Eleven Pay is an independent service. It is not operated by, endorsed by or affiliated with Kaspi.kz or
>   any bank; names of third-party services appear only to describe what the API does.

## 0. Ground rules (hard constraints)

1. **Do not change, disable or replace the merchant's existing live payment integration** unless a human
   owner explicitly approves that exact change. Add the new path **behind a feature flag that is OFF by
   default**.
2. **Never read, print, log or commit secrets** (`.env`, API keys, webhook secrets, tokens, passwords,
   service-account files). Refer to them by variable *name* only. Never put a real key in a test.
3. **Never call a live payment API** while developing. Use the offline kits and mocks below.
4. **Do not guess** repository paths, hosts, tenant identifiers or legal-entity mappings. If a fact is not
   in the merchant's repository or in this documentation, mark it `UNKNOWN` and ask the owner.
5. **No database migration or destructive change without separate human approval.** If your design needs
   one, stop at that boundary and report the exact prerequisite.
6. **Do not commit, push or deploy** unless asked.

## 1. Machine-readable entry points

| What | Where |
|---|---|
| OpenAPI 3.1 contract (ten public operations, including `POST /v1/payments`, which is deprecated and answers `410`) | [`/openapi.json`](https://pay.eleven.kz/docs/openapi.json) |
| Agent index | [`/llms.txt`](https://pay.eleven.kz/docs/llms.txt) |
| Tested Python + Node.js kits, shared lifecycle vectors, cURL scripts | [`/downloads/eleven-pay-merchant-kit.zip`](https://pay.eleven.kz/docs/downloads/eleven-pay-merchant-kit.zip) |
| Human pages | [Cashier invoices](https://pay.eleven.kz/docs/ru/cashier/overview) · [Create](https://pay.eleven.kz/docs/ru/cashier/create) · [Payer name lookup](https://pay.eleven.kz/docs/ru/cashier/client-lookup) · [Status](https://pay.eleven.kz/docs/ru/cashier/status) · [Webhooks](https://pay.eleven.kz/docs/ru/webhooks/overview) · [Webhook testing](https://pay.eleven.kz/docs/ru/webhooks/testing) · [Idempotency](https://pay.eleven.kz/docs/ru/payments/idempotency) · [Errors](https://pay.eleven.kz/docs/ru/api/errors) |

The OpenAPI `servers` entry is `https://pay.eleven.kz/api`. Read it from configuration (`ELEVENPAY_BASE_URL`) in code.

## 1a. What to ask the human (exact cabinet clicks)

The merchant is often not a programmer. Ask for these in their language, quoting the cabinet labels
exactly (Kazakh / Russian), and tell them where to paste each value:

| Need | Direct link | Clicks (kk / ru) |
|---|---|---|
| Kaspi cashier connected | `https://pay.eleven.kz/app/integrations` | «Kaspi кассир» shows an active connection |
| API key | `https://pay.eleven.kz/app/developers/api-keys?preset=site` (opens the create dialog pre-filled) | «Әзірлеушілерге» → «API кілттері» → «Кілт жасау» / «Разработчикам» → «API-ключи» → «Создать ключ»; environment «Нақты орта» / «Рабочая среда»; permissions `cashier.invoice.create` and `payment.read` (the link ticks exactly these); add `cashier.client.read` only for the optional payer name lookup and `payment.create` («Төлем жасауға сұрау жіберу» / «Отправка запроса на создание платежа») only for payment links; «Жасау» / «Создать». Shown once → `ELEVENPAY_API_KEY` |
| Webhook | `https://pay.eleven.kz/app/developers/webhooks?add=1` | «Webhook қосу» / «Добавить webhook» → «HTTPS мекенжайы» / «HTTPS-адрес» → «Қосу» / «Добавить». Secret shown once → `ELEVENPAY_WEBHOOK_SECRET` |
| Webhook check | same page | «Тест хабарлама жіберу» / «Отправить тестовое событие»; the delivery history shows your HTTP status |

Secrets go only into the project's git-ignored env file locally and into the hosting provider's
environment-variable settings in production; never into chat, code, logs or the browser bundle.
A ready copy-paste prompt for humans is on the page [Connect with AI in one prompt](https://pay.eleven.kz/docs/ru/ai-prompt).

## 2. Inspect the merchant's real application (read-only)

Find these facts in the **actual** repository (do not assume the framework):

- framework and runtime; language; package manager; test, lint and type-check commands;
- database, ORM, and how migrations are applied;
- authentication and user accounts (who may pay for what);
- the **order / purchase lifecycle**: tables, statuses, who creates orders, where totals are computed
  (including discounts and promo codes — Eleven Pay requires a **whole number of tenge**);
- the **existing payment integration(s)** and the exact code path that marks an order paid;
- **fulfilment**: what happens after payment (unlock content, issue a certificate, grant credits) and
  whether it is already idempotent;
- background jobs, cron, webhook routes, and existing environment-variable naming and validation;
- i18n/UI rules and any CI checks (secret scans, text policy) your change must satisfy.

Write the findings down before designing. Mark every unverified item `UNKNOWN`.

## 3. Map the merchant's domain to Eleven Pay

| Merchant side | Eleven Pay field | Rule |
|---|---|---|
| order id | `merchant_order_id` | 1–100 chars `A-Za-z0-9_.:-`; stable; one invoice per order |
| payable total | `amount` | string, two decimals, **whole tenge** (`"1500.00"`); take it from the **database**, never the browser; refuse (do not round) fractional totals |
| currency | `currency` | only `"KZT"` |
| payer phone | `customer_phone` | `"7"` + 10 digits, e.g. `"77001234567"`: strip spaces, dashes, parentheses and a leading `+`; a leading `8` or `7` before the 10 digits is the country prefix and becomes `7`; the 10 digits must start with a Kazakhstan mobile code (700 701 702 705 706 707 708 747 750 751 760–764 771 775 776 777 778). Anything else: ask the payer to correct it, never guess (a wrong number is accepted by the API but the payment cannot reach the payer) |
| unpaid-invoice timeout (optional) | `expires_in_minutes` | integer 5–1440; omit to use the cabinet setting (off by default). A Kaspi-confirmed auto-cancel ends `expired` (`payment.expired`) |
| retry identity | `Idempotency-Key` header | 1–255 visible ASCII; **stable per order**: a random value (e.g. a UUID) created with the order and stored with it **before** the first request, not derived from the order id; **never** generate a new one on retry |
| returned `reference` | store with the order | `ep1_…`; needed for `GET` reconciliation |

State worth persisting per order (so a process restart can recover): idempotency key, `reference`
(after the first response), last `invoice_state`, order deadline, processed webhook event ids.

## 4. Configure

Use environment variables read **only on the server**: `ELEVENPAY_ENABLED` (your feature flag, default
off), `ELEVENPAY_BASE_URL`, `ELEVENPAY_API_KEY`, `ELEVENPAY_WEBHOOK_SECRET`. If any is missing or invalid
the integration must stay **off** and the existing payment path must continue unchanged. Keys have the
shape `ep_<env>_<keyid>_<secret>`; cashier invoices require a `live` key with capability
`cashier.invoice.create` (+ `payment.read` for reads). Never expose these to a browser bundle.

## 5. Create the invoice

`POST {ELEVENPAY_BASE_URL}/v1/cashier/invoices` — headers `Authorization: Bearer <key>`,
`Idempotency-Key`, `Content-Type: application/json`; body exactly
`{"amount":"1500.00","currency":"KZT","merchant_order_id":"…","customer_phone":"…"}`, plus the optional
integer `expires_in_minutes` (no other fields).
Response `201` (or `200` for a replay; header `Idempotency-Replayed`):
`reference, merchant_order_id, status, amount, currency, environment, created_at, invoice_state,
payer_action, settled, cancel_state, expires_at` (`expires_at` is set only while `payer_action` is).

- **No provider call happens inside the request.** The invoice is queued; `invoice_state` moves
  `queued → sending → sent` in the background.
- Tell the payer to approve in their app **only** when `payer_action == "approve_in_kaspi_app"`.
- Verify the response matches your order (`merchant_order_id`, `amount`, `currency`) before trusting it.
- **One attempt = one request.** Do not add blind retries. On transport failure the outcome is
  *unknown*: retry **later with the same key and same body** (the original invoice is returned).
- `402 payment_required` / `402 invoice_quota_exceeded`: the merchant's Eleven Pay plan is unpaid or its
  paid-invoice limit is reached. Nothing was created. Show the payer only a neutral "payment is
  temporarily unavailable, please try again later" (never the reason: it is the merchant's business),
  keep the order payable, alert the owner internally, and do not loop retries.
- `429 payer_rate_limited` (`Retry-After: 3600`): more than 10 invoices to this phone in the last hour.
  Do not retry while the payer waits; tell them to approve the request already sent or try later.
- A `422` for a malformed or extra field has FastAPI's body `{"detail":[…]}` and no `error` key; every
  other error is `{"error":{"code","message"}}`. Read both shapes. Any code you do not handle: neutral
  message to the payer, order stays unpaid, alert the owner, never a second invoice for it.
- Optional, before the invoice: `POST {ELEVENPAY_BASE_URL}/v1/cashier/clients/lookup` with
  `{"phone":"…"}` (capability `cashier.client.read`) returns only a **masked** owner name
  (`display_name`, e.g. `"Тест Т."`) so the payer can confirm the number. It creates nothing and is not
  billed. `77000000001` → `active`, `77000000404` → `not_found` (reserved numbers for tests).

## 6. Register the webhook

A human owner or admin does this in the merchant cabinet (`/app/developers/webhooks`), **before the first
payment**: an HTTPS URL with a domain host (no IP literal), default port, no credentials/query/fragment,
no redirects. One enabled endpoint per organization. The signing secret is shown **once**; store it as
`ELEVENPAY_WEBHOOK_SECRET`. After deploying your handler, ask the owner to press the cabinet's
test-event button: it sends `webhook.test` (`data.test == true`, no payment) through the normal signed
delivery, and the cabinet's delivery history shows your HTTP status. Answer it with `2xx` and **never**
fulfil on it. See [Webhook testing](https://pay.eleven.kz/docs/ru/webhooks/testing).

## 7. Verify settlement before fulfilment

Treat an order as paid **only** from a verified settlement:

1. Read the **raw request bytes** (no body parser in front of the verifier).
2. Header `X-ElevenPay-Signature: t=<unix>,v1=<hex>[,v1=<hex>…]` — accept if **any** `v1` equals
   `hex(HMAC_SHA256(secret_utf8, "<t>." + raw_body))`; compare in constant time; reject if
   `|now − t| > 300` seconds; ignore unknown schemes (`v2=…`).
3. Only then parse JSON. Fulfil only on `type == "payment.succeeded"` with
   `data.payment.status == "succeeded"`. `payment.expired`, `payment.cancelled` and `payment.failed`
   close the payment without money (no fulfilment; an `expired` payment can still become `succeeded`,
   see §9); `refund.succeeded` / `refund.failed` report a refund; `webhook.test` is a connectivity check.
   Ignore unknown types with `2xx`.
4. Deduplicate on `X-ElevenPay-Event-Id` / body `id`.
5. Match **order, amount and currency** to your database; mismatch → manual review, **no** fulfilment.
6. In **one transaction**: record the event id, move the order with a **conditional update**
   (`… WHERE status = 'awaiting_payment'` / your equivalent) and enqueue fulfilment (outbox). Ship the
   goods from the outbox, not inside the handler.
7. Return `2xx` only after durable recording. Your own failure → `5xx` (Eleven Pay retries).

Alternative/second source: `GET /v1/cashier/invoices/{reference}` → paid only if `status == "succeeded"`
**and** `settled == true`. A `201`, `payer_action`, the end of your polling, or the payer returning to
your site is **never** proof of payment. Both sources must go through the **same** conditional update.

Delivery: at-least-once; up to 7 attempts after the delays 1 min, 5 min, 15 min, 1 h, 6 h, 24 h; `2xx`
stops retries, `408/429/5xx`/network errors retry, other `4xx` and `3xx` are terminal; every attempt is
re-signed with a fresh `t`. After the last attempt the delivery fails for good; the cabinet warns the
owner, who can resend it with the **same** event id, so your dedupe must still hold.

## 8. Prevent duplicates

- **Duplicate invoices:** stable idempotency key + one invoice per `merchant_order_id`
  (`409 cashier_order_not_unique` for a second attempt with a new key). Disable the pay button while a
  request is in flight and rely on the key for concurrency.
- **Duplicate fulfilment:** event-id table + conditional status update + outbox with a unique row per order.
- **Same key, different request** → `409 idempotency_conflict`: a bug in your key scheme.

## 9. Uncertainty, expiry and late payment

- No HTTP answer → retry later with the **same** key and body (section 5); never a new key.
- `invoice_state: "unknown"` or `409 ambiguous_create_blocked` → **do not create another invoice** for the
  order. Eleven Pay cannot learn this outcome by itself, so no webhook may ever come: keep the order
  unpaid, show "payment is being checked", and tell the owner to check Kaspi Pay and contact support.
- `invoice_state: "not_sent"` → no payment exists; present an error and let the payer start a new order.
- A phone invoice expires after 24 h (`payment.expired`), and `POST /v1/cashier/invoices/{reference}/cancel`
  requests a cancel (`202`; `payment.cancelled` only when Kaspi confirms). A late payment can still arrive
  as `payment.succeeded` after `payment.expired`. A **merchant-side** deadline only changes *your* order.
- A verified payment for an order you already expired is a **late payment**: acknowledge with `2xx`,
  record it for **human review** by default (or refund it from the cabinet), never drop it,
  and never auto-fulfil unless the owner chose that policy.

## 10. Test locally with mocks (no network, no credentials)

1. Unpack the kit; run its tests: `python -m unittest discover -s python -p "test_*.py"` and
   `cd node && node --test`.
2. Run `python offline_demo.py` / `node offline-demo.mjs` for the full story on mock services.
3. Reuse `test-vectors/lifecycle-vectors.json` (24 scenarios) and `test-vectors/webhook-vectors.json`
   (19 signature cases) in your own test-suite. Cover: success, duplicate request, duplicate webhook,
   invalid signature, ambiguous/failed creation, expired order, late settlement, restart recovery,
   amount/order mismatch, and **no change to the existing payment flow when the flag is off**.
4. Run the merchant's own lint, type-check and test commands. Do not deploy.

## 11. Definition of done

- Feature flag **off by default**; with it off, behaviour and tests of the existing payment flow are unchanged.
- Webhook verifies signatures on raw bytes and fails closed; fulfilment is exactly-once under replays.
- Amount/currency/order are checked against the database before fulfilment.
- No secret in code, tests, logs or docs; base URL is configuration.
- Report back: files changed, tests run (with counts), remaining `UNKNOWN`s, and the human approvals still
  required before any live use.

## Exact contract at a glance

| | |
|---|---|
| Create | `POST /v1/cashier/invoices` (capability `cashier.invoice.create`, key env `live`); `402 payment_required` / `invoice_quota_exceeded` when the merchant's plan blocks new invoices |
| Hosted link | `POST /v1/payment-links` (capability `payment.create`) → `{code, url}`: a ready payer page offering phone and/or QR. Body: `amount`, `title`, optional `merchant_order_id` (your order id; a repeat for the same order returns the same active link, a paid order → `409 payment_link_order_paid`), `methods` (`["phone"]`/`["qr"]`/both), `success_url`, `expires_in_seconds`. Redirect the buyer to `url`. Settlement: webhook `payment.succeeded` carries `data.payment.payment_link` = `{code, merchant_order_id}` (match your order); confirm via `GET /v1/payments/{reference}` (the cashier-invoices read does not serve QR). Poll fallback: `GET /v1/payment-links/{code}` (capability `payment.read`) → `status`, `paid_payment_reference`. See [Payment links](https://pay.eleven.kz/docs/ru/guide/payment-links) |
| QR on your own page | `POST /v1/cashier/qr` (capability `cashier.invoice.create`, `Idempotency-Key` required) body `amount`, `merchant_order_id` (no phone) → `qr_state` `queued`; poll `GET /v1/cashier/qr/{reference}` (capability `payment.read`) every 1–2 s until `qr` = `{type: "qr", value, image, expires_at}`; show `qr.image` (a ready SVG data URI with the Kaspi logo in the centre) in an `<img>` on the merchant's own page, do not draw the QR from `qr.value` yourself; for a payer on a phone, open `qr.value` as a link instead (it is `https://pay.kaspi.kz/pay/…` and opens the Kaspi app on this payment). `qr` is null again once the payment closes or at `qr.expires_at`. Eleven Pay watches a QR 5 min (`qr.expires_at`), then `payment.expired` (late payment possible for 24 h). One payment per `merchant_order_id` (a new attempt needs a new id). Never cancellable. Settlement as for invoices: signed `payment.succeeded`. See [QR on your site](https://pay.eleven.kz/docs/ru/cashier/qr) |
| Lookup | `POST /v1/cashier/clients/lookup` (capability `cashier.client.read`) → `status`, masked `display_name`, `checked_at`, `cached` |
| Read | `GET /v1/cashier/invoices/{reference}` (capability `payment.read`; unknown/foreign → `404 invoice_not_found`) |
| `invoice_state` | `queued` · `sending` · `sent` · `not_sent` · `unknown` |
| `payer_action` | `null` · `"approve_in_kaspi_app"` |
| `status` | shared enum (`pending`, `processing`, `succeeded`, `cancelled`, `failed`, `outcome_unknown`, `expired`); invoices go `pending` → `succeeded`, or close as `expired` / `cancelled` / `failed`; a late payment can still move `expired` → `succeeded` within 24 h |
| Cancel | `POST /v1/cashier/invoices/{reference}/cancel` → `202` (a request, not an outcome); phone invoices only (a QR payment → `409 qr_cancel_unsupported`) |
| Expiry | phone invoice 24 h; late window 24 h after expiry |
| Events | `payment.succeeded`, `payment.expired`, `payment.cancelled`, `payment.failed`, `refund.succeeded`, `refund.failed` (refunds are requested from the merchant cabinet), `webhook.test` (cabinet test, no payment) |
| Webhook headers | `X-ElevenPay-Signature`, `X-ElevenPay-Event-Id`, `X-ElevenPay-Event-Type`, `X-ElevenPay-Delivery-Attempt`, `X-ElevenPay-Environment`, `User-Agent: ElevenPay-Webhook/1` |
| Errors | `{"error":{"code","message"}}`; field-validation `422` is `{"detail":[…]}` — see [Errors](https://pay.eleven.kz/docs/ru/api/errors) and [Create](https://pay.eleven.kz/docs/ru/cashier/create) |
