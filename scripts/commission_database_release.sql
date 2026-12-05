-- One-time DBA provisioning after approval. Invoke psql -X -v ON_ERROR_STOP=1
-- with -v migrator=... -v writer=... while connected to the intended database.
-- Refuse reuse of an existing namespace. No application data is touched.
BEGIN;
CREATE SCHEMA neoapps_release AUTHORIZATION :"migrator";
SET LOCAL ROLE :"migrator";
REVOKE ALL ON SCHEMA neoapps_release FROM PUBLIC;
CREATE TABLE neoapps_release.receipts (
    sequence bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    sha text UNIQUE NOT NULL CHECK (sha ~ '^[0-9a-f]{40}$'),
    digest text NOT NULL CHECK (digest ~ '^[0-9a-f]{64}$'),
    migrated boolean NOT NULL,
    committed_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
REVOKE ALL ON TABLE neoapps_release.receipts FROM PUBLIC, :"writer";
GRANT USAGE ON SCHEMA neoapps_release TO :"writer";
GRANT SELECT ON TABLE neoapps_release.receipts TO :"writer";
COMMIT;
