import assert from "node:assert/strict";
import test from "node:test";
import {
  clearTenantConfigCache,
  getTenantConfig,
  TenantConfigUnavailableError,
} from "./tenant-config.ts";

const env = {
  EXTERNAL_AUTH_URL: "https://auth.example.com",
  TENANT_CONFIG_READ_SECRET: "server-only-secret",
};
const config = {
  systemId: "sys-001",
  backendUrl: "https://sys-001-api.example.com",
  mediamtxUrl: "https://sys-001-cam.example.com",
  mqttWsUrl: "wss://sys-001-mqtt.example.com/mqtt",
  mqttUsername: "dashboard",
  mqttPassword: "secret",
};

test("tenant config is read with the BFF-only secret and cached for its TTL", async () => {
  clearTenantConfigCache();
  let calls = 0;
  const fetchImpl: typeof fetch = async (_input, init) => {
    calls += 1;
    assert.equal(new Headers(init?.headers).get("x-internal-secret"), "server-only-secret");
    return new Response(JSON.stringify(config), { status: 200 });
  };
  await getTenantConfig("sys-001", { env, fetchImpl, now: 0 });
  await getTenantConfig("sys-001", { env, fetchImpl, now: 59_999 });
  assert.equal(calls, 1);
  await getTenantConfig("sys-001", { env, fetchImpl, now: 60_001 });
  assert.equal(calls, 2);
  clearTenantConfigCache();
});

test("tenant config rejects mismatched identity and unsafe endpoint protocols", async () => {
  clearTenantConfigCache();
  await assert.rejects(
    () =>
      getTenantConfig("sys-001", {
        env,
        fetchImpl: async () => new Response(JSON.stringify({ ...config, systemId: "sys-002" })),
      }),
    TenantConfigUnavailableError,
  );
  await assert.rejects(
    () =>
      getTenantConfig("sys-001", {
        env,
        fetchImpl: async () =>
          new Response(JSON.stringify({ ...config, backendUrl: "file:///etc/passwd" })),
      }),
    TenantConfigUnavailableError,
  );
  clearTenantConfigCache();
});
