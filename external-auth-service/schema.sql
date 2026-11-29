-- Factory-issued camera-kit administrator accounts and tenant routing.
-- Runtime secrets are never stored as plaintext in Neon.
CREATE TABLE IF NOT EXISTS factory_kits (
    id                SERIAL PRIMARY KEY,
    system_id         TEXT UNIQUE NOT NULL,
    admin_username    TEXT UNIQUE NOT NULL,
    password_hash     TEXT NOT NULL,
    pi_api_key_hash   TEXT UNIQUE NOT NULL,
    is_active         BOOLEAN NOT NULL DEFAULT TRUE,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS tenant_endpoints (
    system_id                 TEXT PRIMARY KEY REFERENCES factory_kits(system_id) ON DELETE CASCADE,
    backend_url               TEXT NOT NULL,
    mediamtx_url              TEXT NOT NULL,
    mqtt_ws_url               TEXT NOT NULL,
    mqtt_credentials_ciphertext TEXT,
    is_active                 BOOLEAN NOT NULL DEFAULT TRUE,
    created_at                TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at                TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS tenant_endpoints_active_idx
    ON tenant_endpoints (system_id)
    WHERE is_active = TRUE;
