import { getClientIp, getCloudflareAccessHeaders, isRequestOriginAllowed, isValidSystemId, BackendNotConfiguredError } from "./edge-router.ts";
import { sessionSetCookieHeader } from "./session-cookie.ts";
import { getSessionSecret, sealSession } from "./session-crypto.ts";
import type { AuthUser, ProblemDetails } from "./types.ts";
import { isRouteAllowed } from "./route-allowlist.ts";
import {
  getTenantConfig,
  TenantConfigNotFoundError,
  TenantConfigUnavailableError,
} from "./tenant-config.ts";

const LOGIN_TIMEOUT_MS = 15_000;

interface LoginSuccessBody {
  token: string;
  expiresAtUtc: string;
  user: AuthUser;
}

function problem(status: number, title: string, detail?: string, code?: string): Response {
  const body: Record<string, unknown> = { title, status };
  if (detail) body.detail = detail;
  if (code) body.code = code;
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/problem+json", "Cache-Control": "no-store" },
  });
}

function unauthorized(): Response {
  return problem(401, "Unauthorized", "Invalid username or password.");
}

async function postLogin(
  backendUrl: string,
  credentials: { username: string; password: string; systemId: string },
  clientIp: string | null,
): Promise<Response> {
  const headers = getCloudflareAccessHeaders();
  headers.set("Content-Type", "application/json");
  headers.set("Accept", "application/json");
  if (clientIp) headers.set("X-Forwarded-For", clientIp);

  return fetch(`${backendUrl}/api/auth/login`, {
    method: "POST",
    headers,
    body: JSON.stringify(credentials),
    cache: "no-store",
    signal: AbortSignal.timeout(LOGIN_TIMEOUT_MS),
  });
}

async function parseLogin(upstream: Response): Promise<LoginSuccessBody | null> {
  if (!upstream.ok) return null;
  try {
    const parsed = (await upstream.json()) as Partial<LoginSuccessBody>;
    if (
      typeof parsed.token !== "string" ||
      !parsed.token ||
      typeof parsed.expiresAtUtc !== "string" ||
      !parsed.expiresAtUtc ||
      !parsed.user ||
      typeof parsed.user !== "object"
    ) {
      return null;
    }
    return parsed as LoginSuccessBody;
  } catch {
    return null;
  }
}

async function relayBackendError(upstream: Response): Promise<Response> {
  const status = upstream.status >= 400 && upstream.status < 500 ? upstream.status : 502;
  let parsed: ProblemDetails | null = null;
  try {
    parsed = (await upstream.json()) as ProblemDetails;
  } catch {
    // Keep a generic response for non-JSON backend failures.
  }
  if (!parsed || typeof parsed !== "object") return unauthorized();
  return problem(status, parsed.title || "Login failed", parsed.detail, parsed.code);
}

function expiresAtUnixSeconds(expiresAtUtc: string): number | null {
  const parsed = new Date(expiresAtUtc).getTime();
  return Number.isNaN(parsed) ? null : Math.floor(parsed / 1000);
}

function sealedSessionResponse(request: Request, systemId: string, login: LoginSuccessBody): Response {
  if (!isValidSystemId(systemId)) {
    return problem(502, "Unexpected backend response", "The backend returned an invalid system id.");
  }
  const exp = expiresAtUnixSeconds(login.expiresAtUtc);
  if (exp === null) {
    return problem(502, "Unexpected backend response", "The backend returned an invalid expiry.");
  }
  const sealed = sealSession({ systemId, edgeJwt: login.token, exp }, getSessionSecret());
  const headers = new Headers({
    "Content-Type": "application/json",
    "Cache-Control": "no-store",
  });
  headers.append("Set-Cookie", sessionSetCookieHeader(sealed, request, login.expiresAtUtc));
  return new Response(JSON.stringify({ user: login.user, expiresAtUtc: login.expiresAtUtc }), {
    status: 200,
    headers,
  });
}

