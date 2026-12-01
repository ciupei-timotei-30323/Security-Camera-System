# Cloud external-auth Worker

Hono service that validates factory camera-kit administrator credentials and maintains the cloud
tenant registry in Neon PostgreSQL. Production runs on Cloudflare Workers:

- **Cloudflare Workers** via `src/index.ts` (production).
- **Node.js** via `src/node.ts` for local development and tests only.

Customer edge Compose deployments do not run this service and never receive Neon credentials.

`src/app.ts` contains all routes and reads Worker bindings from `c.env`, falling back to
`process.env` in Node. The Neon serverless driver sends SQL over HTTP `fetch`; passwords are hashed
with Web Crypto PBKDF2 so password operations stay within the Workers CPU budget.

## Endpoints

| Method | Route | Auth | Response |
|---|---|---|---|
| `GET` | `/health` | none | `200 { "status": "ok" }` |
| `POST` | `/api/internal/validate-admin` | `X-Internal-Secret` | `200` tenant identity, `401` bad credentials, `403` bad secret, `400` malformed body |
| `GET` | `/api/internal/tenants/:systemId` | `X-Internal-Secret` (`TENANT_CONFIG_READ_SECRET`) | `200` active endpoints and decrypted tenant MQTT credentials, `404` unknown/inactive tenant |
| `POST` | `/api/internal/provision/tenant` | `X-Internal-Secret` (`PROVISIONING_API_SECRET`) | `200` provisioned, `400` invalid values, `409` duplicate administrator/tenant conflict |

Successful validation response:

```json
{
  "systemId": "sys-001",
  "username": "cam_admin_1"
}
```

The response contains no Pi API key. The edge backend keeps its own raw Pi key in its local
`.env`; Neon stores only the uppercase SHA-256 digest.

The provisioning request includes the site ID, factory-admin username/password, Pi API key, public
API/MediaMTX/MQTT URLs and the site's MQTT username/password. The Worker hashes the admin password
with PBKDF2-HMAC-SHA-256 (12,000 iterations), hashes the Pi API key with SHA-256, encrypts the MQTT
credentials with AES-256-GCM, and upserts both `factory_kits` and `tenant_endpoints`. Neither
submitted password nor Pi key is returned or logged.

Keep the credentials separate:

- `INTERNAL_API_SECRET`: shared with the BFF and edge backend for admin validation only.
- `TENANT_CONFIG_READ_SECRET`: BFF-only read access to tenant routing/realtime configuration.
- `PROVISIONING_API_SECRET`: technician-only write access; never place it in a customer `.env`.
- `TENANT_CREDENTIALS_ENCRYPTION_KEY`: Worker-only 32-byte base64 key for MQTT credential
  encryption at rest.

## Local setup

```bash
cd external-auth-service
cp .env.example .env
# edit .env: DATABASE_URL and INTERNAL_API_SECRET
npm install
npm run seed
npm run dev
```

The local seed script applies `schema.sql` and the tenant migration, and inserts sample
`sys-001` / `sys-002` records for development only. These credentials must never be used in
production:

- `cam_admin_1` / `factory-pass-sys-001` / `dev-pi-key-sys-001`
- `cam_admin_2` / `factory-pass-sys-002` / `dev-pi-key-sys-002`

Override them with `SEED_CAM_ADMIN_1_PASSWORD`, `SEED_CAM_ADMIN_2_PASSWORD`,
`SEED_PI_API_KEY_SYS_001` and `SEED_PI_API_KEY_SYS_002` if needed.
Existing bcrypt password hashes are not evaluated by the Worker because bcrypt exceeds its CPU
limit; re-run local seeding for development accounts or provision the tenant again to replace an
existing hash. Login returns an explicit `503` reprovisioning response for such legacy hashes.

The root `compose.yaml` is the customer edge stack and does not include this service.
`DATABASE_URL` belongs only to the cloud Worker (or a developer's local Worker process).

## Manual Cloudflare Workers deployment

Do this only when you are ready; `wrangler.toml` intentionally contains no secrets.

Before deploying, apply `schema.sql` and then
`migrations/0002_tenant_endpoints_and_hashed_pi_keys.sql` to the same Neon database configured by
`DATABASE_URL` (for example, in the Neon SQL Editor). Worker deployment does not apply database
migrations. Do not run `npm run seed` against production; it upserts development sample accounts.

```bash
cd external-auth-service
npx wrangler login
npx wrangler secret put DATABASE_URL
npx wrangler secret put INTERNAL_API_SECRET
npx wrangler secret put TENANT_CONFIG_READ_SECRET
npx wrangler secret put PROVISIONING_API_SECRET
npx wrangler secret put TENANT_CREDENTIALS_ENCRYPTION_KEY
npx wrangler deploy
```

After deploying, set `EXTERNAL_AUTH_URL` and `INTERNAL_API_SECRET` on Vercel and the edge backend;
set `TENANT_CONFIG_READ_SECRET` on Vercel and the Worker; set `PROVISIONING_API_SECRET` only on
the technician machine and Worker. `TENANT_CREDENTIALS_ENCRYPTION_KEY` and Neon
`DATABASE_URL` belong only to the Worker. Never copy Cloudflare account API tokens, Neon
credentials, or `PROVISIONING_API_SECRET` to edge devices. The Worker does not need a
`nodejs_compat` flag.

Run `npm test`, `npm run typecheck`, and `npm run build` before deployment.
