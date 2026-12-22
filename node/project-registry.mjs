// Several websites, one discipline: a registry that keeps each owned project separate (Node.js).
//
// EP-CASHIER-33. The Node twin of ../python/project_registry.py, held to the same rules and the same
// error codes by the shared vectors (../test-vectors/project-registry-vectors.json).
//
// `CheckoutService` serves ONE website. A group of owned sites must not blur together: each project
// needs its own Eleven Pay organization, its own Kaspi Cashier connection, its own API key and
// webhook secret, its own order namespace, its own order storage, its own webhook endpoint and its
// own settlement ownership. This module makes that separation a checked, fail-closed fact.
//
// It adds NO Eleven Pay behaviour and calls NOTHING itself: it validates a non-secret manifest,
// reads secrets from per-project environment variables, and hands out one independent
// `CheckoutService` per project. The money rules (`paid` only from a verified settlement, your own
// deadline, unknown outcomes, late payments, idempotency) stay in `CheckoutService`.
//
// THE RULES (each is a refusal with a stable `code`):
//  * Nothing secret is in the manifest: unknown keys are refused. Secrets come from
//    `<env_prefix>_API_KEY` and `<env_prefix>_WEBHOOK_SECRET`.
//  * Every project has its OWN organization, connection, reference prefix, env prefix, webhook URL
//    and order storage. Two projects may share an organization, a connection or a settlement
//    account ONLY through an explicit `shared_binding` naming the same verified legal merchant on
//    both, with both settlements verified. A Cashier session belongs to one connection, so sharing
//    a connection is sharing a session: never inferred, never silent.
//  * An API key or a webhook secret is never shared, and no secret equals another's.
//  * A settlement is `unverified` until its legal entity, account LABEL, date and evidence are
//    recorded; an account is an opaque label, never a raw account number or IBAN.
//  * An order id is `<REFERENCE_PREFIX>-<local id>`; a webhook for another project's order is refused
//    (`wrong_project`) without touching this project's orders.
//
// `readiness()` reports CONFIGURATION readiness only. It does not know whether the Kaspi Cashier
// session is usable; that is a separate, server-side fact.

import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { posix } from "node:path";

import { AdapterSettings, CheckoutService } from "./checkout-service.mjs";
import { ElevenPayClient } from "./elevenpay-client.mjs";
import { OrderStore } from "./order-store.mjs";
import { SIGNATURE_HEADER, verifySignature } from "./webhook-verify.mjs";

export const SCHEMA_VERSION = 1;

/** Every refusal this module can raise. The Python twin raises exactly these. */
export const ERROR_CODES = [
  "manifest_invalid",
  "schema_version_unsupported",
  "project_key_invalid",
  "project_key_duplicate",
  "site_invalid",
  "site_duplicate",
  "binding_invalid",
  "organization_shared",
  "connection_shared",
  "settlement_account_shared",
  "shared_binding_invalid",
  "settlement_invalid",
  "raw_account_number",
  "reference_prefix_invalid",
  "reference_prefix_duplicate",
  "env_prefix_invalid",
  "env_prefix_duplicate",
  "webhook_url_invalid",
  "webhook_url_duplicate",
  "orders_db_duplicate",
  "credential_missing",
  "credential_shared",
];

const TOP_KEYS = ["schema_version", "base_url", "projects"];
const REQUIRED = ["key", "site", "organization_id", "connection_id", "settlement", "reference_prefix", "env_prefix", "webhook_url", "orders_db"];
const OPTIONAL = ["shared_binding"];
const SETTLEMENT_KEYS = ["status", "legal_entity_ref", "settlement_account_ref", "verified_on", "evidence_ref"];
const SHARED_KEYS = ["group", "legal_merchant_ref", "verified_on", "evidence_ref"];

