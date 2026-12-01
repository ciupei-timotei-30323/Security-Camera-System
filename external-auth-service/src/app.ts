import { neon } from "@neondatabase/serverless";
import { Hono } from "hono";
import type { Context } from "hono";
import { hashPassword, verifyPassword } from "./password.ts";

export type ExternalAuthEnv = {
  DATABASE_URL?: string;
  INTERNAL_API_SECRET?: string;
  TENANT_CONFIG_READ_SECRET?: string;
  PROVISIONING_API_SECRET?: string;
  TENANT_CREDENTIALS_ENCRYPTION_KEY?: string;
};

type FactoryKitRow = {
  system_id: string;
  admin_username: string;
  password_hash: string;
};

type TenantRow = {
  system_id: string;
  backend_url: string;
  mediamtx_url: string;
  mqtt_ws_url: string;
  mqtt_credentials_ciphertext: string | null;
};

type ProvisionTenant = {
  systemId: string;
  adminUsername: string;
  passwordHash: string;
  piApiKeyHash: string;
  backendUrl: string;
  mediamtxUrl: string;
  mqttWsUrl: string;
  mqttCredentialsCiphertext: string;
};

interface TenantStore {
  findFactoryKit(username: string): Promise<FactoryKitRow | null>;
  findTenant(systemId: string): Promise<TenantRow | null>;
  upsertTenant(tenant: ProvisionTenant): Promise<void>;
}

type Dependencies = {
  storeFor?: (databaseUrl: string) => TenantStore;
};

const SYSTEM_ID_PATTERN = /^[A-Za-z0-9_-]{1,64}$/;
const MAX_BODY_BYTES = 16 * 1024;
const SECRET_BINDINGS = [
  "DATABASE_URL",
  "INTERNAL_API_SECRET",
  "TENANT_CONFIG_READ_SECRET",
  "PROVISIONING_API_SECRET",
  "TENANT_CREDENTIALS_ENCRYPTION_KEY",
] as const satisfies readonly (keyof ExternalAuthEnv)[];
const app = new Hono<{ Bindings: ExternalAuthEnv }>();

/**
 * Cloudflare Workers expose secrets on c.env; the local Node adapter usually does not.
 * Fall back to process.env only in Node, and never import a Node-only module here.
 */
function readEnv(
  c: Context<{ Bindings: ExternalAuthEnv }>,
  key: keyof ExternalAuthEnv,
): string | undefined {
  const bindingValue = c.env?.[key];
  if (typeof bindingValue === "string" && bindingValue.length > 0) {
    return bindingValue;
  }

  if (typeof process !== "undefined") {
    const processValue = process.env[key];
    if (processValue && processValue.length > 0) {
      return processValue;
    }
  }

  return undefined;
}

