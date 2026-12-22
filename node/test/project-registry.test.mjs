// Tests for the four-project layer.   node --test test/
//
// Offline: a scripted fetch stands in for Eleven Pay and every identifier, key and secret is
// SYNTHETIC. The separation rules and the error codes are shared with the Python twin through
// ../../test-vectors/project-registry-vectors.json; the behaviours below are the ones that need a
// running service: each project's own key, namespace and store, webhook isolation, and the unknown
// outcome that is never answered with a second Idempotency-Key.

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { test } from "node:test";

import { StartUncertain } from "../checkout-service.mjs";
import { ElevenPayClient } from "../elevenpay-client.mjs";
import { FULFILLED, OrderStore } from "../order-store.mjs";
import { ERROR_CODES, ProjectRegistry, RegistryError, WrongProject, validateManifest } from "../project-registry.mjs";
import { sign } from "../send-test-webhook.mjs";

const examples = (name) => fileURLToPath(new URL(`../../${name}`, import.meta.url));
const VECTORS = JSON.parse(readFileSync(examples("test-vectors/project-registry-vectors.json"), "utf8"));
const BASE = "https://pay.eleven.kz/api";
const T0 = 1_790_000_000;
const PHONE = "7700123456";
const REFERENCE = `ep1_${"a".repeat(26)}`;

const clone = (value) => JSON.parse(JSON.stringify(value));

function walk(root, path) {
  const parts = path.split(".");
  let node = root;
  for (const part of parts.slice(0, -1)) node = Array.isArray(node) ? node[Number(part)] : node[part];
  return [node, parts.at(-1)];
}

function buildCase(testCase) {
  const manifest = clone(VECTORS.base);
  const env = { ...VECTORS.base_env };
  for (const step of testCase.mutations) {
    if (step.op === "set") {
      const [node, last] = walk(manifest, step.path);
      node[Array.isArray(node) ? Number(last) : last] = clone(step.value);
    } else if (step.op === "delete") {
      const [node, last] = walk(manifest, step.path);
      delete node[last];
    } else if (step.op === "env_set") env[step.name] = step.value;
    else if (step.op === "env_delete") delete env[step.name];
    else throw new Error(`unknown vector op ${step.op}`);
  }
  return [manifest, env];
}

// ------------------------------------------------------------------------ the shared vectors

test("the vector table covers every error code", () => {
  const expected = new Set(VECTORS.cases.filter((c) => "error" in c.expect).map((c) => c.expect.error));
  assert.deepEqual([...expected].sort(), [...ERROR_CODES].sort());
});

test("every shared case loads or fails with exactly its code", () => {
  for (const testCase of VECTORS.cases) {
    const [manifest, env] = buildCase(testCase);
    const options = { requireCredentials: testCase.require_credentials };
    if ("error" in testCase.expect) {
      assert.throws(
        () => ProjectRegistry.load(manifest, env, options),
        (error) => {
          assert.ok(error instanceof RegistryError, testCase.name);
          assert.equal(error.code, testCase.expect.error, testCase.name);
          for (const secret of Object.values(env)) if (secret.length > 6) assert.ok(!error.message.includes(secret), testCase.name);
          return true;
        },
        testCase.name,
      );
    } else {
      const registry = ProjectRegistry.load(manifest, env, options);
      for (const [key, want] of Object.entries(testCase.expect.readiness)) {
        const got = registry.readiness(key);
        assert.deepEqual(
          {
            settlement_verified: got.settlementVerified,
            credentials_present: got.credentialsPresent || !testCase.require_credentials,
            shares_resources: got.sharesResources,
            configuration_ready: got.configurationReady,
            reasons: [...got.reasons],
          },
          want,
          `${testCase.name} / ${key}`,
        );
      }
    }
  }
});

// ------------------------------------------------------------------------ the template

test("the template validates and has four separate, unverified projects", () => {
  const manifest = JSON.parse(readFileSync(examples("projects.example.json"), "utf8"));
  const { bindings } = validateManifest(manifest);
  assert.deepEqual(bindings.map((b) => b.site), ["bala.example", "baikau.example", "abyroi.example", "atamura.example"]);
  for (const attr of ["organization_id", "connection_id", "reference_prefix", "env_prefix", "orders_db", "webhook_url"]) {
    assert.equal(new Set(bindings.map((b) => b[attr])).size, 4, attr);
  }
  assert.ok(bindings.every((b) => b.settlement.status === "unverified" && b.shared_binding === null));
});

test("the template carries no secret and no phone", () => {
  const body = readFileSync(examples("projects.example.json"), "utf8").toLowerCase();
  for (const forbidden of ['api_key"', 'secret"', "password", "token", "bearer", "ep_live_", "ep_test_"]) {
    assert.ok(!body.includes(forbidden), forbidden);
  }
});

