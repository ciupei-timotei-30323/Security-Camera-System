/** AES-256 needs 32 bytes; shorter secrets are rejected outright. */
export const MIN_SESSION_SECRET_BYTES = 32;

export class SessionSecretError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "SessionSecretError";
  }
}

/**
 * Reads and validates `BFF_SESSION_SECRET`. Throws a hard error when it is missing, weak, or a
 * development/sample value.
 */
export function getSessionSecret(): string {
  const secret = process.env.BFF_SESSION_SECRET?.trim();

  if (!secret) {
    throw new SessionSecretError(
      "BFF_SESSION_SECRET is not configured. Set it to a random value of at least 32 bytes.",
    );
  }

  if (Buffer.byteLength(secret, "utf8") < MIN_SESSION_SECRET_BYTES) {
    throw new SessionSecretError(
      `BFF_SESSION_SECRET must be at least ${MIN_SESSION_SECRET_BYTES} bytes long.`,
    );
  }
  if (/^(change-me|replace-me|dev-only-)/i.test(secret)) {
    throw new SessionSecretError("BFF_SESSION_SECRET must not be a development/sample value.");
  }

  return secret;
}
