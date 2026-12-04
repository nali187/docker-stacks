-- =====================================================================
-- Einmalige Bereinigung: unmoegliche Aussentemperaturen in raw.wp -> NULL
--
-- Grenzen wie im telegraf-haus-Prozessor 91_processor_plausibilitaet.conf
-- (-40 .. +50 degC). Betroffen ist nur das einzelne Feld, der Rest der Zeile
-- bleibt. Danach werden die calc-Aggregate fuer die betroffenen Tage neu
-- gerechnet. Wiederholen ist harmlos (findet dann nichts mehr).
--
-- Aufruf:
--   docker exec -i timescaledb psql -U postgres -d home < ~/docker-stacks/timescaledb/sql/20_plausibilitaet_at.sql
-- =====================================================================
\set ON_ERROR_STOP on

CREATE TEMP TABLE ausreisser AS
SELECT time, aussentemp_bt1, aussenluft_bt28
FROM raw.wp
WHERE aussentemp_bt1 NOT BETWEEN -40 AND 50
   OR aussenluft_bt28 NOT BETWEEN -40 AND 50;

\echo '--- gefundene Ausreisser (max. 20 gezeigt)'
SELECT count(*) AS anzahl, min(time) AS erster, max(time) AS letzter FROM ausreisser;
SELECT time, aussentemp_bt1, aussenluft_bt28 FROM ausreisser ORDER BY time LIMIT 20;

UPDATE raw.wp SET aussentemp_bt1 = NULL  WHERE aussentemp_bt1  NOT BETWEEN -40 AND 50;
UPDATE raw.wp SET aussenluft_bt28 = NULL WHERE aussenluft_bt28 NOT BETWEEN -40 AND 50;

\echo '--- calc-Aggregate fuer die betroffenen Tage neu rechnen'
SELECT format('CALL refresh_continuous_aggregate(%L, %L, %L)', c, d, d + INTERVAL '1 day')
FROM (SELECT DISTINCT date_trunc('day', time) AS d FROM ausreisser) t,
     (VALUES (1, 'calc.wp_1m'), (2, 'calc.wp_1h')) v(o, c)
ORDER BY d, o
\gexec

\echo '--- Kontrolle: muss 0 sein'
SELECT count(*) AS rest_rohdaten FROM raw.wp
WHERE aussentemp_bt1 NOT BETWEEN -40 AND 50 OR aussenluft_bt28 NOT BETWEEN -40 AND 50;
SELECT count(*) AS rest_minuten FROM calc.wp_1m WHERE at_bt1 NOT BETWEEN -40 AND 50;