const KEY = /^[a-z0-9][a-z0-9-]{1,31}$/;
const SITE = /^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$/;
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const REF_PREFIX = /^[A-Z0-9]{2,12}$/;
const ENV_PREFIX = /^[A-Z][A-Z0-9_]{2,40}$/;
const LABEL = /^[A-Za-z0-9][A-Za-z0-9_.:-]{1,63}$/;
const DATE = /^[0-9]{4}-[0-9]{2}-[0-9]{2}$/;
const IBAN = /^[A-Z]{2}[0-9]{2}[A-Z0-9]{10,30}$/;
const LONG_DIGITS = /[0-9]{12,}/;
// https, a plain host (no userinfo, no port), an explicit path, no query and no fragment
const WEBHOOK_URL = /^https:\/\/([^/?#@:\s]+)(\/[^?#\s]*)$/;
const LOCAL_ID = /^[A-Za-z0-9_.:-]{1,64}$/;
const RESERVED_ENV_PREFIXES = new Set(["ELEVENPAY"]); // the single-project names stay single-project

/** The manifest or the environment breaks a separation rule. `code` is stable and bounded. */
export class RegistryError extends Error {
  constructor(code, detail) {
    if (!ERROR_CODES.includes(code)) throw new Error(`unknown registry error code ${code}`);
    super(`${code}: ${detail}`);
    this.code = code;
    this.detail = detail;
  }
}

/** An order id (or webhook event) names another project's order namespace. */
export class WrongProject extends Error {
  constructor(detail) {
    super(`wrong_project: ${detail}`);
    this.code = "wrong_project";
    this.detail = detail;
  }
}

const fail = (code, detail) => new RegistryError(code, detail);
const isObject = (value) => value !== null && typeof value === "object" && !Array.isArray(value);

function expectKeys(value, required, optional, where) {
  const extra = Object.keys(value).filter((key) => !required.includes(key) && !optional.includes(key));
  const missing = required.filter((key) => !(key in value));
  if (extra.length || missing.length) {
    // names only - a manifest must never carry a value worth echoing
    throw fail("manifest_invalid", `${where}: unexpected ${JSON.stringify(extra.sort())} missing ${JSON.stringify(missing.sort())}`);
  }
}

function text(value, where, pattern = null) {
  if (typeof value !== "string" || value.trim() === "" || value !== value.trim()) {
    throw fail("manifest_invalid", `${where} must be a non-empty string without edge spaces`);
  }
  if (pattern && !pattern.test(value)) throw fail("manifest_invalid", `${where} has an unsupported shape`);
  return value;
}

function realDate(value) {
  if (!DATE.test(value)) return false;
  const [year, month, day] = value.split("-").map(Number);
  const moment = new Date(Date.UTC(year, month - 1, day));
  return moment.getUTCFullYear() === year && moment.getUTCMonth() === month - 1 && moment.getUTCDate() === day;
}

function label(value, where) {
  const checked = text(value, where);
  const compact = checked.replace(/[ -]/g, "");
  if (IBAN.test(compact.toUpperCase()) || LONG_DIGITS.test(compact)) {
    throw fail("raw_account_number", `${where} looks like a raw account number`);
  }
  if (!LABEL.test(checked)) throw fail("settlement_invalid", `${where} must be a short opaque label`);
  return checked;
}

function settlementOf(raw, where) {
  if (!isObject(raw)) throw fail("settlement_invalid", `${where} must be an object`);
  const extra = Object.keys(raw).filter((key) => !SETTLEMENT_KEYS.includes(key));
  if (extra.length || !("status" in raw)) throw fail("settlement_invalid", `${where}: unexpected ${JSON.stringify(extra.sort())} or no status`);
  const status = raw.status;
  if (status !== "unverified" && status !== "verified") throw fail("settlement_invalid", `${where}.status must be unverified or verified`);
  const fields = {};
  for (const name of SETTLEMENT_KEYS.filter((key) => key !== "status")) fields[name] = raw[name] ?? null;
  if (status === "verified") {
    if (!Object.values(fields).every(Boolean)) throw fail("settlement_invalid", `${where}: a verified settlement needs all fields`);
    if (!realDate(String(fields.verified_on))) throw fail("settlement_invalid", `${where}.verified_on must be a real YYYY-MM-DD date`);
  }
  for (const name of ["legal_entity_ref", "settlement_account_ref", "evidence_ref"]) {
    if (fields[name] !== null) label(fields[name], `${where}.${name}`);
  }
  if (fields.verified_on !== null && !realDate(String(fields.verified_on))) {
    throw fail("settlement_invalid", `${where}.verified_on must be a real YYYY-MM-DD date`);
  }
  return Object.freeze({ status, ...fields });
}

function sharedOf(raw, where) {
  if (raw === null || raw === undefined) return null;
  const keys = isObject(raw) ? Object.keys(raw).sort() : [];
  if (!isObject(raw) || JSON.stringify(keys) !== JSON.stringify([...SHARED_KEYS].sort())) {
    throw fail("shared_binding_invalid", `${where} must carry exactly ${JSON.stringify([...SHARED_KEYS].sort())}`);
  }
  for (const name of ["group", "legal_merchant_ref", "evidence_ref"]) label(raw[name], `${where}.${name}`);
  if (typeof raw.verified_on !== "string" || !realDate(raw.verified_on)) {
    throw fail("shared_binding_invalid", `${where}.verified_on must be a real date`);
  }
  return Object.freeze({ group: raw.group, legal_merchant_ref: raw.legal_merchant_ref, verified_on: raw.verified_on, evidence_ref: raw.evidence_ref });
}

function bindingOf(raw, index) {
  const where = `projects[${index}]`;
  if (!isObject(raw)) throw fail("manifest_invalid", `${where} must be an object`);
  expectKeys(raw, REQUIRED, OPTIONAL, where);
  const key = text(raw.key, `${where}.key`);
  if (!KEY.test(key)) throw fail("project_key_invalid", `${where}.key must be 2-32 of a-z 0-9 -`);
  const site = text(raw.site, `${where}.site`);
  if (!SITE.test(site)) throw fail("site_invalid", `${where}.site must be a lowercase host name`);
  for (const name of ["organization_id", "connection_id"]) {
    if (typeof raw[name] !== "string" || !UUID.test(raw[name])) throw fail("binding_invalid", `${where}.${name} must be a lowercase UUID`);
  }
  const referencePrefix = text(raw.reference_prefix, `${where}.reference_prefix`);
  if (!REF_PREFIX.test(referencePrefix)) throw fail("reference_prefix_invalid", `${where}.reference_prefix must be 2-12 of A-Z 0-9`);
  const envPrefix = text(raw.env_prefix, `${where}.env_prefix`);
  if (!ENV_PREFIX.test(envPrefix) || RESERVED_ENV_PREFIXES.has(envPrefix)) {
    throw fail("env_prefix_invalid", `${where}.env_prefix is not a usable project prefix`);
  }
  const webhookUrl = text(raw.webhook_url, `${where}.webhook_url`);
  const urlMatch = WEBHOOK_URL.exec(webhookUrl);
  const host = urlMatch ? urlMatch[1].toLowerCase() : "";
  if (!urlMatch || !(host === site || host.endsWith(`.${site}`))) {
    throw fail("webhook_url_invalid", `${where}.webhook_url must be https on the project's own site`);
  }
  const ordersDb = text(raw.orders_db, `${where}.orders_db`);
  const binding = {
    key,
    site,
    organization_id: raw.organization_id,
    connection_id: raw.connection_id,
    settlement: settlementOf(raw.settlement, `${where}.settlement`),
    reference_prefix: referencePrefix,
    env_prefix: envPrefix,
    webhook_url: webhookUrl,
    orders_db: ordersDb,
    shared_binding: sharedOf(raw.shared_binding, `${where}.shared_binding`),
    webhook_host: host,
    webhook_path: urlMatch[2],
  };
  binding.describe = () => ({
    project: binding.key,
    site: binding.site,
    organization_id: binding.organization_id,
    connection_id: binding.connection_id,
    reference_prefix: binding.reference_prefix,
    settlement_status: binding.settlement.status,
    shared_group: binding.shared_binding ? binding.shared_binding.group : null,
  });
  return Object.freeze(binding);
}

function unique(bindings, what, code, value) {
  const seen = new Map();
  for (const binding of bindings) {
    const item = value(binding);
    if (seen.has(item)) throw fail(code, `${what} is used by both ${seen.get(item)} and ${binding.key}`);
    seen.set(item, binding.key);
  }
}

function checkSharing(bindings) {
  const resources = [
    ["organization_id", "organization_shared", (b) => b.organization_id],
    ["connection_id", "connection_shared", (b) => b.connection_id],
    ["settlement_account_ref", "settlement_account_shared", (b) => b.settlement.settlement_account_ref],
  ];
  for (const [name, code, getter] of resources) {
    const groups = new Map();
    for (const binding of bindings) {
      const value = getter(binding);
      if (value !== null && value !== undefined) groups.set(value, [...(groups.get(value) ?? []), binding]);
    }
    for (const members of groups.values()) {
      if (members.length < 2) continue;
      const bound = members.map((m) => m.shared_binding);
      const verified = members.every((m) => m.settlement.status === "verified");
      const same =
        bound.every((b) => b !== null) &&
        new Set(bound.map((b) => `${b.group}\u0000${b.legal_merchant_ref}`)).size === 1 &&
        new Set(members.map((m) => m.settlement.legal_entity_ref)).size === 1;
      if (!(verified && same)) {
        throw fail(code, `${name} is shared by ${members.map((m) => m.key).join(", ")} without a verified shared legal merchant`);
      }
    }
  }
  const byGroup = new Map();
  for (const binding of bindings) {
    if (binding.shared_binding) {
      const group = binding.shared_binding.group;
      byGroup.set(group, [...(byGroup.get(group) ?? []), binding]);
    }
  }
  for (const [group, members] of byGroup) {
    if (members.length < 2) throw fail("shared_binding_invalid", `shared group ${group} has a single member`);
    if (new Set(members.map((m) => m.shared_binding.legal_merchant_ref)).size !== 1) {
      throw fail("shared_binding_invalid", `shared group ${group} names different merchants`);
    }
  }
}

const digest = (value) => createHash("sha256").update(value, "utf8").digest("hex");

function credentialsOf(bindings, env) {
  const found = new Map();
  const owners = new Map();
  for (const binding of bindings) {
    const values = [];
    for (const suffix of ["API_KEY", "WEBHOOK_SECRET"]) {
      const name = `${binding.env_prefix}_${suffix}`;
      const value = env[name] ?? "";
      if (!value) throw fail("credential_missing", `${name} is empty: load it from your secret store`);
      const hash = digest(value);
      if (owners.has(hash)) throw fail("credential_shared", `${name} equals a secret of ${owners.get(hash)}`);
      owners.set(hash, binding.key);
      values.push(value);
    }
    found.set(binding.key, values);
  }
  return found;
}

/** Validate the NON-secret manifest. Returns `{ baseUrl, bindings }` or throws a RegistryError. */
export function validateManifest(manifest) {
  if (!isObject(manifest)) throw fail("manifest_invalid", "the manifest must be an object");
  let body = manifest;
  if ("_comment" in body) {
    // the one free-text key allowed, only at the top, only as a string
    if (typeof body._comment !== "string") throw fail("manifest_invalid", "_comment must be a string");
    body = Object.fromEntries(Object.entries(body).filter(([key]) => key !== "_comment"));
  }
  if ("schema_version" in body && body.schema_version !== SCHEMA_VERSION) {
    throw fail("schema_version_unsupported", `only schema_version ${SCHEMA_VERSION} is supported`);
  }
  expectKeys(body, TOP_KEYS, [], "manifest");
  const baseUrl = body.base_url;
  if (typeof baseUrl !== "string" || !(baseUrl.startsWith("https://") || baseUrl.startsWith("http://127.0.0.1"))) {
    throw fail("manifest_invalid", "base_url must be https (http only for 127.0.0.1)");
  }
  if (!Array.isArray(body.projects) || body.projects.length === 0) throw fail("manifest_invalid", "projects must be a non-empty list");
  const bindings = body.projects.map((raw, index) => bindingOf(raw, index));
  unique(bindings, "project key", "project_key_duplicate", (b) => b.key);
  unique(bindings, "site", "site_duplicate", (b) => b.site);
  unique(bindings, "reference prefix", "reference_prefix_duplicate", (b) => b.reference_prefix);
  unique(bindings, "env prefix", "env_prefix_duplicate", (b) => b.env_prefix);
  unique(bindings, "webhook url", "webhook_url_duplicate", (b) => b.webhook_url);
  unique(bindings, "orders database", "orders_db_duplicate", (b) => posix.normalize(b.orders_db.replaceAll("\\", "/")));
  checkSharing(bindings);
  return { baseUrl, bindings };
}

/** One project's checkout. Order ids are namespaced; nothing is shared with other projects. */
export class ProjectCheckout {
  #service;
  #secret;
  #clock;

  constructor(binding, service, webhookSecret, clock) {
    this.binding = binding;
    this.#service = service;
    this.#secret = webhookSecret;
    this.#clock = clock;
  }

  orderId(localId) {
    if (typeof localId !== "string" || !LOCAL_ID.test(localId)) throw new TypeError("local order id must be 1-64 of A-Z a-z 0-9 _ . : -");
    return `${this.binding.reference_prefix}-${localId}`;
  }

  owns(orderId) {
    return orderId.startsWith(`${this.binding.reference_prefix}-`);
  }

  #own(orderId) {
    if (!this.owns(orderId)) throw new WrongProject(`order does not belong to project ${this.binding.key}`);
    return orderId;
  }

  /** Record an order in THIS project's namespace and storage. Returns the full order id. */
  placeOrder(localId, amount, currency = "KZT") {
    const orderId = this.orderId(localId);
    this.#service.placeOrder(orderId, amount, currency);
    return orderId;
  }

  async startPayment(orderId, payerPhone) {
    return this.#service.startPayment(this.#own(orderId), payerPhone);
  }

  async refreshPayment(orderId) {
    return this.#service.refreshPayment(this.#own(orderId));
  }

  async awaitPayment(orderId, pollOptions = {}) {
    return this.#service.awaitPayment(this.#own(orderId), pollOptions);
  }

  orderStatus(orderId) {
    return this.#service.orderStatus(this.#own(orderId));
  }

  expireStaleOrders() {
    return this.#service.expireStaleOrders();
  }

  /** Verify with THIS project's secret, refuse another project's order, then apply once. */
  handleWebhook(headers, rawBody, { now = null } = {}) {
    const moment = now ?? Math.floor(this.#clock());
    const lowered = Object.fromEntries(Object.entries(headers).map(([key, value]) => [key.toLowerCase(), value]));
    const verdict = verifySignature(this.#secret, lowered[SIGNATURE_HEADER], rawBody, { now: moment });
    if (!verdict.valid) {
      console.warn(`[${this.binding.key}] webhook rejected: ${verdict.reason}`); // never the body or a secret
      return { status: 401, outcome: verdict.reason };
    }
    let orderId = "";
    try {
      orderId = String(JSON.parse(Buffer.from(rawBody).toString("utf8")).data.payment.merchant_order_id);
    } catch {
      orderId = "";
    }
    if (orderId && !this.owns(orderId)) {
      console.error(`[${this.binding.key}] verified event for another project's order was refused`);
      return { status: 409, outcome: "wrong_project" };
    }
    return this.#service.handleWebhook(headers, rawBody);
  }
}

export class ProjectRegistry {
  #baseUrl;
  #bindings;
  #credentials;
  #env;
  #checkouts = new Map();

  constructor(baseUrl, bindings, credentials, env) {
    this.#baseUrl = baseUrl;
    this.#bindings = new Map(bindings.map((binding) => [binding.key, binding]));
    this.#credentials = credentials;
    this.#env = { ...env };
  }

  /** Validate the manifest, then (by default) the per-project secrets in `env`. */
  static load(manifest, env, { requireCredentials = true } = {}) {
    const { baseUrl, bindings } = validateManifest(manifest);
    const credentials = requireCredentials ? credentialsOf(bindings, env) : new Map();
    return new ProjectRegistry(baseUrl, bindings, credentials, env);
  }

  static loadFile(path, env, options = {}) {
    return ProjectRegistry.load(JSON.parse(readFileSync(path, "utf8")), env, options);
  }

  get keys() {
    return [...this.#bindings.keys()];
  }

  binding(key) {
    const binding = this.#bindings.get(key);
    if (!binding) throw new RangeError(`unknown project ${JSON.stringify(key)}`);
    return binding;
  }

  describeAll() {
    return [...this.#bindings.values()].map((binding) => binding.describe());
  }

  /** CONFIGURATION readiness of one project. It says nothing about the Kaspi session. */
  readiness(key) {
    const binding = this.binding(key);
    const account = binding.settlement.settlement_account_ref;
    const sharesResources = [...this.#bindings.values()].some(
      (other) =>
        other.key !== key &&
        (other.organization_id === binding.organization_id ||
          other.connection_id === binding.connection_id ||
          (account !== null && other.settlement.settlement_account_ref === account)),
    );
    const settlementVerified = binding.settlement.status === "verified";
    const credentialsPresent = this.#credentials.has(key);
    const reasons = [];
    if (!settlementVerified) reasons.push("settlement_unverified");
    if (!credentialsPresent) reasons.push("credentials_not_loaded");
    return Object.freeze({
      project: key,
      settlementVerified,
      credentialsPresent,
      sharesResources,
      reasons: Object.freeze(reasons),
      configurationReady: settlementVerified && credentialsPresent,
    });
  }

  projectOfOrder(orderId) {
    for (const binding of this.#bindings.values()) {
      if (orderId.startsWith(`${binding.reference_prefix}-`)) return binding.key;
    }
    return null;
  }

  /** The project's own service: its own store, client, key and secret. Cached per project. */
  checkout(key, { store = null, client = null, clock = () => Date.now() / 1000, ...clientOptions } = {}) {
    if (this.#checkouts.has(key)) return this.#checkouts.get(key);
    const binding = this.binding(key);
    const credentials = this.#credentials.get(key);
    if (!credentials) throw new RegistryError("credential_missing", `credentials for ${key} were not loaded`);
    const [apiKey, webhookSecret] = credentials;
    const scoped = {
      ELEVENPAY_BASE_URL: this.#baseUrl,
      ELEVENPAY_API_KEY: apiKey,
      ELEVENPAY_WEBHOOK_SECRET: webhookSecret,
    };
    for (const [suffix, name] of [
      ["ORDER_TTL_SECONDS", "ELEVENPAY_ORDER_TTL_SECONDS"],
      ["POLL_DEADLINE_SECONDS", "ELEVENPAY_POLL_DEADLINE_SECONDS"],
      ["LATE_PAYMENT_POLICY", "ELEVENPAY_LATE_PAYMENT_POLICY"],
    ]) {
      const value = this.#env[`${binding.env_prefix}_${suffix}`];
      if (value !== undefined) scoped[name] = value;
    }
    const settings = AdapterSettings.fromEnv(scoped);
    const service = new CheckoutService(
      store ?? new OrderStore(),
      client ?? new ElevenPayClient(settings.baseUrl, settings.apiKey, clientOptions),
      settings,
      { clock },
    );
    const project = new ProjectCheckout(binding, service, webhookSecret, clock);
    this.#checkouts.set(key, project);
    return project;
  }

  /**
   * Dispatch a delivery to the one project that registered this host AND path. Two projects may use
   * the same path on different hosts, so the path alone is ambiguous.
   */
  routeWebhook(host, path, headers, rawBody, { now = null } = {}) {
    for (const binding of this.#bindings.values()) {
      if (binding.webhook_host === host.toLowerCase() && binding.webhook_path === path) {
        return this.checkout(binding.key).handleWebhook(headers, rawBody, { now });
      }
    }
    return { status: 404, outcome: "unknown_endpoint" };
  }
}
