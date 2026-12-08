-- =====================================================================
-- Einmalige Bereinigung: Modbus-Fehlwert 0x8000 in raw.wp / raw.heizkreis -> NULL
--
-- Die SMO S40 liefert fuer Fuehler ohne gueltigen Messwert (z.B. waehrend
-- eines Neustarts / Firmware-Updates, 2026-12-08 09:28-09:31) den INT16-Wert
-- 0x8000 = -32768, skaliert -3276.8. Legitime Werte liegen nie unter -3276
-- (Gradminuten min. -3000), daher Schwelle "< -3276" ueber alle Spalten.
-- Nur das betroffene Feld wird NULL, der Rest der Zeile bleibt.
-- Vorher werden die betroffenen Zeilen nach backup.<tabelle>_fehlwert_8000
-- kopiert. Danach calc.wp_1m / calc.wp_1h fuer die betroffenen Tage neu.
-- Wiederholen ist harmlos (findet dann nichts mehr).
--
-- Aufruf:
--   docker exec -i timescaledb psql -U postgres -d home < ~/docker-stacks/timescaledb/sql/21_fehlwert_8000.sql
-- =====================================================================
\set ON_ERROR_STOP on
SET timezone = 'Europe/Vienna';
-- UPDATE auf komprimierten Chunks entpackt die betroffenen Batches. Ohne
-- Zeitfilter waeren das alle 6 Mio. Zeilen (Abbruch am Standardlimit 100000).
-- Deshalb unten je betroffenem Zeitpunkt ein UPDATE mit festem time-Wert, so
-- dass nur die passenden Batches entpackt werden; Limit dafuer aufheben.
SET timescaledb.max_tuples_decompressed_per_dml_transaction = 0;
CREATE SCHEMA IF NOT EXISTS backup;
CREATE TEMP TABLE tage (tabelle text, d timestamptz, zeilen bigint);

DO $$
DECLARE
  t text;
  cond text;
  sets text;
  ts timestamptz;
  n bigint := 0;
BEGIN
  FOREACH t IN ARRAY ARRAY['wp', 'heizkreis'] LOOP
    SELECT string_agg(format('%I < -3276', column_name), ' OR '),
           string_agg(format('%1$I = CASE WHEN %1$I < -3276 THEN NULL ELSE %1$I END', column_name), ', ')
      INTO cond, sets
      FROM information_schema.columns
     WHERE table_schema = 'raw' AND table_name = t
       AND data_type IN ('double precision', 'real', 'bigint', 'integer', 'smallint', 'numeric');

    EXECUTE format('CREATE TABLE IF NOT EXISTS backup.%I AS SELECT * FROM raw.%I WITH NO DATA',
                   t || '_fehlwert_8000', t);
    EXECUTE format('INSERT INTO backup.%I SELECT * FROM raw.%I w WHERE (%s) '
                   'AND NOT EXISTS (SELECT 1 FROM backup.%I b WHERE b.time = w.time)',
                   t || '_fehlwert_8000', t, cond, t || '_fehlwert_8000');
    EXECUTE format('INSERT INTO tage SELECT %L, date_trunc(''day'', time), count(*) '
                   'FROM raw.%I WHERE %s GROUP BY 2', t, t, cond);
    FOR ts IN EXECUTE format('SELECT DISTINCT time FROM raw.%I WHERE %s ORDER BY 1', t, cond) LOOP
      EXECUTE format('UPDATE raw.%I SET %s WHERE time = %L AND (%s)', t, sets, ts, cond);
      n := n + 1;
    END LOOP;
    RAISE NOTICE 'raw.%: % Zeitpunkte bereinigt', t, n;
    n := 0;
  END LOOP;
END $$;

\echo '--- bereinigte Zeilen je Tabelle und Tag'
SELECT tabelle, d::date AS tag, zeilen FROM tage ORDER BY 1, 2;

\echo '--- calc-Aggregate fuer die betroffenen Tage neu rechnen'
SELECT format('CALL refresh_continuous_aggregate(%L, %L, %L)', c, d, d + INTERVAL '1 day')
FROM (SELECT DISTINCT d FROM tage WHERE tabelle = 'wp') t,
     (VALUES (1, 'calc.wp_1m'), (2, 'calc.wp_1h')) v(o, c)
ORDER BY d, o
\gexec

\echo '--- Kontrolle: muss ueberall 0 sein'
SELECT count(*) AS rest_rohdaten FROM raw.wp
WHERE least(vorlauf_bt12, ruecklauf_bt3, aussenluft_bt28, heissgas_bt14, sauggas_bt17) < -3276;
SELECT count(*) AS rest_minuten FROM calc.wp_1m
WHERE least(vorlauf_bt12, ruecklauf_bt3, at_bt28) < -3276;
