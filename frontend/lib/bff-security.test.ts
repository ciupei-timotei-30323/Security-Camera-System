import assert from "node:assert/strict";
import test, { afterEach, beforeEach } from "node:test";
import { handleProxy } from "./bff-proxy.ts";
import { handleLogin } from "./bff-login.ts";
import { handleLogout } from "./bff-logout.ts";
import { sealSession, SESSION_COOKIE_NAME } from "./session-crypto.ts";
import { sessionCookieOptions } from "./session-cookie.ts";
import { isRouteAllowed } from "./route-allowlist.ts";
import { buildUpstreamHeaders } from "./edge-router.ts";
import { clearTenantConfigCache } from "./tenant-config.ts";

const SECRET = "test-bff-session-secret-at-least-32-bytes-long";
const REAL_FETCH = globalThis.fetch;

interface Captured {
  url: string;
  method: string;
  headers: Headers;
  body: string | null;
}

function captureFetch(responder: () => Response): Captured[] {
  const calls: Captured[] = [];

  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const request = input instanceof Request ? input : new Request(input as string, init);
    const url = new URL(request.url);

    if (url.pathname.startsWith("/api/internal/tenants/")) {
      const systemId = url.pathname.split("/").at(-1) ?? "";
      if (systemId !== "sys-001" && systemId !== "sys-002") {
        return jsonResponse(404, { error: "Tenant not found" });
      }
      return jsonResponse(200, {
        systemId,
        backendUrl: `https://${systemId}-api.example.com`,
        mediamtxUrl: `https://${systemId}-cam.example.com`,
        mqttWsUrl: `wss://${systemId}-mqtt.example.com/mqtt`,
        mqttUsername: "dashboard",
        mqttPassword: "dashboard-pass",
      });
    }

    calls.push({
      url: request.url,
      method: request.method,
      headers: request.headers,
      body: init?.body ? String(init.body) : null,
    });

    return responder();
  }) as typeof fetch;

  return calls;
}

