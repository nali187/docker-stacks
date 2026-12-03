#!/usr/bin/env bash
# Prueft, ob telegraf-haus vollstaendig und im erwarteten Takt in TimescaleDB schreibt.
# Aufruf auf dem Pi:  bash ~/docker-stacks/timescaledb/verify.sh [minuten]   (Default 15)
# Gibt nur Lesezugriffe aus - aendert nichts.
set -uo pipefail

MIN="${1:-15}"
PSQL=(docker exec -i timescaledb psql -U postgres -d home -X -q -v ON_ERROR_STOP=1 -P pager=off)

echo "=== Container ==="
docker ps -a --filter name=^timescaledb$ --filter name=^telegraf-haus$ \
  --format 'table {{.Names}}\t{{.Image}}\t{{.Status}}'

echo
echo "=== telegraf-haus: Fehler/Warnungen der letzten ${MIN} min (max. 25) ==="
docker logs telegraf-haus --since "${MIN}m" 2>&1 | grep -E ' (E|W)! ' | tail -25 || true

echo
echo "=== Hypertables im Schema raw ==="
"${PSQL[@]}" -c "SELECT hypertable_name AS tabelle, num_chunks AS chunks
                 FROM timescaledb_information.hypertables
                 WHERE hypertable_schema = 'raw' ORDER BY 1;"

echo "=== Takt je Tabelle (letzte ${MIN} min) ==="
echo "    erwartet: ~10 s (Modbus/Shelly), 60 s (Zaehler, uvr1611); symo nachts leer"
echo "    zeilen_je_zeitpunkt: 1.00 (heizkreis: 2.00 wegen kreis 2+3) - mehr = Datensatz zerfaellt"
"${PSQL[@]}" <<SQL
SELECT string_agg(format(\$f\$
  SELECT %L AS tabelle,
         count(*)                                        AS zeitpunkte,
         round((SELECT count(*) FROM raw.%I
                WHERE time > now() - interval '${MIN} minutes')::numeric
               / nullif(count(*), 0), 2)                 AS zeilen_je_zeitpunkt,
         max(t)                                          AS letzter,
         round(percentile_cont(0.5) WITHIN GROUP (ORDER BY dt)::numeric, 1) AS median_s,
         round(max(dt)::numeric, 1)                      AS max_luecke_s
  FROM (SELECT t, extract(epoch FROM t - lag(t) OVER (ORDER BY t)) AS dt
        FROM (SELECT DISTINCT time AS t FROM raw.%I
              WHERE time > now() - interval '${MIN} minutes') x) y\$f\$,
  table_name, table_name, table_name), E'\nUNION ALL\n') || E'\nORDER BY 1'
FROM information_schema.tables
WHERE table_schema = 'raw' AND table_type = 'BASE TABLE'
\gexec
SQL

echo "=== Spalten: NULL-Anteil, Min, Max (letzte ${MIN} min) ==="
echo "    auffaellig: null_pct > 0, min = max ueber laengere Zeit, unplausible Groessenordnung"
"${PSQL[@]}" <<SQL
SELECT string_agg(format(\$f\$
  SELECT %L AS tabelle, %L AS spalte,
         round(100.0 * count(*) FILTER (WHERE %I IS NULL) / nullif(count(*), 0), 1) AS null_pct,
         round(min(%I)::numeric, 3) AS min,
         round(max(%I)::numeric, 3) AS max
  FROM raw.%I WHERE time > now() - interval '${MIN} minutes'\$f\$,
  table_name, column_name, column_name, column_name, column_name, table_name),
  E'\nUNION ALL\n') || E'\nORDER BY 1, 2'
FROM information_schema.columns
WHERE table_schema = 'raw'
  AND column_name <> 'time'
  AND data_type IN ('double precision', 'bigint', 'integer', 'numeric', 'real')
\gexec
SQL

echo "=== Spaltentypen, die NICHT double precision sind (sollte leer sein, ausser 'kreis') ==="
"${PSQL[@]}" -c "SELECT table_name AS tabelle, column_name AS spalte, data_type AS typ
                 FROM information_schema.columns
                 WHERE table_schema = 'raw' AND column_name <> 'time'
                   AND data_type <> 'double precision' ORDER BY 1, 2;"
