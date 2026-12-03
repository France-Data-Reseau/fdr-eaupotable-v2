#!/usr/bin/env bash
set -euo pipefail

CERT_DIR="/var/lib/postgresql/tls"
CERT_FILE="${CERT_DIR}/server.crt"
KEY_FILE="${CERT_DIR}/server.key"

mkdir -p "${CERT_DIR}"
chown postgres:postgres "${CERT_DIR}"

if [[ ! -f "${CERT_FILE}" || ! -f "${KEY_FILE}" ]]; then
  if ! command -v openssl >/dev/null 2>&1; then
    echo "openssl is required to generate PostgreSQL TLS certificates." >&2
    exit 1
  fi

  echo "Generating self-signed TLS certificate for PostgreSQL..."
  openssl req -new -x509 -nodes \
    -days "${POSTGRES_TLS_DAYS:-3650}" \
    -subj "/CN=${POSTGRES_TLS_CN:-db}" \
    -keyout "${KEY_FILE}" \
    -out "${CERT_FILE}"

  chmod 600 "${KEY_FILE}"
  chmod 644 "${CERT_FILE}"
  chown postgres:postgres "${KEY_FILE}" "${CERT_FILE}"
fi

# Sur un volume neuf, l'entrypoint officiel exécute les scripts initdb dans l'ordre.
# Sur un volume existant, il les ignore : on rejoue uniquement le script 20
# pour préparer la table et le rôle FDR_SYNC sans reprovisionner le rôle de lecture seule.
# Le serveur temporaire de l'image utilise un socket local, sans écoute TCP,
# pour terminer cette préparation avant le démarrage normal.
source /usr/local/bin/docker-entrypoint.sh

if [[ "${1:-}" == postgres ]] && ! _pg_want_help "$@"; then
  docker_setup_env
  docker_create_db_directories
  if [[ "$(id -u)" == 0 ]]; then
    exec gosu postgres bash "${BASH_SOURCE[0]}" "$@"
  fi

  if [[ -n "${DATABASE_ALREADY_EXISTS}" ]]; then
    export PGPASSWORD="${PGPASSWORD:-${POSTGRES_PASSWORD}}"
    docker_temp_server_start "$@"
    trap docker_temp_server_stop EXIT
    bash /docker-entrypoint-initdb.d/20-create-acces-collectivite.sh
    docker_temp_server_stop
    trap - EXIT
    unset PGPASSWORD
  fi
fi

exec /usr/local/bin/docker-entrypoint.sh "$@"