async function validateExternalAdmin(
  username: string,
  password: string,
  clientIp: string | null,
): Promise<string | null> {
  const base = process.env.EXTERNAL_AUTH_URL?.trim().replace(/\/+$/, "");
  const internalSecret = process.env.INTERNAL_API_SECRET?.trim();
  if (!base || !internalSecret) return null;

  try {
    const headers = new Headers({
      "Content-Type": "application/json",
      Accept: "application/json",
      "X-Internal-Secret": internalSecret,
    });
    if (clientIp) headers.set("X-Forwarded-For", clientIp);
    const response = await fetch(`${base}/api/internal/validate-admin`, {
      method: "POST",
      headers,
      body: JSON.stringify({ username, password }),
      cache: "no-store",
      signal: AbortSignal.timeout(LOGIN_TIMEOUT_MS),
    });
    if (!response.ok) return null;
    const body = (await response.json()) as { systemId?: unknown };
    return isValidSystemId(body.systemId) ? body.systemId : null;
  } catch {
    return null;
  }
}

function systemIdRequired(): Response {
  return problem(
    400,
    "Camera System ID required",
    "Enter the Camera System ID for your camera system.",
    "SYSTEM_ID_REQUIRED",
  );
}

function registryError(error: unknown): Response {
  if (error instanceof TenantConfigNotFoundError) return unauthorized();
  if (error instanceof TenantConfigUnavailableError || error instanceof BackendNotConfiguredError) {
    return problem(503, "Tenant routing unavailable", error.message);
  }
  throw error;
}

async function loginToTenant(
  request: Request,
  systemId: string,
  username: string,
  password: string,
  clientIp: string | null,
): Promise<Response> {
  const tenant = await getTenantConfig(systemId);
  let upstream: Response;
  try {
    upstream = await postLogin(
      tenant.backendUrl,
      { username, password, systemId },
      clientIp,
    );
  } catch (error) {
    if (error instanceof BackendNotConfiguredError) {
      return problem(503, "Upstream access is not configured", error.message);
    }
    return problem(502, "Cannot reach the camera backend", "The backend is unavailable.");
  }
  if (!upstream.ok) return relayBackendError(upstream);
  const login = await parseLogin(upstream);
  return login
    ? sealedSessionResponse(request, systemId, login)
    : problem(502, "Unexpected backend response", "The login response was incomplete.");
}

export async function handleLogin(request: Request): Promise<Response> {
  if (!isRouteAllowed("POST", ["auth", "login"])) {
    return problem(404, "Not found");
  }
  if (!isRequestOriginAllowed(request)) {
    return problem(403, "Forbidden", "Cross-origin login requests are not allowed.");
  }

  let raw: unknown;
  try {
    raw = await request.json();
  } catch {
    return problem(400, "Invalid request", "The login body must be valid JSON.");
  }
  if (typeof raw !== "object" || raw === null || Array.isArray(raw)) {
    return problem(400, "Invalid request", "The login body must be a JSON object.");
  }

  const body = raw as Record<string, unknown>;
  const username = typeof body.username === "string" ? body.username.trim() : "";
  const password = typeof body.password === "string" ? body.password : "";
  const requestedSystemId =
    typeof body.systemId === "string" && body.systemId.trim() ? body.systemId.trim() : undefined;
  if (!username || !password || username.length > 128 || password.length > 1024) {
    return problem(400, "Invalid request", "Username and password are required.");
  }
  if (requestedSystemId !== undefined && !isValidSystemId(requestedSystemId)) {
    return problem(400, "Invalid request", "systemId must match ^[a-zA-Z0-9_-]{1,64}$.");
  }

  const clientIp = getClientIp(request);
  const externalSystemId = await validateExternalAdmin(username, password, clientIp);
  if (externalSystemId) {
    if (requestedSystemId && requestedSystemId !== externalSystemId) return unauthorized();
    try {
      return await loginToTenant(request, externalSystemId, username, password, clientIp);
    } catch (error) {
      return registryError(error);
    }
  }

  if (!requestedSystemId) return systemIdRequired();
  try {
    return await loginToTenant(request, requestedSystemId, username, password, clientIp);
  } catch (error) {
    return registryError(error);
  }
}
