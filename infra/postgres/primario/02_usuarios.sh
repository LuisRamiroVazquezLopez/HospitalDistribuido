#!/usr/bin/env bash
# Se ejecuta una sola vez, al inicializar el primario (después de 01_esquema.sql).
# Crea el usuario de replicación, el usuario de la API y el slot del standby,
# y permite conexiones de replicación por red en pg_hba.conf.
set -euo pipefail

psql -v ON_ERROR_STOP=1 \
     --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
     -v repl_user="$POSTGRES_REPL_USER" -v repl_pass="$POSTGRES_REPL_PASSWORD" \
     -v app_user="$POSTGRES_APP_USER"   -v app_pass="$POSTGRES_APP_PASSWORD" <<'SQL'
-- Usuario de replicación: solo puede leer el WAL, no ve tablas
CREATE ROLE :"repl_user" WITH LOGIN REPLICATION PASSWORD :'repl_pass';

-- Usuario de la API: lee y escribe datos, no puede cambiar el esquema
CREATE ROLE :"app_user" WITH LOGIN PASSWORD :'app_pass';
GRANT CONNECT ON DATABASE hospital TO :"app_user";
GRANT USAGE ON SCHEMA public TO :"app_user";
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO :"app_user";

-- Slot de replicación: el primario guarda el WAL hasta que el standby lo confirme
SELECT pg_create_physical_replication_slot('standby_pc3');
SQL

# Por defecto solo se permite replicación desde localhost; se abre a la red solo para repl
echo "host replication ${POSTGRES_REPL_USER} all scram-sha-256" >> "$PGDATA/pg_hba.conf"