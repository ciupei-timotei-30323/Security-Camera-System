import assert from "node:assert/strict";
import test from "node:test";
import { createApp } from "../src/app.ts";
import { hashPassword } from "../src/password.ts";

const SECRET = "test-internal-secret";
const READ_SECRET = "test-tenant-read-secret";
const PROVISION_SECRET = "test-provision-secret";
const KEY = btoa(String.fromCharCode(...new Uint8Array(32).fill(7)));

function createHarness(passwordHash = "$2b$12$invalid-hash-for-tests") {
  const stored: Array<Record<string, unknown>> = [];
  const app = createApp({
    storeFor: () => ({
      findFactoryKit: async (username) => ({
        system_id: "sys-001",
        admin_username: username,
        password_hash: passwordHash,
      }),
      findTenant: async (systemId) => ({
        system_id: systemId,
        backend_url: "https://sys-001-api.example.test",
        mediamtx_url: "https://sys-001-cam.example.test",
        mqtt_ws_url: "wss://sys-001-mqtt.example.test/mqtt",
        mqtt_credentials_ciphertext:
          (stored.at(-1)?.mqttCredentialsCiphertext as string | undefined) ?? null,
      }),
      upsertTenant: async (tenant) => {
        stored.push(tenant);
      },
    }),
  });
  return { app, stored };
}

function internalHeaders(secret?: string): HeadersInit {
  return secret ? { "X-Internal-Secret": secret } : {};
}

test("health endpoint is available without internal credentials", async () => {
  const { app } = createHarness();
  const response = await app.request("/health");
  assert.equal(response.status, 200);
});

test("admin validation fails closed when the expected secret is missing", async () => {
  const { app } = createHarness();
  const response = await app.request(
    "/api/internal/validate-admin",
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username: "admin", password: "pass" }),
    },
    { DATABASE_URL: "postgresql://test", INTERNAL_API_SECRET: "" },
  );
  assert.equal(response.status, 503);
});

test("admin validation verifies PBKDF2 hashes and handles legacy bcrypt without running it", async () => {
  const password = "a-strong-admin-password";
  const passwordHash = await hashPassword(password);
  assert.match(passwordHash, /^PBKDF2-SHA256\$12000\$/);

  const { app } = createHarness(passwordHash);
  const request = (candidate: string) =>
    app.request(
      "/api/internal/validate-admin",
      {
        method: "POST",
        headers: { "Content-Type": "application/json", ...internalHeaders(SECRET) },
        body: JSON.stringify({ username: "admin", password: candidate }),
      },
      { DATABASE_URL: "postgresql://test", INTERNAL_API_SECRET: SECRET },
    );

  const valid = await request(password);
  assert.equal(valid.status, 200);
  assert.deepEqual(await valid.json(), { systemId: "sys-001", username: "admin" });
  assert.equal((await request("incorrect-password")).status, 401);

  const legacy = await createHarness().app.request(
    "/api/internal/validate-admin",
    {
      method: "POST",
      headers: { "Content-Type": "application/json", ...internalHeaders(SECRET) },
      body: JSON.stringify({ username: "admin", password }),
    },
    { DATABASE_URL: "postgresql://test", INTERNAL_API_SECRET: SECRET },
  );
  assert.equal(legacy.status, 503);
  assert.deepEqual(await legacy.json(), {
    error: "Factory admin credentials must be reprovisioned",
  });
});

test("tenant config endpoint rejects an invalid read secret", async () => {
  const { app } = createHarness();
  const response = await app.request(
    "/api/internal/tenants/sys-001",
    { headers: internalHeaders("wrong") },
    { TENANT_CONFIG_READ_SECRET: READ_SECRET },
  );
  assert.equal(response.status, 403);
});

test("provision endpoint rejects missing and invalid provisioning secrets", async () => {
  const { app } = createHarness();
  const request = {
    method: "POST",
    headers: { "Content-Type": "application/json", ...internalHeaders("wrong") },
    body: "{}",
  };
  const missing = await app.request(
    "/api/internal/provision/tenant",
    request,
    { PROVISIONING_API_SECRET: "" },
  );
  const wrong = await app.request(
    "/api/internal/provision/tenant",
    request,
    { PROVISIONING_API_SECRET: PROVISION_SECRET },
  );
  assert.equal(missing.status, 503);
  assert.equal(wrong.status, 403);
});

