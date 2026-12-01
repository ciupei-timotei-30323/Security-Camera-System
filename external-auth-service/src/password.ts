const PASSWORD_HASH_ALGORITHM = "PBKDF2-SHA256";
const PASSWORD_HASH_ITERATIONS = 12_000;
const PASSWORD_HASH_LENGTH = 32;
const PASSWORD_SALT_LENGTH = 16;

export type PasswordVerification = "valid" | "invalid" | "reprovision";

function base64Url(bytes: Uint8Array): string {
  let binary = "";
  for (const byte of bytes) {
    binary += String.fromCharCode(byte);
  }
  return btoa(binary).replaceAll("+", "-").replaceAll("/", "_").replace(/=+$/, "");
}

function fromBase64Url(value: string): Uint8Array {
  const base64 = value.replaceAll("-", "+").replaceAll("_", "/");
  const binary = atob(base64.padEnd(Math.ceil(base64.length / 4) * 4, "="));
  return Uint8Array.from(binary, (character) => character.charCodeAt(0));
}

async function derivePasswordKey(password: string, salt: Uint8Array, iterations: number) {
  const saltBuffer = new ArrayBuffer(salt.byteLength);
  new Uint8Array(saltBuffer).set(salt);
  const key = await crypto.subtle.importKey(
    "raw",
    new TextEncoder().encode(password),
    "PBKDF2",
    false,
    ["deriveBits"],
  );
  const bits = await crypto.subtle.deriveBits(
    { name: "PBKDF2", hash: "SHA-256", salt: saltBuffer, iterations },
    key,
    PASSWORD_HASH_LENGTH * 8,
  );
  return new Uint8Array(bits);
}

export async function hashPassword(password: string): Promise<string> {
  const salt = crypto.getRandomValues(new Uint8Array(PASSWORD_SALT_LENGTH));
  const derived = await derivePasswordKey(password, salt, PASSWORD_HASH_ITERATIONS);
  return `${PASSWORD_HASH_ALGORITHM}$${PASSWORD_HASH_ITERATIONS}$${base64Url(salt)}$${base64Url(derived)}`;
}

export async function verifyPassword(
  password: string,
  storedHash: string,
): Promise<PasswordVerification> {
  if (/^\$2/.test(storedHash)) {
    return "reprovision";
  }

  const [algorithm, iterationText, encodedSalt, encodedHash, ...extra] = storedHash.split("$");
  const iterations = Number(iterationText);
  if (
    algorithm !== PASSWORD_HASH_ALGORITHM ||
    !/^[1-9]\d{0,5}$/.test(iterationText ?? "") ||
    iterations < 1_000 ||
    iterations > 15_000 ||
    !encodedSalt ||
    !encodedHash ||
    extra.length > 0
  ) {
    return "invalid";
  }

  let salt: Uint8Array;
  let expected: Uint8Array;
  try {
    salt = fromBase64Url(encodedSalt);
    expected = fromBase64Url(encodedHash);
  } catch {
    return "invalid";
  }
  if (salt.byteLength !== PASSWORD_SALT_LENGTH || expected.byteLength !== PASSWORD_HASH_LENGTH) {
    return "invalid";
  }

  const actual = await derivePasswordKey(password, salt, iterations);
  let difference = 0;
  for (let index = 0; index < expected.length; index += 1) {
    difference |= expected[index]! ^ actual[index]!;
  }
  return difference === 0 ? "valid" : "invalid";
}