function errorDetails(
  c: Context<{ Bindings: ExternalAuthEnv }>,
  error: unknown,
  additionalSecrets: readonly unknown[] = [],
): { name: string; message: string; stack: string | undefined } | string {
  const secrets = [
    ...SECRET_BINDINGS.map((key) => readEnv(c, key)),
    ...additionalSecrets.filter((value): value is string => typeof value === "string"),
  ].filter((value): value is string => Boolean(value));
  const redact = (value: string) => {
    let safeValue = value.replace(/postgres(?:ql)?:\/\/[^\s"'<>]+/gi, "[REDACTED_DATABASE_URL]");
    for (const secret of secrets) {
      safeValue = safeValue.replaceAll(secret, "[REDACTED]");
    }
    return safeValue;
  };

  if (error instanceof Error) {
    return {
      name: redact(error.name),
      message: redact(error.message),
      stack: error.stack ? redact(error.stack) : undefined,
    };
  }
  return redact(String(error));
}

/** Constant-time comparison; missing expected configuration never authorizes a request. */
function secretsMatch(provided: string | undefined, expected: string | undefined): boolean {
  if (!expected || !provided) {
    return false;
  }

  const encoder = new TextEncoder();
  const providedBytes = encoder.encode(provided);
  const expectedBytes = encoder.encode(expected);
  const length = Math.max(providedBytes.length, expectedBytes.length);

  let difference = providedBytes.length ^ expectedBytes.length;
  for (let index = 0; index < length; index += 1) {
    difference |= (providedBytes[index] ?? 0) ^ (expectedBytes[index] ?? 0);
  }

  return difference === 0;
}

async function readJsonBody<T>(request: Request): Promise<T> {
  const reader = request.body?.getReader();
  if (!reader) {
    throw new SyntaxError("Missing request body.");
  }

  const chunks: Uint8Array[] = [];
  let size = 0;
  while (true) {
    const { done, value } = await reader.read();
    if (done) {
      break;
    }
    size += value.byteLength;
    if (size > MAX_BODY_BYTES) {
      await reader.cancel();
      throw new RangeError("Request body is too large.");
    }
    chunks.push(value);
  }

  const body = new Uint8Array(size);
  let offset = 0;
  for (const chunk of chunks) {
    body.set(chunk, offset);
    offset += chunk.byteLength;
  }

  return JSON.parse(new TextDecoder().decode(body)) as T;
}

function createNeonStore(databaseUrl: string): TenantStore {
  const sql = neon(databaseUrl);

  return {
    async findFactoryKit(username) {
      const rows = (await sql`
        SELECT system_id, admin_username, password_hash
        FROM factory_kits
        WHERE admin_username = ${username}
          AND is_active = TRUE
        LIMIT 1
      `) as FactoryKitRow[];
      return rows[0] ?? null;
    },
    async findTenant(systemId) {
      const rows = (await sql`
        SELECT e.system_id, e.backend_url, e.mediamtx_url, e.mqtt_ws_url,
               e.mqtt_credentials_ciphertext
        FROM tenant_endpoints e
        INNER JOIN factory_kits k ON k.system_id = e.system_id
        WHERE e.system_id = ${systemId}
          AND e.is_active = TRUE
          AND k.is_active = TRUE
        LIMIT 1
      `) as TenantRow[];
      return rows[0] ?? null;
    },
    async upsertTenant(tenant) {
      await sql`
        WITH kit AS (
          INSERT INTO factory_kits
            (system_id, admin_username, password_hash, pi_api_key_hash, is_active)
          VALUES
            (${tenant.systemId}, ${tenant.adminUsername}, ${tenant.passwordHash},
             ${tenant.piApiKeyHash}, TRUE)
          ON CONFLICT (system_id) DO UPDATE SET
            admin_username = EXCLUDED.admin_username,
            password_hash = EXCLUDED.password_hash,
            pi_api_key_hash = EXCLUDED.pi_api_key_hash,
            is_active = TRUE
          RETURNING system_id
        )
        INSERT INTO tenant_endpoints
          (system_id, backend_url, mediamtx_url, mqtt_ws_url,
           mqtt_credentials_ciphertext, is_active, updated_at)
        SELECT system_id, ${tenant.backendUrl}, ${tenant.mediamtxUrl}, ${tenant.mqttWsUrl},
               ${tenant.mqttCredentialsCiphertext}, TRUE, NOW()
        FROM kit
        ON CONFLICT (system_id) DO UPDATE SET
          backend_url = EXCLUDED.backend_url,
          mediamtx_url = EXCLUDED.mediamtx_url,
          mqtt_ws_url = EXCLUDED.mqtt_ws_url,
          mqtt_credentials_ciphertext = EXCLUDED.mqtt_credentials_ciphertext,
          is_active = TRUE,
          updated_at = NOW()
      `;
    },
  };
}

function getStore(
  c: Context<{ Bindings: ExternalAuthEnv }>,
  dependencies: Dependencies,
): TenantStore | null {
  const databaseUrl = readEnv(c, "DATABASE_URL");
  if (!databaseUrl) {
    return null;
  }
  return (dependencies.storeFor ?? createNeonStore)(databaseUrl);
}

async function authorizeInternal(
  c: Context<{ Bindings: ExternalAuthEnv }>,
  envName: keyof ExternalAuthEnv,
): Promise<Response | null> {
  const expected = readEnv(c, envName);
  if (!expected) {
    return c.json({ error: "Internal authentication is not configured" }, 503);
  }
  if (!secretsMatch(c.req.header("X-Internal-Secret"), expected)) {
    return c.json({ error: "Forbidden" }, 403);
  }
  return null;
}

function isValidSystemId(value: unknown): value is string {
  return typeof value === "string" && SYSTEM_ID_PATTERN.test(value);
}

function normalizePublicUrl(
  value: unknown,
  protocol: "https:" | "wss:",
  systemId: string,
  hostSuffix: "api" | "cam" | "mqtt",
): string | null {
  if (typeof value !== "string" || value.length > 512) {
    return null;
  }
  try {
    const url = new URL(value);
    if (
      url.protocol !== protocol ||
      url.username ||
      url.password ||
      url.search ||
      url.hash ||
      !url.hostname.toLowerCase().startsWith(`${systemId.toLowerCase()}-${hostSuffix}.`)
    ) {
      return null;
    }
    return url.toString().replace(/\/+$/, "");
  } catch {
    return null;
  }
}

function base64(bytes: Uint8Array): string {
  let binary = "";
  for (const byte of bytes) {
    binary += String.fromCharCode(byte);
  }
  return btoa(binary);
}

function fromBase64(value: string): Uint8Array {
  const binary = atob(value);
  return Uint8Array.from(binary, (char) => char.charCodeAt(0));
}

function toArrayBuffer(bytes: Uint8Array): ArrayBuffer {
  const buffer = new ArrayBuffer(bytes.byteLength);
  new Uint8Array(buffer).set(bytes);
  return buffer;
}

async function encryptionKey(c: Context<{ Bindings: ExternalAuthEnv }>): Promise<CryptoKey> {
  const raw = readEnv(c, "TENANT_CREDENTIALS_ENCRYPTION_KEY");
  if (!raw) {
    throw new Error("Tenant credential encryption is not configured.");
  }
  const bytes = fromBase64(raw);
  if (bytes.byteLength !== 32) {
    throw new Error("Tenant credential encryption key must decode to 32 bytes.");
  }
  return crypto.subtle.importKey("raw", toArrayBuffer(bytes), "AES-GCM", false, ["encrypt", "decrypt"]);
}

async function encryptMqttCredentials(
  c: Context<{ Bindings: ExternalAuthEnv }>,
  username: string,
  password: string,
): Promise<string> {
  const iv = crypto.getRandomValues(new Uint8Array(12));
  const plaintext = new TextEncoder().encode(JSON.stringify({ username, password }));
  const ciphertext = await crypto.subtle.encrypt(
    { name: "AES-GCM", iv },
    await encryptionKey(c),
    plaintext,
  );
  return `v1.${base64(iv)}.${base64(new Uint8Array(ciphertext))}`;
}

async function decryptMqttCredentials(
  c: Context<{ Bindings: ExternalAuthEnv }>,
  ciphertext: string | null,
): Promise<{ mqttUsername: string; mqttPassword: string }> {
  if (!ciphertext) {
    return { mqttUsername: "", mqttPassword: "" };
  }
  const [version, encodedIv, encodedCiphertext] = ciphertext.split(".");
  if (version !== "v1" || !encodedIv || !encodedCiphertext) {
    throw new Error("Tenant MQTT credentials have an unsupported format.");
  }
  const plaintext = await crypto.subtle.decrypt(
    { name: "AES-GCM", iv: toArrayBuffer(fromBase64(encodedIv)) },
    await encryptionKey(c),
    toArrayBuffer(fromBase64(encodedCiphertext)),
  );
  const credentials = JSON.parse(new TextDecoder().decode(plaintext)) as {
    username?: unknown;
    password?: unknown;
  };
  if (typeof credentials.username !== "string" || typeof credentials.password !== "string") {
    throw new Error("Tenant MQTT credentials are malformed.");
  }
  return { mqttUsername: credentials.username, mqttPassword: credentials.password };
}

async function hashPiApiKey(apiKey: string): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(apiKey));
  return Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, "0"))
    .join("")
    .toUpperCase();
}

