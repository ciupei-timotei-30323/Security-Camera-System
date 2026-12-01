/**
 * Private edge resolver + request hygiene helpers.
 *
 * The backend is never assumed to have a public URL: the BFF picks an upstream target strictly
 * from a verified `systemId` (taken from the sealed session cookie), using the tenant registry.
 *
 * This module is dependency-free (no `next/*`, no `react`) so it can be unit tested directly with
 * `node --test`.
 */

/** `systemId` values are opaque, short and URL-safe. Never derived from user input without this check. */
export const SYSTEM_ID_PATTERN = /^[a-zA-Z0-9_-]{1,64}$/;

/**
 * Request headers the BFF is willing to forward. Everything else — notably `Authorization`,
 * `X-Api-Key`, `X-Internal-Secret`, cookies and any client-supplied forwarding header — is dropped.
 */
export const FORWARDED_REQUEST_HEADERS = [
  "accept",
  "accept-language",
  "content-type",
  "range",
  "if-none-match",
  "if-modified-since",
] as const;

/**
 * Proxy headers are client-controlled on a direct connection. Only trust them when
 * <c>TRUST_PROXY_HEADERS</c> confirms that a trusted proxy overwrites them.
 */
const PROXY_CLIENT_IP_HEADERS = ["cf-connecting-ip", "x-real-ip"] as const;

/** Headers that must never reach an upstream backend even if a caller adds them later. */
export const STRIPPED_REQUEST_HEADERS = [
  "authorization",
  "cookie",
  "x-api-key",
  "x-internal-secret",
  "host",
  "connection",
  "content-length",
  "transfer-encoding",
  "x-forwarded-for",
  "x-forwarded-host",
  "x-forwarded-proto",
  "x-real-ip",
] as const;

const SAFE_METHODS = new Set(["GET", "HEAD", "OPTIONS"]);

export class UnknownSystemError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "UnknownSystemError";
  }
}

export class BackendNotConfiguredError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "BackendNotConfiguredError";
  }
}

export function isValidSystemId(value: unknown): value is string {
  return typeof value === "string" && SYSTEM_ID_PATTERN.test(value);
}

export function getConfiguredOrigins(): string[] {
  return (process.env.ALLOWED_ORIGINS ?? "")
    .split(",")
    .map((value) => value.trim().replace(/\/+$/, ""))
    .filter((value) => value.length > 0);
}

export function normalizeHost(value: string | null | undefined): string | null {
  if (!value) {
    return null;
  }

  const first = value.split(",")[0]?.trim();

  if (!first) {
    return null;
  }

  try {
    const url = new URL(`http://${first}`);
    if (
      url.username ||
      url.password ||
      url.pathname !== "/" ||
      url.search ||
      url.hash
    ) {
      return null;
    }
    return url.host.toLowerCase();
  } catch {
    return null;
  }
}

