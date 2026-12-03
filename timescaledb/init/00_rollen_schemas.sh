#!/bin/bash
# Laeuft einmalig beim ersten Start des Containers (leeres Datenverzeichnis).
#
# Struktur:
#   Schema raw  - Rohdaten, Tabellen legt telegraf-haus selbst an (Owner: telegraf)
#   Schema calc - berechnete Werte / Continuous Aggregates (Owner: postgres)
#   Rolle telegraf - darf nur in raw schreiben
#   Rolle grafana  - liest raw + calc, schreibt nichts
set -euo pipefail

: "${TELEGRAF_DB_PASSWORD:?TELEGRAF_DB_PASSWORD fehlt}"
: "${GRAFANA_DB_PASSWORD:?GRAFANA_DB_PASSWORD fehlt}"

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
     -v tg_pw="$TELEGRAF_DB_PASSWORD" -v gf_pw="$GRAFANA_DB_PASSWORD" <<'EOSQL'
CREATE EXTENSION IF NOT EXISTS timescaledb;

CREATE ROLE telegraf LOGIN PASSWORD :'tg_pw';
CREATE ROLE grafana  LOGIN PASSWORD :'gf_pw';

-- Schema public bleibt auf PG17-Default (USAGE ja, CREATE nein): dort liegen
-- die TimescaleDB-Funktionen (time_bucket, create_hypertable), die beide Rollen brauchen.
GRANT CONNECT ON DATABASE home TO telegraf, grafana;

CREATE SCHEMA raw  AUTHORIZATION telegraf;
CREATE SCHEMA calc AUTHORIZATION postgres;

GRANT USAGE ON SCHEMA raw, calc TO grafana;
ALTER DEFAULT PRIVILEGES FOR ROLE telegraf IN SCHEMA raw  GRANT SELECT ON TABLES TO grafana;
ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA calc GRANT SELECT ON TABLES TO grafana;

-- Grafana-Abfragen begrenzen, damit ein fehlerhaftes Panel den Pi nicht blockiert
ALTER ROLE grafana SET statement_timeout = '60s';
EOSQL

echo "init: Rollen telegraf/grafana und Schemas raw/calc angelegt"