// ------------------------------------------------------------------------ a running registry

const invoice = (overrides = {}) => ({
  reference: REFERENCE,
  merchant_order_id: "SHOP-1",
  status: "pending",
  amount: "1500.00",
  currency: "KZT",
  environment: "live",
  created_at: "2026-11-02T10:00:00Z",
  invoice_state: "queued",
  payer_action: null,
  settled: false,
  ...overrides,
});
const reply = (status, body, headers = {}) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json", ...headers } });

function scripted(...script) {
  const calls = [];
  const fetchImpl = async (url, init) => {
    calls.push({ url, ...init });
    const next = script.shift();
    if (next instanceof Error) throw next;
    return next;
  };
  return { fetchImpl, calls };
}

function runningRegistry(scripts = {}) {
  const env = { ...VECTORS.base_env };
  const registry = ProjectRegistry.load(clone(VECTORS.base), env);
  const transports = {};
  const stores = {};
  for (const key of registry.keys) {
    transports[key] = scripted(...(scripts[key] ?? []));
    stores[key] = new OrderStore();
    const apiKey = env[`${registry.binding(key).env_prefix}_API_KEY`];
    registry.checkout(key, {
      store: stores[key],
      client: new ElevenPayClient(BASE, apiKey, { fetchImpl: transports[key].fetchImpl, sleep: async () => {}, random: () => 0.5 }),
      clock: () => T0,
    });
  }
  return { registry, transports, stores, env };
}

function signedEvent(secret, orderId, eventId = "evt_1") {
  const body = Buffer.from(
    JSON.stringify({
      id: eventId,
      type: "payment.succeeded",
      schema_version: 1,
      created_at: "2026-11-02T10:05:00Z",
      data: { payment: { reference: REFERENCE, merchant_order_id: orderId, status: "succeeded", amount: "1500.00", currency: "KZT", created_at: "2026-11-02T10:00:00Z" } },
    }),
    "utf8",
  );
  return { headers: { "x-elevenpay-signature": `t=${T0},v1=${sign(secret, T0, body)}` }, body };
}

test("each project has its own service, store, key and order namespace", async () => {
  const { registry, transports, stores, env } = runningRegistry({
    "1000bala": [reply(201, invoice({ merchant_order_id: "BALA-42" }))],
    baikau: [reply(201, invoice({ merchant_order_id: "BAIKAU-42" }))],
  });
  const bala = registry.checkout("1000bala");
  const baikau = registry.checkout("baikau");
  assert.notEqual(bala, baikau);
  assert.equal(bala.placeOrder("42", 1500), "BALA-42");
  assert.equal(baikau.placeOrder("42", 1500), "BAIKAU-42"); // same local id, no clash
  await bala.startPayment("BALA-42", PHONE);
  await baikau.startPayment("BAIKAU-42", PHONE);
  assert.equal(transports["1000bala"].calls[0].headers.Authorization, `Bearer ${env.ELEVENPAY_1000BALA_API_KEY}`);
  assert.equal(transports.baikau.calls[0].headers.Authorization, `Bearer ${env.ELEVENPAY_BAIKAU_API_KEY}`);
  assert.equal(transports.abyroi.calls.length + transports.atamura.calls.length, 0);
  assert.notEqual(stores["1000bala"].statusOf("BALA-42"), undefined);
  assert.ok([undefined, null].includes(stores["1000bala"].statusOf("BAIKAU-42")));
  assert.ok([undefined, null].includes(stores.baikau.statusOf("BALA-42")));
});

test("a project refuses another project's order id and sends nothing", async () => {
  const { registry, transports } = runningRegistry();
  registry.checkout("1000bala").placeOrder("1", 1500);
  await assert.rejects(registry.checkout("baikau").startPayment("BALA-1", PHONE), WrongProject);
  await assert.rejects(registry.checkout("baikau").refreshPayment("BALA-1"), WrongProject);
  assert.throws(() => registry.checkout("baikau").orderStatus("BALA-1"), WrongProject);
  assert.equal(Object.values(transports).reduce((n, t) => n + t.calls.length, 0), 0);
  assert.equal(registry.projectOfOrder("BALA-1"), "1000bala");
  assert.equal(registry.projectOfOrder("UNKNOWN-1"), null);
});

test("a bad local order id is refused", () => {
  const { registry } = runningRegistry();
  for (const bad of ["", "a b", "x".repeat(65), "ok/not"]) {
    assert.throws(() => registry.checkout("1000bala").placeOrder(bad, 1500), TypeError);
  }
});

