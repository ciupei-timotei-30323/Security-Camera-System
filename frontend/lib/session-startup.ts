import { assertProductionBffConfig } from "./edge-router.ts";
import { getSessionSecret } from "./session-config.ts";

/** Fail-fast validation called from the Next.js instrumentation hook. */
export function assertSessionSecretConfigured(): void {
  getSessionSecret();
  if (process.env.NODE_ENV !== "production") return;
  assertProductionBffConfig();
}
