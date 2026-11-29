import { readCookie } from "./cookies.ts";
import { isValidSystemId } from "./edge-router.ts";
import { getTenantConfig, TenantConfigNotFoundError, TenantConfigUnavailableError } from "./tenant-config.ts";
import { getSessionSecret, openSession, SESSION_COOKIE_NAME } from "./session-crypto.ts";
import type { BffSession } from "./session-crypto.ts";

export interface IceServer {
  urls: string | string[];
  username?: string;
  credential?: string;
}

export interface RealtimeTicket {
  systemId: string;
  webrtcWhepUrl: string;
  streamToken: string;
  mqttWsUrl: string;
  mqttUsername: string;
  mqttPassword: string;
  iceServers: IceServer[];
}

export class RealtimeNotConfiguredError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "RealtimeNotConfiguredError";
  }
}

export type RealtimeEnv = Readonly<Record<string, string | undefined>>;

const STUN_ICE_SERVER: IceServer = { urls: ["stun:stun.cloudflare.com:3478"] };

export function buildWhepUrl(publicUrl: string, systemId: string): string {
  if (!isValidSystemId(systemId)) {
    throw new RealtimeNotConfiguredError(`Invalid camera system id '${systemId}'.`);
  }
  return `${publicUrl.trim().replace(/\/+$/, "")}/${systemId}/whep`;
}

async function turnIceServers(
  env: RealtimeEnv,
  fetchImpl: typeof fetch,
): Promise<IceServer[]> {
  const keyId = env.CLOUDFLARE_TURN_KEY_ID?.trim();
  const apiToken = env.CLOUDFLARE_TURN_API_TOKEN?.trim();
  if (!keyId || !apiToken) return [];

  let response: Response;
  try {
    response = await fetchImpl(
      `https://rtc.live.cloudflare.com/v1/turn/keys/${encodeURIComponent(keyId)}/credentials/generate-ice-servers`,
      {
        method: "POST",
        headers: {
          Authorization: `Bearer ${apiToken}`,
          "Content-Type": "application/json",
        },
        body: JSON.stringify({ ttl: 3600 }),
        cache: "no-store",
        signal: AbortSignal.timeout(5000),
      },
    );
  } catch {
    throw new RealtimeNotConfiguredError("Could not obtain optional TURN credentials.");
  }
  if (!response.ok) {
    throw new RealtimeNotConfiguredError(
      `Cloudflare TURN credential generation failed (HTTP ${response.status}).`,
    );
  }

  const body = (await response.json()) as { iceServers?: unknown };
  if (!Array.isArray(body.iceServers)) {
    throw new RealtimeNotConfiguredError("Cloudflare TURN returned invalid ICE server data.");
  }
  return body.iceServers.filter((server): server is IceServer => {
    if (typeof server !== "object" || server === null) return false;
    const candidate = server as {
      urls?: unknown;
      username?: unknown;
      credential?: unknown;
    };
    const validUrls =
      typeof candidate.urls === "string" ||
      (Array.isArray(candidate.urls) &&
        candidate.urls.every((url: unknown) => typeof url === "string"));
    return (
      validUrls &&
      (candidate.username === undefined || typeof candidate.username === "string") &&
      (candidate.credential === undefined || typeof candidate.credential === "string")
    );
  });
}

export async function buildRealtimeTicket(
  session: BffSession,
  tenant: Awaited<ReturnType<typeof getTenantConfig>>,
  env: RealtimeEnv = process.env,
  fetchImpl: typeof fetch = fetch,
): Promise<RealtimeTicket> {
  if (!tenant.mediamtxUrl) {
    throw new RealtimeNotConfiguredError("MediaMTX is not configured for this camera system.");
  }
  const iceServers = [STUN_ICE_SERVER, ...(await turnIceServers(env, fetchImpl))];
  return {
    systemId: session.systemId,
    webrtcWhepUrl: buildWhepUrl(tenant.mediamtxUrl, session.systemId),
    streamToken: session.edgeJwt,
    mqttWsUrl: tenant.mqttWsUrl ?? "",
    mqttUsername: tenant.mqttWsUrl ? tenant.mqttUsername : "",
    mqttPassword: tenant.mqttWsUrl ? tenant.mqttPassword : "",
    iceServers,
  };
}

function jsonResponse(body: Record<string, unknown>, status: number): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: {
      "Content-Type": "application/problem+json",
      "Cache-Control": "no-store",
    },
  });
}

export async function handleRealtimeTicket(
  request: Request,
  env: RealtimeEnv = process.env,
  fetchImpl: typeof fetch = fetch,
): Promise<Response> {
  const sealed = readCookie(request.headers.get("cookie"), SESSION_COOKIE_NAME);
  let session: BffSession | null = null;
  if (sealed) {
    try {
      session = openSession(sealed, getSessionSecret());
    } catch {
      session = null;
    }
  }
  if (!session) {
    return jsonResponse({ title: "Unauthorized", status: 401, detail: "Please sign in to continue." }, 401);
  }

  try {
    const tenant = await getTenantConfig(session.systemId, { env, fetchImpl });
    const ticket = await buildRealtimeTicket(session, tenant, env, fetchImpl);
    return new Response(JSON.stringify(ticket), {
      status: 200,
      headers: { "Content-Type": "application/json", "Cache-Control": "no-store" },
    });
  } catch (error) {
    if (error instanceof TenantConfigNotFoundError) {
      return jsonResponse({ title: "Realtime unavailable", status: 503, detail: "This camera system is not registered." }, 503);
    }
    if (error instanceof TenantConfigUnavailableError || error instanceof RealtimeNotConfiguredError) {
      return jsonResponse({ title: "Realtime unavailable", status: 503, detail: error.message }, 503);
    }
    throw error;
  }
}