function hasUniqueViolation(error: unknown): boolean {
  return (
    typeof error === "object" &&
    error !== null &&
    "code" in error &&
    (error as { code?: unknown }).code === "23505"
  );
}

function isProvisionTenant(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function createApp(dependencies: Dependencies = {}) {
  const service = new Hono<{ Bindings: ExternalAuthEnv }>();

  service.get("/health", (c) => c.json({ status: "ok" }));

  service.post("/api/internal/validate-admin", async (c) => {
    const denied = await authorizeInternal(c, "INTERNAL_API_SECRET");
    if (denied) {
      return denied;
    }

    let body: { username?: unknown; password?: unknown };
    try {
      body = await readJsonBody(c.req.raw);
    } catch (error) {
      return c.json(
        { error: error instanceof RangeError ? "Request body is too large" : "Invalid JSON body" },
        error instanceof RangeError ? 413 : 400,
      );
    }

    if (
      typeof body.username !== "string" ||
      typeof body.password !== "string" ||
      body.username.trim().length === 0 ||
      body.password.length === 0 ||
      body.username.length > 128 ||
      body.password.length > 1024
    ) {
      return c.json({ error: "username and password are required" }, 400);
    }

    const store = getStore(c, dependencies);
    if (!store) {
      console.error("DATABASE_URL is not configured.");
      return c.json({ error: "Authentication service is not configured" }, 503);
    }

    try {
      const kit = await store.findFactoryKit(body.username.trim());
      if (!kit) {
        return c.json({ error: "Invalid factory admin credentials" }, 401);
      }
      const passwordVerification = await verifyPassword(body.password, kit.password_hash);
      if (passwordVerification === "reprovision") {
        return c.json({ error: "Factory admin credentials must be reprovisioned" }, 503);
      }
      if (passwordVerification !== "valid") {
        return c.json({ error: "Invalid factory admin credentials" }, 401);
      }
      return c.json({ systemId: kit.system_id, username: kit.admin_username });
    } catch (error) {
      console.error("Factory admin validation failed.", errorDetails(c, error, [body.password]));
      return c.json({ error: "Authentication service unavailable" }, 503);
    }
  });

  service.get("/api/internal/tenants/:systemId", async (c) => {
    const denied = await authorizeInternal(c, "TENANT_CONFIG_READ_SECRET");
    if (denied) {
      return denied;
    }

    const systemId = c.req.param("systemId");
    if (!isValidSystemId(systemId)) {
      return c.json({ error: "Invalid system id" }, 400);
    }

    const store = getStore(c, dependencies);
    if (!store) {
      return c.json({ error: "Tenant registry is not configured" }, 503);
    }

    try {
      const tenant = await store.findTenant(systemId);
      if (!tenant) {
        return c.json({ error: "Tenant not found" }, 404);
      }
      const credentials = await decryptMqttCredentials(c, tenant.mqtt_credentials_ciphertext);
      c.header("Cache-Control", "no-store");
      return c.json({
        systemId: tenant.system_id,
        backendUrl: tenant.backend_url,
        mediamtxUrl: tenant.mediamtx_url,
        mqttWsUrl: tenant.mqtt_ws_url,
        ...credentials,
      });
    } catch (error) {
      console.error("Tenant configuration lookup failed.", errorDetails(c, error));
      return c.json({ error: "Tenant registry unavailable" }, 503);
    }
  });

  service.post("/api/internal/provision/tenant", async (c) => {
    const denied = await authorizeInternal(c, "PROVISIONING_API_SECRET");
    if (denied) {
      return denied;
    }

    let body: unknown;
    try {
      body = await readJsonBody(c.req.raw);
    } catch (error) {
      return c.json(
        { error: error instanceof RangeError ? "Request body is too large" : "Invalid JSON body" },
        error instanceof RangeError ? 413 : 400,
      );
    }
    if (!isProvisionTenant(body)) {
      return c.json({ error: "A JSON object is required" }, 400);
    }

    const systemId = body.systemId;
    const adminUsername = typeof body.adminUsername === "string" ? body.adminUsername.trim() : "";
    const adminPassword = body.adminPassword;
    const piApiKey = body.piApiKey;
    const backendUrl = normalizePublicUrl(body.backendUrl, "https:", String(systemId), "api");
    const mediamtxUrl = normalizePublicUrl(body.mediamtxUrl, "https:", String(systemId), "cam");
    const mqttWsUrl = normalizePublicUrl(body.mqttWsUrl, "wss:", String(systemId), "mqtt");
    const mqttUsername = body.mqttUsername;
    const mqttPassword = body.mqttPassword;

    if (
      !isValidSystemId(systemId) ||
      !adminUsername ||
      adminUsername.length > 128 ||
      typeof adminPassword !== "string" ||
      adminPassword.length < 12 ||
      adminPassword.length > 1024 ||
      typeof piApiKey !== "string" ||
      piApiKey.length < 16 ||
      piApiKey.length > 512 ||
      !backendUrl ||
      !mediamtxUrl ||
      !mqttWsUrl ||
      typeof mqttUsername !== "string" ||
      mqttUsername.length < 1 ||
      mqttUsername.length > 128 ||
      typeof mqttPassword !== "string" ||
      mqttPassword.length < 16 ||
      mqttPassword.length > 512
    ) {
      return c.json({ error: "Provisioning fields are invalid" }, 400);
    }

    const store = getStore(c, dependencies);
    if (!store) {
      return c.json({ error: "Tenant registry is not configured" }, 503);
    }

    try {
      const [passwordHash, piApiKeyHash, mqttCredentialsCiphertext] = await Promise.all([
        hashPassword(adminPassword),
        hashPiApiKey(piApiKey),
        encryptMqttCredentials(c, mqttUsername, mqttPassword),
      ]);
      await store.upsertTenant({
        systemId,
        adminUsername,
        passwordHash,
        piApiKeyHash,
        backendUrl,
        mediamtxUrl,
        mqttWsUrl,
        mqttCredentialsCiphertext,
      });
      c.header("Cache-Control", "no-store");
      return c.json({ systemId, status: "provisioned" }, 200);
    } catch (error) {
      if (hasUniqueViolation(error)) {
        return c.json({ error: "Tenant or administrator conflicts with an existing record" }, 409);
      }
      console.error(
        "Tenant provisioning failed.",
        errorDetails(c, error, [adminPassword, piApiKey, mqttUsername, mqttPassword]),
      );
      return c.json({ error: "Tenant provisioning failed" }, 503);
    }
  });

  service.notFound((c) => c.json({ error: "Not found" }, 404));
  return service;
}

const service = createApp();
export { service as app, createApp };
export default service;
