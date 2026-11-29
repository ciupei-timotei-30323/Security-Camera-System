import { isValidSystemId } from "./edge-router.ts";

export interface TenantConfig {
  systemId: string;
  backendUrl: string;
  mediamtxUrl: string | null;
  mqttWsUrl: string | null;
  mqttUsername: string;
  mqttPassword: string;
}

export class TenantConfigNotFoundError extends Error {
  constructor(systemId: string) {
    super(`Camera system '${systemId}' is not registered.`);
    this.name = "TenantConfigNotFoundError";
  }
}

export class TenantConfigUnavailableError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "TenantConfigUnavailableError";
  }
}

const TENANT_CONFIG_TTL_MS = 60_000;
const MAX_CACHED_TENANTS = 500;
const cache = new Map<string, { expiresAt: number; config: TenantConfig }>();

function httpUrl(value: unknown, name: string, optional = false): string | null {
  if (optional && (value === null || value === "")) {
    return null;
  }
  if (typeof value !== "string") {
    throw new TenantConfigUnavailableError(`Tenant registry returned an invalid ${name}.`);
  }

  let url: URL;
  try {
    url = new URL(value);
  } catch {
    throw new TenantConfigUnavailableError(`Tenant registry returned an invalid ${name}.`);
  }
  if (url.protocol !== "http:" && url.protocol !== "https:") {
    throw new TenantConfigUnavailableError(`Tenant registry returned an invalid ${name}.`);
  }
  return value.replace(/\/+$/, "");
}

function websocketUrl(value: unknown): string | null {
  if (value === null || value === "") {
    return null;
  }
  if (typeof value !== "string") {
    throw new TenantConfigUnavailableError("Tenant registry returned an invalid MQTT URL.");
  }
  let url: URL;
  try {
    url = new URL(value);
  } catch {
    throw new TenantConfigUnavailableError("Tenant registry returned an invalid MQTT URL.");
  }
  if (url.protocol !== "ws:" && url.protocol !== "wss:") {
    throw new TenantConfigUnavailableError("Tenant registry returned an invalid MQTT URL.");
  }
  return value.replace(/\/+$/, "");
}

export async function getTenantConfig(
  systemId: string,
  options: {
    env?: Readonly<Record<string, string | undefined>>;
    fetchImpl?: typeof fetch;
    now?: number;
  } = {},
): Promise<TenantConfig> {
  if (!isValidSystemId(systemId)) {
    throw new TenantConfigNotFoundError(systemId);
  }

  const env = options.env ?? process.env;
  const now = options.now ?? Date.now();
  const cached = cache.get(systemId);
  if (cached && cached.expiresAt > now) {
    return cached.config;
  }

  const baseUrl = env.EXTERNAL_AUTH_URL?.trim().replace(/\/+$/, "");
  const readSecret = env.TENANT_CONFIG_READ_SECRET?.trim();
  if (!baseUrl || !readSecret) {
    throw new TenantConfigUnavailableError(
      "Tenant routing is not configured. Set EXTERNAL_AUTH_URL and TENANT_CONFIG_READ_SECRET.",
    );
  }

  let response: Response;
  try {
    response = await (options.fetchImpl ?? fetch)(
      `${baseUrl}/api/internal/tenants/${encodeURIComponent(systemId)}`,
      {
        headers: {
          Accept: "application/json",
          "X-Internal-Secret": readSecret,
        },
        cache: "no-store",
        signal: AbortSignal.timeout(5000),
      },
    );
  } catch {
    throw new TenantConfigUnavailableError("The tenant registry is unavailable.");
  }
  if (response.status === 404) {
    cache.delete(systemId);
    throw new TenantConfigNotFoundError(systemId);
  }
  if (!response.ok) {
    throw new TenantConfigUnavailableError(
      `The tenant registry returned HTTP ${response.status}.`,
    );
  }

  let body: Record<string, unknown>;
  try {
    const parsed: unknown = await response.json();
    if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
      throw new Error("invalid response");
    }
    body = parsed as Record<string, unknown>;
  } catch {
    throw new TenantConfigUnavailableError("The tenant registry returned invalid JSON.");
  }
  if (body.systemId !== systemId) {
    throw new TenantConfigUnavailableError("Tenant registry returned a mismatched system id.");
  }
  if (typeof body.mqttUsername !== "string" || typeof body.mqttPassword !== "string") {
    throw new TenantConfigUnavailableError("Tenant registry returned invalid MQTT credentials.");
  }

  const config: TenantConfig = {
    systemId,
    backendUrl: httpUrl(body.backendUrl, "backend URL")!,
    mediamtxUrl: httpUrl(body.mediamtxUrl, "MediaMTX URL", true),
    mqttWsUrl: websocketUrl(body.mqttWsUrl),
    mqttUsername: body.mqttUsername,
    mqttPassword: body.mqttPassword,
  };
  if (cache.size >= MAX_CACHED_TENANTS) {
    const oldest = cache.keys().next().value;
    if (oldest) cache.delete(oldest);
  }
  cache.set(systemId, { config, expiresAt: now + TENANT_CONFIG_TTL_MS });
  return config;
}

export function clearTenantConfigCache(): void {
  cache.clear();
}
