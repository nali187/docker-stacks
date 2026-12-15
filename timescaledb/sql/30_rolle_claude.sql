-- =====================================================================
-- Rolle claude_ro: Lesezugriff fuer Claude ueber die Grafana-API
-- (Datenquelle "TimescaleDB (Claude)" in der Grafana-Organisation "Claude").
--
-- Liest alles in calc und raw (seit 2026-12-15, vorher nur raw.wp). Schreibt nichts.
-- Idempotent, mehrfach ausfuehrbar. Das Passwort kommt aus dem Grafana-Container
-- (Portainer-Variable CLAUDE_DB_PASSWORD im Stack grafana) und wird nicht angezeigt:
--
--   cd ~/docker-stacks && git pull
--   docker exec -i timescaledb psql -U postgres -d home -v ON_ERROR_STOP=1 \
--     -v pw="$(docker exec grafana printenv CLAUDE_DB_PASSWORD)" \
--     < timescaledb/sql/30_rolle_claude.sql
--
-- Erwartete letzte Ausgabe: calc_wp_1h = t, raw_wp = t, raw_uvr1611 = t, insert_wp = f
-- Details: docs/claude-datenzugriff.md
-- =====================================================================

\set ON_ERROR_STOP on

-- Ohne Passwort abbrechen (z. B. wenn die Portainer-Variable fehlt)
SELECT (length(:'pw') < 16) AS pw_fehlt \gset
\if :pw_fehlt
  \echo 'ABBRUCH: CLAUDE_DB_PASSWORD fehlt im Grafana-Container oder ist kuerzer als 16 Zeichen.'
  \quit
\endif

SELECT 'CREATE ROLE claude_ro LOGIN'
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'claude_ro') \gexec

ALTER ROLE claude_ro LOGIN PASSWORD :'pw' CONNECTION LIMIT 3;

-- Schutz: jede Transaktion nur lesend, kurze Laufzeit, damit eine
-- ungeschickte Abfrage den Pi nicht blockiert
ALTER ROLE claude_ro SET default_transaction_read_only = on;
ALTER ROLE claude_ro SET statement_timeout = '30s';
ALTER ROLE claude_ro SET idle_in_transaction_session_timeout = '60s';

GRANT CONNECT ON DATABASE home TO claude_ro;
GRANT USAGE ON SCHEMA calc, raw TO claude_ro;

-- calc komplett (Continuous Aggregates + Views), auch kuenftige Objekte
GRANT SELECT ON ALL TABLES IN SCHEMA calc TO claude_ro;
ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA calc GRANT SELECT ON TABLES TO claude_ro;

-- raw komplett lesend, auch kuenftige Tabellen von telegraf-haus
-- (Entscheidung Paul 2026-12-15: Grenze auf raw.wp brachte keinen echten Schutz)
GRANT SELECT ON ALL TABLES IN SCHEMA raw TO claude_ro;
ALTER DEFAULT PRIVILEGES FOR ROLE telegraf IN SCHEMA raw GRANT SELECT ON TABLES TO claude_ro;

-- Pruefung
SELECT has_table_privilege('claude_ro', 'calc.wp_1h', 'SELECT')     AS calc_wp_1h,
       has_table_privilege('claude_ro', 'raw.wp', 'SELECT')         AS raw_wp,
       has_table_privilege('claude_ro', 'raw.uvr1611', 'SELECT')    AS raw_uvr1611,
       has_table_privilege('claude_ro', 'raw.wp', 'INSERT')         AS insert_wp;