test("provisioning hashes credentials and tenant lookup decrypts MQTT credentials", async () => {
  const { app, stored } = createHarness();
  const provisioned = await app.request(
    "/api/internal/provision/tenant",
    {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        ...internalHeaders(PROVISION_SECRET),
      },
      body: JSON.stringify({
        systemId: "sys-001",
        adminUsername: "site-admin",
        adminPassword: "a-strong-admin-password",
        piApiKey: "a-unique-edge-pi-api-key",
        backendUrl: "https://sys-001-api.example.test",
        mediamtxUrl: "https://sys-001-cam.example.test",
        mqttWsUrl: "wss://sys-001-mqtt.example.test/mqtt",
        mqttUsername: "dashboard-sys-001",
        mqttPassword: "a-unique-mqtt-password",
      }),
    },
    {
      DATABASE_URL: "postgresql://test",
      PROVISIONING_API_SECRET: PROVISION_SECRET,
      TENANT_CREDENTIALS_ENCRYPTION_KEY: KEY,
    },
  );

  assert.equal(provisioned.status, 200);
  assert.deepEqual(await provisioned.json(), { systemId: "sys-001", status: "provisioned" });
  assert.equal(stored.length, 1);
  assert.equal(stored[0]?.passwordHash === "a-strong-admin-password", false);
  assert.equal(stored[0]?.piApiKeyHash === "a-unique-edge-pi-api-key", false);
  assert.equal(stored[0]?.mqttCredentialsCiphertext === "a-unique-mqtt-password", false);

  const config = await app.request(
    "/api/internal/tenants/sys-001",
    { headers: internalHeaders(READ_SECRET) },
    {
      DATABASE_URL: "postgresql://test",
      TENANT_CONFIG_READ_SECRET: READ_SECRET,
      TENANT_CREDENTIALS_ENCRYPTION_KEY: KEY,
    },
  );
  assert.equal(config.status, 200);
  assert.equal(config.headers.get("cache-control"), "no-store");
  assert.deepEqual(await config.json(), {
    systemId: "sys-001",
    backendUrl: "https://sys-001-api.example.test",
    mediamtxUrl: "https://sys-001-cam.example.test",
    mqttWsUrl: "wss://sys-001-mqtt.example.test/mqtt",
    mqttUsername: "dashboard-sys-001",
    mqttPassword: "a-unique-mqtt-password",
  });
});

test("provisioning errors log useful details without plaintext secrets or database URLs", async () => {
  const databaseUrl = "postgresql://db-user:db-password@ep.example.neon.tech/app";
  const adminPassword = "a-strong-admin-password";
  const piApiKey = "a-unique-edge-pi-api-key";
  const mqttPassword = "a-unique-mqtt-password";
  const app = createApp({
    storeFor: () => ({
      findFactoryKit: async () => null,
      findTenant: async () => null,
      upsertTenant: async () => {
        throw new Error(
          `Database error for ${databaseUrl}; ${PROVISION_SECRET}; ${adminPassword}; ${piApiKey}; ${mqttPassword}`,
        );
      },
    }),
  });
  const logged: unknown[][] = [];
  const originalError = console.error;
  console.error = (...args) => logged.push(args);

  let response: Response;
  try {
    response = await app.request(
      "/api/internal/provision/tenant",
      {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          ...internalHeaders(PROVISION_SECRET),
        },
        body: JSON.stringify({
          systemId: "sys-001",
          adminUsername: "site-admin",
          adminPassword,
          piApiKey,
          backendUrl: "https://sys-001-api.example.test",
          mediamtxUrl: "https://sys-001-cam.example.test",
          mqttWsUrl: "wss://sys-001-mqtt.example.test/mqtt",
          mqttUsername: "dashboard-sys-001",
          mqttPassword,
        }),
      },
      {
        DATABASE_URL: databaseUrl,
        PROVISIONING_API_SECRET: PROVISION_SECRET,
        TENANT_CREDENTIALS_ENCRYPTION_KEY: KEY,
      },
    );
  } finally {
    console.error = originalError;
  }

  assert.equal(response.status, 503);
  const details = logged[0]?.[1] as {
    name: string;
    message: string;
    stack: string | undefined;
  };
  assert.equal(details.name, "Error");
  assert.match(details.message, /\[REDACTED_DATABASE_URL\]/);
  assert.match(details.message, /\[REDACTED\]/);
  assert.equal(typeof details.stack, "string");
  const serializedDetails = JSON.stringify(details);
  for (const secret of [
    databaseUrl,
    PROVISION_SECRET,
    KEY,
    adminPassword,
    piApiKey,
    mqttPassword,
  ]) {
    assert.equal(serializedDetails.includes(secret), false);
  }
});

test("provisioning rejects URL hosts that do not match the tenant", async () => {
  const { app, stored } = createHarness();
  const response = await app.request(
    "/api/internal/provision/tenant",
    {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        ...internalHeaders(PROVISION_SECRET),
      },
      body: JSON.stringify({
        systemId: "sys-001",
        adminUsername: "site-admin",
        adminPassword: "a-strong-admin-password",
        piApiKey: "a-unique-edge-pi-api-key",
        backendUrl: "https://sys-002-api.example.test",
        mediamtxUrl: "https://sys-001-cam.example.test",
        mqttWsUrl: "wss://sys-001-mqtt.example.test",
        mqttUsername: "dashboard-sys-001",
        mqttPassword: "a-unique-mqtt-password",
      }),
    },
    { PROVISIONING_API_SECRET: PROVISION_SECRET },
  );
  assert.equal(response.status, 400);
  assert.equal(stored.length, 0);
});