function forwardedHostFromHeader(value: string | null): string | null {
  const firstElement = value?.split(",", 1)[0];
  if (!firstElement) {
    return null;
  }

  const hostParameter = firstElement
    .split(";")
    .map((parameter) => parameter.trim())
    .find((parameter) => /^host=/i.test(parameter));
  if (!hostParameter) {
    return null;
  }

  let host = hostParameter.slice(hostParameter.indexOf("=") + 1).trim();
  if (host.startsWith('"') && host.endsWith('"')) {
    host = host.slice(1, -1);
  }
  if (!host || /["\\\s]/.test(host)) {
    return null;
  }
  return host;
}

function getTrustedForwardedHost(request: Request): string | null {
  if (!trustProxyHeaders()) {
    return null;
  }

  const rawForwardedHost = request.headers.get("x-forwarded-host")?.trim();
  const standardForwardedHost = forwardedHostFromHeader(request.headers.get("forwarded"));
  const candidates = [
    ...(rawForwardedHost ? [rawForwardedHost] : []),
    ...(standardForwardedHost ? [standardForwardedHost] : []),
  ];
  if (candidates.length === 0) {
    return null;
  }

  const normalized = candidates.map(normalizeHost);
  const first = normalized[0];
  if (!first || normalized.some((host) => host !== first)) {
    return null;
  }
  return first;
}

/**
 * CSRF / origin policy for state-changing requests. The browser must send an `Origin` that
 * matches the host it is talking to (or an explicitly allowlisted origin).
 */
export function isOriginAcceptable(input: {
  method: string;
  origin: string | null;
  host: string | null;
  forwardedHost: string | null;
  allowedOrigins?: string[];
}): boolean {
  const method = input.method.toUpperCase();

  if (SAFE_METHODS.has(method)) {
    return true;
  }

  const origin = input.origin?.trim();

  // No Origin, or the opaque "null" origin (file:, sandboxed iframe): reject.
  if (!origin || origin === "null") {
    return false;
  }

  let originUrl: URL;

  try {
    originUrl = new URL(origin);
  } catch {
    return false;
  }

  if (
    (originUrl.protocol !== "http:" && originUrl.protocol !== "https:") ||
    originUrl.username ||
    originUrl.password ||
    originUrl.pathname !== "/" ||
    originUrl.search ||
    originUrl.hash
  ) {
    return false;
  }

  const normalizedOrigin = `${originUrl.protocol}//${originUrl.host}`.toLowerCase();
  const allowed = (input.allowedOrigins ?? getConfiguredOrigins()).map((value) =>
    value.replace(/\/+$/, "").toLowerCase(),
  );

  if (allowed.includes(normalizedOrigin)) {
    return true;
  }

  const originHost = originUrl.host.toLowerCase();

  return originHost === normalizeHost(input.host) || originHost === normalizeHost(input.forwardedHost);
}

export function isRequestOriginAllowed(
  request: Request,
  allowedOrigins?: string[],
): boolean {
  return isOriginAcceptable({
    method: request.method,
    origin: request.headers.get("origin"),
    host: request.headers.get("host"),
    forwardedHost: getTrustedForwardedHost(request),
    allowedOrigins,
  });
}

export function getCloudflareAccessHeaders(
  env: Readonly<Record<string, string | undefined>> = process.env,
): Headers {
  const headers = new Headers();
  const accessClientId = env.CF_ACCESS_CLIENT_ID?.trim();
  const accessClientSecret = env.CF_ACCESS_CLIENT_SECRET?.trim();

  if (Boolean(accessClientId) !== Boolean(accessClientSecret)) {
    throw new BackendNotConfiguredError(
      "Cloudflare Access service-token credentials must be configured together.",
    );
  }
  if (accessClientId && accessClientSecret) {
    headers.set("CF-Access-Client-Id", accessClientId);
    headers.set("CF-Access-Client-Secret", accessClientSecret);
  } else if (env.NODE_ENV === "production") {
    throw new BackendNotConfiguredError(
      "Cloudflare Access service-token credentials are required in production.",
    );
  }
  return headers;
}

export function assertProductionBffConfig(
  env: Readonly<Record<string, string | undefined>> = process.env,
): void {
  const missing = ["INTERNAL_API_SECRET", "TENANT_CONFIG_READ_SECRET"].filter((name) => {
    const value = env[name]?.trim();
    return (
      !value ||
      Buffer.byteLength(value, "utf8") < 32 ||
      /^(change-me|replace-me|dev-only-)/i.test(value)
    );
  });
  const workerUrl = env.EXTERNAL_AUTH_URL?.trim() ?? "";
  let validWorkerUrl = false;
  try {
    const parsed = new URL(workerUrl);
    validWorkerUrl =
      parsed.protocol === "https:" &&
      parsed.hostname !== "localhost" &&
      !parsed.hostname.endsWith(".localhost") &&
      !parsed.hostname.endsWith(".example.workers.dev") &&
      parsed.pathname === "/";
  } catch {
    validWorkerUrl = false;
  }
  if (!validWorkerUrl) missing.push("EXTERNAL_AUTH_URL (deployed HTTPS Worker URL)");
  if (missing.length > 0) {
    throw new Error(`Production BFF configuration is incomplete: ${missing.join(", ")}.`);
  }
  getCloudflareAccessHeaders(env);
}

/**
 * Builds the upstream request headers: a strict allowlist plus the backend-issued JWT. Any
 * client-supplied `Authorization`, `X-Api-Key` or `X-Internal-Secret` is impossible to leak
 * through, because headers are copied one-by-one from {@link FORWARDED_REQUEST_HEADERS}.
 */
export function buildUpstreamHeaders(request: Request, edgeJwt: string): Headers {
  const headers = new Headers();

  for (const name of FORWARDED_REQUEST_HEADERS) {
    const value = request.headers.get(name);

    if (value) {
      headers.set(name, value);
    }
  }

  for (const name of STRIPPED_REQUEST_HEADERS) {
    headers.delete(name);
  }

  headers.set("Authorization", `Bearer ${edgeJwt}`);

  getCloudflareAccessHeaders().forEach((value, name) => headers.set(name, value));

  // The backend rate limits logins per client IP; without this every request would look like it
  // came from the dashboard container. Only forwarded when the deployment opts in, since these
  // headers are spoofable unless a trusted proxy (Cloudflare, Traefik, ...) overwrites them.
  const clientIp = getClientIp(request);

  if (clientIp) {
    headers.set("X-Forwarded-For", clientIp);
  }
  if (trustProxyHeaders()) {
    const forwardedProto = request.headers
      .get("x-forwarded-proto")
      ?.split(",", 1)[0]
      ?.trim()
      .toLowerCase();
    if (forwardedProto === "http" || forwardedProto === "https") {
      headers.set("X-Forwarded-Proto", forwardedProto);
    }
  }

  return headers;
}

/**
 * Best-effort client address, or `null` when no trusted proxy is configured. Returning `null`
 * (rather than a guess) keeps the default posture honest: an untrusted header must not be able to
 * influence the upstream rate-limit partition key.
 */
export function getClientIp(request: Request): string | null {
  if (!trustProxyHeaders()) {
    return null;
  }

  for (const name of PROXY_CLIENT_IP_HEADERS) {
    const value = request.headers.get(name)?.trim();

    if (value) {
      return value;
    }
  }

  // X-Forwarded-For is a list; the first entry is the original client for single-proxy setups.
  const forwardedFor = request.headers.get("x-forwarded-for");
  const firstHop = forwardedFor?.split(",", 1)[0]?.trim();

  return firstHop ? firstHop : null;
}

function trustProxyHeaders(): boolean {
  const flag = process.env.TRUST_PROXY_HEADERS?.trim().toLowerCase();

  return flag === "true" || flag === "1" || flag === "yes";
}
