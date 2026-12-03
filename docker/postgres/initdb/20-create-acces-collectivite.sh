#!/usr/bin/env bash
set -euo pipefail

if [[ -z "${POSTGRES_SYNC_PASSWORD:-}" ]]; then
  echo "POSTGRES_SYNC_PASSWORD est obligatoire pour créer le rôle FDR_SYNC." >&2
  exit 1
fi

echo "Préparation de public.acces_collectivite et du rôle FDR_SYNC..."

PGPASSWORD="${PGPASSWORD:-${POSTGRES_PASSWORD}}" \
psql -X --no-password -v ON_ERROR_STOP=1 \
  --username "${POSTGRES_USER}" \
  --dbname "${POSTGRES_DB}" \
  -v sync_password="${POSTGRES_SYNC_PASSWORD}" \
  -v db_name="${POSTGRES_DB}" \
  -v ro_user="${POSTGRES_READONLY_USER:-}" <<'SQL'
BEGIN;

CREATE TABLE IF NOT EXISTS public.acces_collectivite (
    email TEXT NOT NULL,
    siren TEXT NOT NULL CHECK (siren ~ '^[0-9]{9}$'),
    PRIMARY KEY (email, siren)
);

SELECT format('CREATE ROLE %I LOGIN PASSWORD %L', 'FDR_SYNC', :'sync_password')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'FDR_SYNC')\gexec

ALTER ROLE "FDR_SYNC" WITH LOGIN PASSWORD :'sync_password';
SELECT format('GRANT CONNECT ON DATABASE %I TO %I', :'db_name', 'FDR_SYNC')\gexec
GRANT USAGE ON SCHEMA public TO "FDR_SYNC";
GRANT SELECT, INSERT, UPDATE, DELETE ON public.acces_collectivite TO "FDR_SYNC";

SELECT format('GRANT SELECT ON public.acces_collectivite TO %I', :'ro_user')
WHERE :'ro_user' <> ''\gexec

COMMIT;
SQL
