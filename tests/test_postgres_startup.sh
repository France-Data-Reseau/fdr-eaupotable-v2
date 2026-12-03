#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CONTAINER="fdr-postgres-startup-test-$$"

cleanup() {
  docker rm -fv "${CONTAINER}" >/dev/null
}
trap cleanup EXIT

docker run -d --name "${CONTAINER}" \
  -e POSTGRES_USER=postgres \
  -e POSTGRES_PASSWORD=test_admin \
  -e POSTGRES_DB=fdr_db \
  -e POSTGRES_READONLY_USER=fdr_readonly \
  -e POSTGRES_READONLY_PASSWORD=test_readonly \
  -e "POSTGRES_SYNC_PASSWORD=test_sync'password" \
  --mount "type=bind,src=${ROOT}/docker/postgres,dst=/docker/postgres,readonly" \
  --mount "type=bind,src=${ROOT}/docker/postgres/initdb,dst=/docker-entrypoint-initdb.d,readonly" \
  --mount "type=bind,src=${ROOT}/docker/postgres/postgresql.conf,dst=/etc/postgresql/postgresql.conf,readonly" \
  --mount "type=bind,src=${ROOT}/docker/postgres/pg_hba.conf,dst=/etc/postgresql/pg_hba.conf,readonly" \
  --entrypoint bash postgis/postgis:16-3.4 \
  /docker/postgres/prestart-postgres.sh \
  postgres -c config_file=/etc/postgresql/postgresql.conf >/dev/null

admin_sql() {
  docker exec -i -e PGPASSWORD=test_admin "${CONTAINER}" \
    psql -X -w -v ON_ERROR_STOP=1 -U postgres -d fdr_db "$@"
}

wait_ready() {
  local attempt
  for attempt in {1..90}; do
    if admin_sql -h 127.0.0.1 -c 'SELECT 1' >/dev/null 2>&1; then
      return
    fi
    if [[ "$(docker inspect -f '{{.State.Running}}' "${CONTAINER}")" != true ]]; then
      break
    fi
    sleep 1
  done
  docker logs "${CONTAINER}" >&2
  echo "PostgreSQL n'est pas prêt." >&2
  return 1
}

assert_sql() {
  local result
  result="$(admin_sql -Atc "$1")"
  if [[ "${result}" != t ]]; then
    echo "Vérification SQL échouée : $1 (résultat : ${result})" >&2
    return 1
  fi
}

wait_ready
assert_sql "SELECT bool_and(has_table_privilege('FDR_SYNC', 'public.acces_collectivite', privilege))
  FROM unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE']) AS privilege"
assert_sql "SELECT NOT has_schema_privilege('FDR_SYNC', 'public', 'CREATE')"
assert_sql "SELECT has_table_privilege('fdr_readonly', 'public.acces_collectivite', 'SELECT')
  AND NOT has_table_privilege('fdr_readonly', 'public.acces_collectivite', 'INSERT,UPDATE,DELETE')"
admin_sql -c 'CREATE TABLE public.autre_table (id integer)'
assert_sql "SELECT NOT has_table_privilege('FDR_SYNC', 'public.autre_table', 'SELECT,INSERT,UPDATE,DELETE')"

docker exec -i -e "PGPASSWORD=test_sync'password" "${CONTAINER}" \
  psql -X -w -v ON_ERROR_STOP=1 -h 127.0.0.1 -U FDR_SYNC -d fdr_db <<'SQL'
INSERT INTO public.acces_collectivite VALUES ('test@example.org', '123456789');
UPDATE public.acces_collectivite SET email = 'updated@example.org';
DELETE FROM public.acces_collectivite WHERE email = 'updated@example.org';
INSERT INTO public.acces_collectivite VALUES ('persist@example.org', '123456789');
SQL

admin_sql <<'SQL'
DO $$
BEGIN
  BEGIN
    INSERT INTO public.acces_collectivite VALUES ('invalid@example.org', '123');
    RAISE EXCEPTION 'SIREN invalide accepté';
  EXCEPTION WHEN check_violation THEN
    NULL;
  END;
  BEGIN
    INSERT INTO public.acces_collectivite VALUES ('persist@example.org', '123456789');
    RAISE EXCEPTION 'Doublon accepté';
  EXCEPTION WHEN unique_violation THEN
    NULL;
  END;
END;
$$;
REVOKE SELECT ON public.acces_collectivite FROM fdr_readonly;
REVOKE SELECT, INSERT, UPDATE, DELETE ON public.acces_collectivite FROM "FDR_SYNC";
SQL

docker restart "${CONTAINER}" >/dev/null
wait_ready
assert_sql "SELECT count(*) = 1 FROM public.acces_collectivite WHERE email = 'persist@example.org'"
assert_sql "SELECT bool_and(has_table_privilege('FDR_SYNC', 'public.acces_collectivite', privilege))
  FROM unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE']) AS privilege"
assert_sql "SELECT has_table_privilege('fdr_readonly', 'public.acces_collectivite', 'SELECT')"

admin_sql <<'SQL'
DROP TABLE public.acces_collectivite;
DROP OWNED BY "FDR_SYNC";
DROP ROLE "FDR_SYNC";
SQL
docker restart "${CONTAINER}" >/dev/null
wait_ready
assert_sql "SELECT to_regclass('public.acces_collectivite') IS NOT NULL
  AND has_table_privilege('fdr_readonly', 'public.acces_collectivite', 'SELECT')"
assert_sql "SELECT bool_and(has_table_privilege('FDR_SYNC', 'public.acces_collectivite', privilege))
  FROM unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE']) AS privilege"

if docker exec -e POSTGRES_SYNC_PASSWORD= "${CONTAINER}" \
  bash /docker-entrypoint-initdb.d/20-create-acces-collectivite.sh; then
  echo "Un mot de passe vide aurait dû bloquer la préparation." >&2
  exit 1
fi

echo "Tests de démarrage PostgreSQL réussis."
