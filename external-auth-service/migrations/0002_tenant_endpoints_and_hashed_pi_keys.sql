CREATE EXTENSION IF NOT EXISTS pgcrypto;

ALTER TABLE factory_kits
    ADD COLUMN IF NOT EXISTS pi_api_key_hash TEXT;

DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = 'factory_kits'
          AND column_name = 'pi_api_key'
    ) THEN
        EXECUTE '
            UPDATE factory_kits
            SET pi_api_key_hash = upper(encode(digest(pi_api_key, ''sha256''), ''hex''))
            WHERE pi_api_key_hash IS NULL
        ';
        ALTER TABLE factory_kits DROP COLUMN pi_api_key;
    END IF;
END
$$;

ALTER TABLE factory_kits
    ALTER COLUMN pi_api_key_hash SET NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS factory_kits_pi_api_key_hash_key
    ON factory_kits (pi_api_key_hash);

CREATE TABLE IF NOT EXISTS tenant_endpoints (
    system_id                   TEXT PRIMARY KEY REFERENCES factory_kits(system_id) ON DELETE CASCADE,
    backend_url                 TEXT NOT NULL,
    mediamtx_url                TEXT NOT NULL,
    mqtt_ws_url                 TEXT NOT NULL,
    mqtt_credentials_ciphertext TEXT,
    is_active                   BOOLEAN NOT NULL DEFAULT TRUE,
    created_at                  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at                  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS tenant_endpoints_active_idx
    ON tenant_endpoints (system_id)
    WHERE is_active = TRUE;