function jsonResponse(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function sessionCookie(systemId: string, ttlSeconds = 600): string {
  const exp = Math.floor(Date.now() / 1000) + ttlSeconds;
  const sealed = sealSession({ systemId, edgeJwt: `jwt-for-${systemId}`, exp }, SECRET);

  return `${SESSION_COOKIE_NAME}=${encodeURIComponent(sealed)}`;
}

function proxyRequest(
  path: string,
  init: { method?: string; headers?: Record<string, string>; body?: BodyInit } = {},
): Request {
  return new Request(`https://dashboard.example.com/api/${path}`, {
    method: init.method ?? "GET",
    headers: { host: "dashboard.example.com", ...(init.headers ?? {}) },
    body: init.body,
  });
}

beforeEach(() => {
  clearTenantConfigCache();
  process.env.BFF_SESSION_SECRET = SECRET;
  process.env.EXTERNAL_AUTH_URL = "https://auth.example.com";
  process.env.TENANT_CONFIG_READ_SECRET = "tenant-read-secret";
  process.env.CF_ACCESS_CLIENT_ID = "test-access-client-id";
  process.env.CF_ACCESS_CLIENT_SECRET = "test-access-client-secret";
  delete process.env.ALLOWED_ORIGINS;
  delete process.env.TRUST_PROXY_HEADERS;
  delete process.env.COOKIE_SECURE;
});

afterEach(() => {
  globalThis.fetch = REAL_FETCH;
  delete process.env.TRUST_PROXY_HEADERS;
});

// --- (a) device / ingestion routes can never be reached through the BFF -----------------------

test("allowlist rejects device and ingestion routes", () => {
  const forbiddenRoutes: Array<[string, string[]]> = [
    ["POST", ["events"]],
    ["POST", ["events", "analyze"]],
    ["POST", ["camera", "frame"]],
    ["GET", ["device", "status"]],
    ["POST", ["device", "register"]],
  ];

  for (const [method, path] of forbiddenRoutes) {
    assert.equal(isRouteAllowed(method, path), false, `${method} /api/${path.join("/")}`);
  }

  assert.equal(isRouteAllowed("GET", ["events"]), true);
  assert.equal(isRouteAllowed("GET", ["events", "12", "face"]), true);
  assert.equal(isRouteAllowed("GET", ["events", "abc"]), false);
});

test("BFF answers 404 (and never proxies) for device routes", async () => {
  const calls = captureFetch(() => jsonResponse(200, { ok: true }));

  const cases: Array<[string, string, BodyInit | undefined]> = [
    ["POST", "events", JSON.stringify({ hello: "world" })],
    ["POST", "events/analyze", JSON.stringify({ hello: "world" })],
    ["POST", "camera/frame", "frame-bytes"],
    ["GET", "device/status", undefined],
    ["POST", "device/status", undefined],
  ];

  for (const [method, path, body] of cases) {
    const response = await handleProxy(
      proxyRequest(path, {
        method,
        headers: {
          "content-type": "application/json",
          authorization: "Bearer client-token",
          "x-api-key": "dev-only-api-key",
          origin: "https://dashboard.example.com",
          cookie: sessionCookie("sys-001"),
        },
        body,
      }),
      path.split("/"),
    );

    assert.equal(response.status, 404, `${method} /api/${path} must be 404`);
  }

  assert.equal(calls.length, 0, "no device request may reach an upstream backend");
});

test("proxy strips X-Api-Key, X-Internal-Secret and client Authorization", async () => {
  const calls = captureFetch(() => jsonResponse(200, { status: "ok" }));

  const response = await handleProxy(
    proxyRequest("system/status", {
      headers: {
        authorization: "Bearer client-supplied",
        "x-api-key": "dev-only-api-key",
        "x-internal-secret": "dev-only-internal-secret",
        cookie: sessionCookie("sys-001"),
      },
    }),
    ["system", "status"],
  );

  assert.equal(response.status, 200);
  assert.equal(calls.length, 1);

  const upstream = calls[0];
  assert.equal(upstream.url, "https://sys-001-api.example.com/api/system/status");
  assert.equal(upstream.headers.get("authorization"), "Bearer jwt-for-sys-001");
  assert.equal(upstream.headers.get("cf-access-client-id"), "test-access-client-id");
  assert.equal(upstream.headers.get("cf-access-client-secret"), "test-access-client-secret");
  assert.equal(upstream.headers.get("x-api-key"), null);
  assert.equal(upstream.headers.get("x-internal-secret"), null);
  assert.equal(upstream.headers.get("cookie"), null);
});

test("buildUpstreamHeaders can never forward credential headers", () => {
  const request = proxyRequest("users", {
    headers: {
      authorization: "Bearer nope",
      "x-api-key": "nope",
      "x-internal-secret": "nope",
    },
  });

  const headers = buildUpstreamHeaders(request, "sealed-jwt");

  assert.equal(headers.get("authorization"), "Bearer sealed-jwt");
  assert.equal(headers.get("x-api-key"), null);
  assert.equal(headers.get("x-internal-secret"), null);
});

// --- (b) CSRF: cross-origin state-changing requests are rejected -----------------------------

test("proxy rejects cross-origin POST/PUT/PATCH/DELETE with 403", async () => {
  const calls = captureFetch(() => jsonResponse(200, {}));

  const cases: Array<[string, string]> = [
    ["POST", "users"],
    ["DELETE", "users/3"],
    ["PUT", "away-mode-settings"],
    ["PUT", "settings/away-mode"],
    ["DELETE", "events/5"],
  ];

  for (const [method, path] of cases) {
    const response = await handleProxy(
      proxyRequest(path, {
        method,
        headers: {
          "content-type": "application/json",
          origin: "https://evil.example.net",
          cookie: sessionCookie("sys-001"),
        },
        body: method === "DELETE" ? undefined : "{}",
      }),
      path.split("/"),
    );

    assert.equal(response.status, 403, `${method} /api/${path} must be 403`);
  }

  assert.equal(calls.length, 0);
});

test("proxy rejects state-changing requests without an Origin header", async () => {
  const response = await handleProxy(
    proxyRequest("users", {
      method: "POST",
      headers: { "content-type": "application/json", cookie: sessionCookie("sys-001") },
      body: "{}",
    }),
    ["users"],
  );

  assert.equal(response.status, 403);
});

test("proxy accepts same-origin and allowlisted-origin writes", async () => {
  captureFetch(() => jsonResponse(200, {}));

  const sameOrigin = await handleProxy(
    proxyRequest("users", {
      method: "POST",
      headers: {
        "content-type": "application/json",
        origin: "https://dashboard.example.com",
        cookie: sessionCookie("sys-001"),
      },
      body: "{}",
    }),
    ["users"],
  );

  assert.equal(sameOrigin.status, 200);

  process.env.ALLOWED_ORIGINS = "https://dashboard.example.com, https://other.example.com";
  process.env.TRUST_PROXY_HEADERS = "true";

  const forwardedHost = await handleProxy(
    new Request("https://backend.internal/api/users", {
      method: "POST",
      headers: {
        host: "backend.internal",
        "x-forwarded-host": "camera.example.com",
        origin: "https://camera.example.com",
        "content-type": "application/json",
        cookie: sessionCookie("sys-001"),
      },
      body: "{}",
    }),
    ["users"],
  );

  assert.equal(forwardedHost.status, 200);

  const allowlisted = await handleProxy(
    new Request("https://backend.internal/api/users", {
      method: "POST",
      headers: {
        host: "backend.internal",
        origin: "https://other.example.com",
        "content-type": "application/json",
        cookie: sessionCookie("sys-001"),
      },
      body: "{}",
    }),
    ["users"],
  );

  assert.equal(allowlisted.status, 200);
});

test("logout rejects cross-origin but still clears the cookie", async () => {
  const calls = captureFetch(() => jsonResponse(200, {}));

  const response = await handleLogout(
    new Request("https://dashboard.example.com/api/auth/logout", {
      method: "POST",
      headers: {
        host: "dashboard.example.com",
        origin: "https://evil.example.net",
        cookie: sessionCookie("sys-001"),
      },
    }),
  );

  assert.equal(response.status, 403);
  assert.match(response.headers.get("set-cookie") ?? "", /bff_session=;/);
  assert.equal(calls.length, 0);
});

// --- session cookie policy -------------------------------------------------------------------

test("session cookie is HttpOnly, SameSite=Lax, Path=/ and Secure only over https", () => {
  const plain = sessionCookieOptions("2030-01-01T00:00:00Z", new Request("http://lan.local/"));
  assert.equal(plain.httpOnly, true);
  assert.equal(plain.sameSite, "lax");
  assert.equal(plain.path, "/");
  assert.equal(plain.secure, false);

  const tunnel = sessionCookieOptions(
    "2030-01-01T00:00:00Z",
    new Request("http://localhost:3000/", { headers: { "x-forwarded-proto": "https" } }),
  );
  assert.equal(tunnel.secure, true);

  const previous = process.env.NODE_ENV;
  // `NODE_ENV` is read at call time, so a temporary cast is enough for this assertion.
  (process.env as Record<string, string | undefined>).NODE_ENV = "production";

  try {
    assert.equal(sessionCookieOptions().secure, true);
  } finally {
    (process.env as Record<string, string | undefined>).NODE_ENV = previous;
  }
});

test("proxy clears the cookie and answers 401 when the sealed cookie is missing or tampered", async () => {
  const missing = await handleProxy(
    proxyRequest("system/status", { headers: {} }),
    ["system", "status"],
  );

  assert.equal(missing.status, 401);
  assert.match(missing.headers.get("set-cookie") ?? "", /bff_session=;/);

  const tampered = await handleProxy(
    proxyRequest("system/status", {
      headers: { cookie: `${SESSION_COOKIE_NAME}=v1.aaaa.bbbb.cccc` },
    }),
    ["system", "status"],
  );

  assert.equal(tampered.status, 401);
});

test("expired sealed cookies are rejected", async () => {
  const expired = await handleProxy(
    proxyRequest("system/status", { headers: { cookie: sessionCookie("sys-001", -60) } }),
    ["system", "status"],
  );

  assert.equal(expired.status, 401);
});

test("proxy routes strictly by the sealed systemId and 403s unmapped systems", async () => {
  const calls = captureFetch(() => jsonResponse(200, { ok: true }));

  const response = await handleProxy(
    proxyRequest("system/status?systemId=sys-002", {
      headers: { cookie: sessionCookie("sys-001") },
    }),
    ["system", "status"],
  );

  assert.equal(response.status, 200);
  // A query-string `systemId` must never influence the upstream target.
  assert.equal(calls[0].url, "https://sys-001-api.example.com/api/system/status?systemId=sys-002");

  const unmapped = await handleProxy(
    proxyRequest("system/status", { headers: { cookie: sessionCookie("sys-999") } }),
    ["system", "status"],
  );

  assert.equal(unmapped.status, 403);
});

test("MJPEG streams keep their content type and are marked non-buffered", async () => {
  captureFetch(
    () =>
      new Response("--frame\r\n", {
        status: 200,
        headers: { "Content-Type": "multipart/x-mixed-replace; boundary=frame" },
      }),
  );

  const response = await handleProxy(
    proxyRequest("camera/stream", { headers: { cookie: sessionCookie("sys-001") } }),
    ["camera", "stream"],
  );

  assert.equal(response.status, 200);
  assert.match(response.headers.get("content-type") ?? "", /multipart\/x-mixed-replace/);
  assert.equal(response.headers.get("cache-control"), "no-store, no-transform");
  assert.equal(response.headers.get("x-accel-buffering"), "no");
});

test("upstream 401 is turned into a cleared session", async () => {
  captureFetch(() => jsonResponse(401, { title: "Unauthorized" }));

  const response = await handleProxy(
    proxyRequest("auth/me", { headers: { cookie: sessionCookie("sys-001") } }),
    ["auth", "me"],
  );

  assert.equal(response.status, 401);
  assert.match(response.headers.get("set-cookie") ?? "", /bff_session=;/);
});

// --- tenant routing and explicit local-user tenant selection -------------------------------

test("proxy uses the sealed tenant id to query the tenant registry", async () => {
  const calls = captureFetch(() => jsonResponse(200, { ok: true }));

  const response = await handleProxy(
    proxyRequest("system/status", { headers: { cookie: sessionCookie("sys-002") } }),
    ["system", "status"],
  );

  assert.equal(response.status, 200);
  assert.equal(calls[0]?.url, "https://sys-002-api.example.com/api/system/status");
});

// --- local login always requires a tenant id unless factory IAM identifies the tenant --------

function loginRequest(body: unknown, headers: Record<string, string> = {}): Request {
  return new Request("https://dashboard.example.com/api/auth/login", {
    method: "POST",
    headers: {
      host: "dashboard.example.com",
      origin: "https://dashboard.example.com",
      "content-type": "application/json",
      ...headers,
    },
    body: JSON.stringify(body),
  });
}

test("login with a systemId routes through tenant registry and seals JWT into the cookie", async () => {
  const calls = captureFetch(() =>
    jsonResponse(200, {
      token: "backend-jwt-1",
      expiresAtUtc: new Date(Date.now() + 600_000).toISOString(),
      user: { id: 1, username: "admin", role: "Admin", systemId: "sys-001" },
    }),
  );

  const response = await handleLogin(
    loginRequest({ username: "admin", password: "secret", systemId: "sys-001" }),
  );

  assert.equal(response.status, 200);
  assert.equal(calls[0].url, "https://sys-001-api.example.com/api/auth/login");
  assert.equal(calls[0].headers.get("cf-access-client-id"), "test-access-client-id");

  const raw = await response.text();
  assert.equal(raw.includes("backend-jwt-1"), false, "the raw JWT must never reach JS");

  const setCookie = response.headers.get("set-cookie") ?? "";
  assert.match(setCookie, /bff_session=v1\./);
  assert.match(setCookie, /HttpOnly/i);
  assert.match(setCookie, /SameSite=lax/i);
  assert.match(setCookie, /Path=\//);
});

test("login accepts an allowlisted origin or a trusted forwarded public host", async () => {
  const calls = captureFetch(() =>
    jsonResponse(200, {
      token: "backend-jwt-1",
      expiresAtUtc: new Date(Date.now() + 600_000).toISOString(),
      user: { id: 1, username: "admin", role: "Admin", systemId: "sys-001" },
    }),
  );
  const body = { username: "admin", password: "secret", systemId: "sys-001" };
  const publicOrigin = "https://cam.morannon.systems";

  process.env.ALLOWED_ORIGINS = publicOrigin;
  const allowlisted = await handleLogin(
    loginRequest(body, { host: "security-camera.vercel.app", origin: publicOrigin }),
  );
  assert.equal(allowlisted.status, 200);

  delete process.env.ALLOWED_ORIGINS;
  process.env.TRUST_PROXY_HEADERS = "true";
  const forwardedHost = await handleLogin(
    loginRequest(body, {
      host: "security-camera.vercel.app",
      origin: publicOrigin,
      "x-forwarded-host": "cam.morannon.systems",
    }),
  );
  assert.equal(forwardedHost.status, 200);

  const standardForwarded = await handleLogin(
    loginRequest(body, {
      host: "security-camera.vercel.app",
      origin: publicOrigin,
      forwarded: 'for=198.51.100.1;host="cam.morannon.systems";proto=https',
    }),
  );
  assert.equal(standardForwarded.status, 200);
  assert.equal(calls.length, 3);
});

test("login rejects untrusted or conflicting forwarded host headers", async () => {
  const calls = captureFetch(() => jsonResponse(200, {}));
  const publicOrigin = "https://cam.morannon.systems";
  const body = { username: "admin", password: "secret", systemId: "sys-001" };

  const untrusted = await handleLogin(
    loginRequest(body, {
      host: "security-camera.vercel.app",
      origin: publicOrigin,
      "x-forwarded-host": "cam.morannon.systems",
    }),
  );
  assert.equal(untrusted.status, 403);

  process.env.TRUST_PROXY_HEADERS = "true";
  const conflicting = await handleLogin(
    loginRequest(body, {
      host: "security-camera.vercel.app",
      origin: publicOrigin,
      "x-forwarded-host": "cam.morannon.systems",
      forwarded: "for=198.51.100.1;host=attacker.example;proto=https",
    }),
  );
  assert.equal(conflicting.status, 403);
  assert.equal(calls.length, 0);
});

test("local login without a systemId requires explicit tenant selection", async () => {
  captureFetch(() => jsonResponse(401, { title: "Unauthorized" }));

  const response = await handleLogin(loginRequest({ username: "admin", password: "wrong" }));

  assert.equal(response.status, 400);
  assert.equal(((await response.json()) as { code?: string }).code, "SYSTEM_ID_REQUIRED");
});

test("local login requires the systemId before attempting password authentication", async () => {
  captureFetch(() => jsonResponse(401, { title: "Unauthorized" }));

  const response = await handleLogin(loginRequest({ username: "admin", password: "secret" }));
  assert.equal(response.status, 400);
  assert.equal(((await response.json()) as { code?: string }).code, "SYSTEM_ID_REQUIRED");
});

test("login rejects invalid systemId and cross-origin attempts before touching a backend", async () => {
  const calls = captureFetch(() => jsonResponse(200, {}));

  const invalid = await handleLogin(
    loginRequest({ username: "admin", password: "x", systemId: "../etc/passwd" }),
  );

  assert.equal(invalid.status, 400);

  const crossOrigin = await handleLogin(
    new Request("https://dashboard.example.com/api/auth/login", {
      method: "POST",
      headers: {
        host: "dashboard.example.com",
        origin: "https://evil.example.net",
        "content-type": "application/json",
      },
      body: JSON.stringify({ username: "admin", password: "x" }),
    }),
  );

  assert.equal(crossOrigin.status, 403);
  assert.equal(calls.length, 0);
});

test("logout revokes the backend jti and always clears the cookie", async () => {
  const calls = captureFetch(() => jsonResponse(204, null));

  const response = await handleLogout(
    new Request("https://dashboard.example.com/api/auth/logout", {
      method: "POST",
      headers: {
        host: "dashboard.example.com",
        origin: "https://dashboard.example.com",
        cookie: sessionCookie("sys-001"),
      },
    }),
  );

  assert.equal(response.status, 200);
  assert.equal(calls[0].url, "https://sys-001-api.example.com/api/auth/logout");
  assert.equal(calls[0].method, "POST");
  assert.equal(calls[0].headers.get("authorization"), "Bearer jwt-for-sys-001");
  assert.match(response.headers.get("set-cookie") ?? "", /bff_session=;/);
});

test("logout clears the cookie even when the backend is unreachable", async () => {
  globalThis.fetch = (async () => {
    throw new TypeError("fetch failed");
  }) as typeof fetch;

  const response = await handleLogout(
    new Request("https://dashboard.example.com/api/auth/logout", {
      method: "POST",
      headers: {
        host: "dashboard.example.com",
        origin: "https://dashboard.example.com",
        cookie: sessionCookie("sys-001"),
      },
    }),
  );

  assert.equal(response.status, 200);
  assert.match(response.headers.get("set-cookie") ?? "", /bff_session=;/);
});

// --- (d) production refuses to start without a strong session secret ---------------------------

test("startup validation fails without a strong BFF_SESSION_SECRET", async () => {
  const { assertSessionSecretConfigured } = await import("./session-startup.ts");

  delete process.env.BFF_SESSION_SECRET;
  assert.throws(() => assertSessionSecretConfigured(), /BFF_SESSION_SECRET is not configured/);
  process.env.BFF_SESSION_SECRET = "replace-me-with-a-long-random-secret-value";
  assert.throws(() => assertSessionSecretConfigured(), /development\/sample value/);
});

test("production startup requires tenant registry and Cloudflare Access credentials", async () => {
  const { assertProductionBffConfig } = await import("./edge-router.ts");
  const env = {
    NODE_ENV: "production",
    EXTERNAL_AUTH_URL: "https://auth.example.com",
    INTERNAL_API_SECRET: "internal-secret-12345678901234567890",
    TENANT_CONFIG_READ_SECRET: "tenant-read-secret-12345678901234567890",
  };
  assert.throws(
    () => assertProductionBffConfig(env),
    /Cloudflare Access service-token credentials/,
  );

  assert.doesNotThrow(() =>
    assertProductionBffConfig({
      ...env,
      CF_ACCESS_CLIENT_ID: "client-id",
      CF_ACCESS_CLIENT_SECRET: "client-secret",
    }),
  );
  assert.throws(
    () => assertProductionBffConfig({ ...env, TENANT_CONFIG_READ_SECRET: undefined }),
    /TENANT_CONFIG_READ_SECRET/,
  );
});

// --- (e) client-address forwarding is opt-in ---------------------------------------------------

test("client IP is only forwarded when a trusted proxy is configured", async () => {
  const { getClientIp } = await import("./edge-router.ts");

  delete process.env.TRUST_PROXY_HEADERS;

  const request = new Request("https://dashboard.example.com/api/auth/login", {
    method: "POST",
    headers: {
      host: "dashboard.example.com",
      "x-forwarded-for": "203.0.113.7, 10.0.0.1",
      "cf-connecting-ip": "203.0.113.9",
    },
  });

  // Default posture: a client-supplied header must not reach the limiter's partition key.
  assert.equal(getClientIp(request), null);

  process.env.TRUST_PROXY_HEADERS = "true";

  try {
    // Cloudflare's dedicated header wins when present.
    assert.equal(getClientIp(request), "203.0.113.9");

    const forwardedOnly = new Request("https://dashboard.example.com/api/auth/login", {
      method: "POST",
      headers: { host: "dashboard.example.com", "x-forwarded-for": "203.0.113.7, 10.0.0.1" },
    });

    assert.equal(getClientIp(forwardedOnly), "203.0.113.7");

    const noHeaders = new Request("https://dashboard.example.com/api/auth/login", {
      method: "POST",
      headers: { host: "dashboard.example.com" },
    });

    assert.equal(getClientIp(noHeaders), null);

    const calls = captureFetch(() => jsonResponse(200, { ok: true }));
    const headers = buildUpstreamHeaders(
      new Request("https://dashboard.example.com/api/system/status", {
        method: "GET",
        headers: { host: "dashboard.example.com", "x-forwarded-for": "203.0.113.7" },
      }),
      "jwt-for-sys-001",
    );

    assert.equal(headers.get("x-forwarded-for"), "203.0.113.7");
    assert.equal(calls.length, 0);
  } finally {
    delete process.env.TRUST_PROXY_HEADERS;
  }
});