test("a webhook is verified with the project's own secret and applied once", () => {
  const { registry, stores, env } = runningRegistry();
  registry.checkout("1000bala").placeOrder("7", 1500);
  registry.checkout("baikau").placeOrder("7", 1500);
  const { headers, body } = signedEvent(env.ELEVENPAY_1000BALA_WEBHOOK_SECRET, "BALA-7");
  const { webhook_host: host, webhook_path: path } = registry.binding("1000bala");
  assert.deepEqual(registry.routeWebhook(host, path, headers, body, { now: T0 }), { status: 200, outcome: FULFILLED });
  assert.equal(registry.routeWebhook(host, path, headers, body, { now: T0 }).outcome, "duplicate");
  assert.equal(stores["1000bala"].statusOf("BALA-7"), "paid");
  assert.equal(stores.baikau.statusOf("BAIKAU-7"), "awaiting_payment");
});

test("project A's secret is useless against project B", () => {
  const { registry, stores, env } = runningRegistry();
  registry.checkout("baikau").placeOrder("9", 1500);
  const { headers, body } = signedEvent(env.ELEVENPAY_1000BALA_WEBHOOK_SECRET, "BAIKAU-9");
  const { webhook_host: host, webhook_path: path } = registry.binding("baikau");
  assert.equal(registry.routeWebhook(host, path, headers, body, { now: T0 }).status, 401);
  assert.equal(stores.baikau.statusOf("BAIKAU-9"), "awaiting_payment");
});

test("a verified event for another project's order is refused, not applied", () => {
  const { registry, stores, env } = runningRegistry();
  registry.checkout("baikau").placeOrder("5", 1500);
  const { headers, body } = signedEvent(env.ELEVENPAY_1000BALA_WEBHOOK_SECRET, "BAIKAU-5");
  const { webhook_host: host, webhook_path: path } = registry.binding("1000bala");
  assert.deepEqual(registry.routeWebhook(host, path, headers, body, { now: T0 }), { status: 409, outcome: "wrong_project" });
  assert.equal(stores.baikau.statusOf("BAIKAU-5"), "awaiting_payment");
});

test("the same path on two hosts reaches two different projects; unknown endpoints are 404", () => {
  const { registry, stores, env } = runningRegistry();
  assert.equal(registry.binding("1000bala").webhook_path, registry.binding("baikau").webhook_path);
  registry.checkout("baikau").placeOrder("11", 1500);
  const { headers, body } = signedEvent(env.ELEVENPAY_BAIKAU_WEBHOOK_SECRET, "BAIKAU-11");
  const path = registry.binding("baikau").webhook_path;
  assert.deepEqual(registry.routeWebhook("baikau.example", path, headers, body, { now: T0 }), { status: 200, outcome: FULFILLED });
  assert.equal(stores.baikau.statusOf("BAIKAU-11"), "paid");
  assert.deepEqual(registry.routeWebhook("unknown.example", path, headers, body, { now: T0 }), { status: 404, outcome: "unknown_endpoint" });
  assert.deepEqual(registry.routeWebhook("bala.example", "/somewhere/else", headers, body, { now: T0 }), { status: 404, outcome: "unknown_endpoint" });
});

test("an unknown outcome is handled per project with the same key", async () => {
  const lost = Array.from({ length: 4 }, () => new Error("no answer"));
  const { registry, transports } = runningRegistry({
    abyroi: [...lost, reply(200, invoice({ merchant_order_id: "ABYROI-3" }), { "Idempotency-Replayed": "true" })],
  });
  const abyroi = registry.checkout("abyroi");
  abyroi.placeOrder("3", 1500);
  await assert.rejects(abyroi.startPayment("ABYROI-3", PHONE), StartUncertain);
  const result = await abyroi.startPayment("ABYROI-3", PHONE);
  assert.equal(result.replayed, true);
  assert.equal(new Set(transports.abyroi.calls.map((c) => c.headers["Idempotency-Key"])).size, 1);
  assert.equal(Object.entries(transports).filter(([k]) => k !== "abyroi").reduce((n, [, t]) => n + t.calls.length, 0), 0);
});

test("readiness is configuration-only and names what is missing", () => {
  const { registry } = runningRegistry();
  for (const key of registry.keys) {
    const readiness = registry.readiness(key);
    assert.equal(readiness.configurationReady, false);
    assert.deepEqual([...readiness.reasons], ["settlement_unverified"]);
  }
  const manifestOnly = ProjectRegistry.load(clone(VECTORS.base), {}, { requireCredentials: false });
  assert.deepEqual([...manifestOnly.readiness("baikau").reasons], ["settlement_unverified", "credentials_not_loaded"]);
  assert.throws(() => manifestOnly.checkout("baikau"), (error) => error instanceof RegistryError && error.code === "credential_missing");
});

test("descriptions are loggable and secret-free", () => {
  const { registry, env } = runningRegistry();
  const text = JSON.stringify(registry.describeAll());
  for (const value of Object.values(env)) assert.ok(!text.includes(value));
  assert.deepEqual(registry.describeAll().map((d) => d.project).sort(), [...registry.keys].sort());
});
