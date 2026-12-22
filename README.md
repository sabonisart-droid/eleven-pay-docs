# Eleven Pay — Kaspi API для сайта: OpenAPI и примеры кода

[Eleven Pay](https://pay.eleven.kz/ru/) выставляет счета Kaspi Pay по номеру телефона, создаёт Kaspi QR и
ссылки на оплату и присылает webhook, когда оплата прошла. Подходит для сайта, интернет-магазина,
Telegram-бота и CRM.

В этом репозитории:

- `openapi/eleven-pay-public.json` — спецификация OpenAPI 3.1 публичного API;
- `python/` и `node/` — серверные клиенты, приём webhook и тесты (только стандартная библиотека);
- `curl/` — скрипты для создания и проверки счёта и тестового webhook;
- `test-vectors/` — общие тестовые случаи для обоих языков;
- `env.example`, `projects.example.json` — шаблоны настроек без секретов.

Полная документация: [pay.eleven.kz/docs/ru](https://pay.eleven.kz/docs/ru) (русский) и
[pay.eleven.kz/docs/](https://pay.eleven.kz/docs/) (қазақша).

> Eleven Pay — независимый сервис и не является партнёром Kaspi. Подключаемся через штатную роль
> «Кассир» в Kaspi Pay. Деньги поступают напрямую на ваш счёт Kaspi, а кассир не может выводить деньги со счёта.

## Методы API

Базовый адрес: `https://pay.eleven.kz/api`. Авторизация: `Authorization: Bearer <API-ключ>`.
Ключ вида `ep_<env>_<keyid>_<secret>` создаётся в кабинете и используется только на сервере.

| Метод | Путь | Что делает |
|---|---|---|
| POST | `/v1/cashier/invoices` | Выставить счёт Kaspi Pay на номер телефона |
| GET | `/v1/cashier/invoices/{reference}` | Статус счёта |
| POST | `/v1/cashier/invoices/{reference}/cancel` | Отменить счёт |
| POST | `/v1/cashier/qr` | Создать Kaspi QR для оплаты на своём сайте |
| GET | `/v1/cashier/qr/{reference}` | Статус QR |
| POST | `/v1/cashier/clients/lookup` | Узнать замаскированное имя владельца Kaspi по номеру до выставления счёта |
| POST | `/v1/payment-links` | Создать ссылку на оплату |
| GET | `/v1/payment-links/{code}` | Данные ссылки на оплату |
| GET | `/v1/payments/{public_reference}` | Прочитать ранее созданный платёж |

`POST /v1/payments` отключён и отвечает `410` (`payment_creation_unsupported`): счета создаются через
`POST /v1/cashier/invoices`.

Подробно: [справочник API](https://pay.eleven.kz/docs/ru/api/reference),
[ошибки](https://pay.eleven.kz/docs/ru/api/errors), [Kaspi QR](https://pay.eleven.kz/docs/ru/cashier/qr),
[ссылки на оплату](https://pay.eleven.kz/docs/ru/guide/payment-links),
[webhook](https://pay.eleven.kz/docs/ru/webhooks/overview) и
[проверка подписи](https://pay.eleven.kz/docs/ru/webhooks/signatures).

## Быстрый старт (cURL)

```bash
export ELEVENPAY_BASE_URL=https://pay.eleven.kz/api
export ELEVENPAY_API_KEY=...   # из хранилища секретов, не из общего терминала
./curl/create-invoice.sh SHOP-10432 1500 77001234567
```

Скрипт печатает `Idempotency-Key`. Сохраните его вместе с заказом: при повторе после таймаута
используйте тот же ключ, и вы получите тот же платёж, а не второй.

Песочницы с ненастоящими деньгами нет: живой ключ создаёт настоящий счёт Kaspi. Пока касса Kaspi
не подключена в кабинете, API отвечает `409` (например, `cashier_not_authorized`).

Пошагово: [быстрый старт](https://pay.eleven.kz/docs/ru/quickstart),
[Python](https://pay.eleven.kz/docs/ru/integrations/python),
[Node.js](https://pay.eleven.kz/docs/ru/integrations/nodejs).

## Тесты и офлайн-демо

Сеть и ключи не нужны.

```bash
cd python && python -m unittest discover -s . -p "test_*.py"   # Python 3.11+
cd node   && node --test                                        # Node.js 18.13+

cd python && python offline_demo.py
cd node   && node offline-demo.mjs
```

## Правила, которые держит этот код

- API-ключ и секрет webhook берутся только из окружения сервера, никогда из браузера или мобильного приложения.
- `Idempotency-Key` сохраняется с заказом до первого запроса и повторяется при каждой попытке.
- Заказ считается оплаченным только по проверенному расчёту (webhook или статус).
- Подпись webhook проверяется по исходным байтам тела запроса.
- Поздняя оплата по умолчанию уходит на ручную проверку.

## С ИИ-агентом (Cursor, Claude Code, ChatGPT)

Для подключения через ИИ есть [руководство для ИИ-агентов](https://pay.eleven.kz/docs/ru/ai-agents)
и [llms.txt](https://pay.eleven.kz/docs/llms.txt).

## Қазақша қысқаша

Eleven Pay сайтқа, ботқа және CRM-ге Kaspi Pay төлемін қосады: телефон нөміріне шот жібереді, Kaspi QR
мен төлем сілтемесін жасайды, төлем түскенде webhook жібереді. Бұл репозиторийде OpenAPI сипаттамасы
мен Python, Node.js, cURL үлгілері бар. Толық құжаттама: [pay.eleven.kz/docs/](https://pay.eleven.kz/docs/).

## English

Eleven Pay is a Kaspi Pay API for Kazakhstan: invoices by phone number, Kaspi QR, payment links and
signed webhooks. This repository holds the public OpenAPI 3.1 spec and server-side Python, Node.js and
cURL examples with tests. Docs: [pay.eleven.kz/docs/ru](https://pay.eleven.kz/docs/ru).
