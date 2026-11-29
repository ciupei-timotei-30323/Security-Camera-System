import assert from "node:assert/strict";
import test from "node:test";
import {
  buildRealtimeTicket,
  buildWhepUrl,
  handleRealtimeTicket,
  RealtimeNotConfiguredError,
} from "./realtime-ticket.ts";
import { clearTenantConfigCache } from "./tenant-config.ts";
import { sealSession, SESSION_COOKIE_NAME } from "./session-crypto.ts";

const SECRET = "test-bff-session-secret-at-least-32-bytes-long";
const TENANT_ENV = {
  EXTERNAL_AUTH_URL: "https://auth.example.com",
  TENANT_CONFIG_READ_SECRET: "tenant-read-secret",
};
const tenant = {
  systemId: "sys-001",
  backendUrl: "https://sys-001-api.example.com",
  mediamtxUrl: "https://sys-001-cam.example.com",
  mqttWsUrl: "wss://sys-001-mqtt.example.com/mqtt",
  mqttUsername: "dashboard",
  mqttPassword: "tenant-password",
};

process.env.BFF_SESSION_SECRET = SECRET;

function sessionCookie(systemId: string): string {
  const exp = Math.floor(Date.now() / 1000) + 600;
  const sealed = sealSession({ systemId, edgeJwt: `jwt-for-${systemId}`, exp }, SECRET);
  return `${SESSION_COOKIE_NAME}=${encodeURIComponent(sealed)}`;
}

function tenantResponse(config: typeof tenant): Response {
  return new Response(JSON.stringify(config), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

test("buildWhepUrl appends the tenant path and rejects invalid system ids", () => {
  assert.equal(buildWhepUrl("https://cam.example.com/", "sys-001"), "https://cam.example.com/sys-001/whep");
  assert.throws(() => buildWhepUrl("https://cam.example.com", "sys 001"), RealtimeNotConfiguredError);
});

test("buildRealtimeTicket always includes Cloudflare STUN and tenant endpoints", async () => {
  const ticket = await buildRealtimeTicket(
    { systemId: "sys-001", edgeJwt: "edge-jwt", exp: Math.floor(Date.now() / 1000) + 600 },
    tenant,
    {},
    async () => {
      throw new Error("TURN should not be requested");
    },
  );
  assert.deepEqual(ticket, {
    systemId: "sys-001",
    webrtcWhepUrl: "https://sys-001-cam.example.com/sys-001/whep",
    streamToken: "edge-jwt",
    mqttWsUrl: "wss://sys-001-mqtt.example.com/mqtt",
    mqttUsername: "dashboard",
    mqttPassword: "tenant-password",
    iceServers: [{ urls: ["stun:stun.cloudflare.com:3478"] }],
  });
});

test("optional TURN is requested only when both credentials are configured", async () => {
  let requests = 0;
  const mockFetch: typeof fetch = async (_input, init) => {
    requests += 1;
    assert.equal(init?.method, "POST");
    assert.equal(new Headers(init?.headers).get("authorization"), "Bearer turn-token");
    assert.deepEqual(JSON.parse(String(init?.body)), { ttl: 3600 });
    return new Response(
      JSON.stringify({
        iceServers: [{ urls: ["turn:turn.example.com:3478"], username: "temporary", credential: "short-lived" }],
      }),
      { status: 200 },
    );
  };
  const session = { systemId: "sys-001", edgeJwt: "jwt", exp: 1 };
  const onlyStun = await buildRealtimeTicket(session, tenant, { CLOUDFLARE_TURN_KEY_ID: "key" }, mockFetch);
  assert.equal(requests, 0);
  assert.equal(onlyStun.iceServers.length, 1);

  const withTurn = await buildRealtimeTicket(
    session,
    tenant,
    { CLOUDFLARE_TURN_KEY_ID: "key", CLOUDFLARE_TURN_API_TOKEN: "turn-token" },
    mockFetch,
  );
  assert.equal(requests, 1);
  assert.deepEqual(withTurn.iceServers, [
    { urls: ["stun:stun.cloudflare.com:3478"] },
    { urls: ["turn:turn.example.com:3478"], username: "temporary", credential: "short-lived" },
  ]);
});

test("buildRealtimeTicket rejects a tenant without MediaMTX", async () => {
  await assert.rejects(
    () => buildRealtimeTicket({ systemId: "sys-001", edgeJwt: "jwt", exp: 1 }, { ...tenant, mediamtxUrl: null }),
    RealtimeNotConfiguredError,
  );
});

test("GET /api/realtime/ticket resolves tenant config from the sealed session", async () => {
  clearTenantConfigCache();
  const request = new Request("https://dashboard.example.com/api/realtime/ticket", {
    headers: { cookie: sessionCookie("sys-001") },
  });
  let registryUrl = "";
  const response = await handleRealtimeTicket(request, TENANT_ENV, async (input, init) => {
    registryUrl = String(input);
    assert.equal(new Headers(init?.headers).get("x-internal-secret"), "tenant-read-secret");
    return tenantResponse(tenant);
  });
  assert.equal(response.status, 200);
  assert.equal(registryUrl, "https://auth.example.com/api/internal/tenants/sys-001");
  const body = (await response.json()) as Record<string, unknown>;
  assert.equal(body.webrtcWhepUrl, "https://sys-001-cam.example.com/sys-001/whep");
  assert.deepEqual(body.iceServers, [{ urls: ["stun:stun.cloudflare.com:3478"] }]);
  clearTenantConfigCache();
});

test("GET /api/realtime/ticket keeps tenant endpoints isolated by session systemId", async () => {
  clearTenantConfigCache();
  const endpoints: string[] = [];
  const fetchImpl: typeof fetch = async (input) => {
    const url = String(input);
    endpoints.push(url);
    const systemId = url.endsWith("sys-001") ? "sys-001" : "sys-002";
    return tenantResponse({
      ...tenant,
      systemId,
      mediamtxUrl: `https://${systemId}-cam.example.com`,
    });
  };
  const one = await handleRealtimeTicket(
    new Request("https://dashboard.example.com/api/realtime/ticket", {
      headers: { cookie: sessionCookie("sys-001") },
    }),
    TENANT_ENV,
    fetchImpl,
  );
  const two = await handleRealtimeTicket(
    new Request("https://dashboard.example.com/api/realtime/ticket", {
      headers: { cookie: sessionCookie("sys-002") },
    }),
    TENANT_ENV,
    fetchImpl,
  );
  assert.equal(((await one.json()) as Record<string, unknown>).webrtcWhepUrl, "https://sys-001-cam.example.com/sys-001/whep");
  assert.equal(((await two.json()) as Record<string, unknown>).webrtcWhepUrl, "https://sys-002-cam.example.com/sys-002/whep");
  assert.equal(endpoints.length, 2);
  clearTenantConfigCache();
});
