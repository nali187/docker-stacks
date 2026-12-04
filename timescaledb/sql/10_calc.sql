-- =====================================================================
-- calc: Continuous Aggregates (Stufe A + B), Kompression, Aufbewahrung
--
-- Ausfuehren (idempotent, mehrfach ausfuehrbar):
--   docker exec -i timescaledb psql -U postgres -d home -v ON_ERROR_STOP=1 \
--     < ~/docker-stacks/timescaledb/sql/10_calc.sql
--
-- Einheiten: Leistung kW (Minutenmittel), Energie kWh.
--
-- STUFE A = 1:1-Nachbau der InfluxDB2-Tasks (zum Abgleich, Ziel 3):
--   1.1 WP Leistung Mean 1m  -> a_heizen_kw, a_ww_kw, a_gesamt_kw, a_enteisen_kw
--   1.4 WP Energie 1m        -> strom_kw          (Register 2305)
--   1.5 AT 1m                -> at_bt1
--   1.2/1.3 K1/K2 Ladeleistung -> calc.solar_1m (a_k1_heizen_kw, a_k1_ww_kw, a_k2_kw)
--   2.1 WP COP 1m            -> View calc.v_wp_cop_1m_a
--   Energie (Dashboard)      -> Summe der Minutenmittel / 60 (wie Flux)
--
-- STUFE B = korrigierte Methodik (zusaetzlich, nicht statt A):
--   Waerme je 10-s-Zeile, eindeutige Zuordnung (Summe = Gesamt):
--     b_enteisung_kw : enteisung = 1
--     b_heizen_kw    : enteisung = 0, Verdichter laeuft, prio 30
--     b_ww_kw        : enteisung = 0, Verdichter laeuft, prio 20
--     b_rest_kw      : alles andere (v.a. Verdichter aus -> "Scheinwaerme" aus Fuehler-Offset)
--   Offset-Diagnose  : mittleres dT bei laufender Pumpe und stehendem Verdichter
--   COP je Bin       : Summe Waerme / Summe Strom (in Abfragen, siehe docs)
-- =====================================================================

\set ON_ERROR_STOP on

-- ---------------------------------------------------------------------
-- 0. Aufraeumen: Spalten von Registern, die telegraf-haus nicht mehr liest
-- ---------------------------------------------------------------------
ALTER TABLE raw.wp
  DROP COLUMN IF EXISTS energiezaehler_be6,
  DROP COLUMN IF EXISTS verdichterfuehler_bt29,
  DROP COLUMN IF EXISTS sollwert_eev,
  DROP COLUMN IF EXISTS stromaufnahme_komponenten,
  DROP COLUMN IF EXISTS istleistung;

-- ---------------------------------------------------------------------
-- 1. Waermepumpe 1 min
-- ---------------------------------------------------------------------
CREATE MATERIALIZED VIEW IF NOT EXISTS calc.wp_1m
WITH (timescaledb.continuous, timescaledb.materialized_only = false) AS
SELECT
  time_bucket(INTERVAL '1 minute', time)               AS bucket,
  count(*)                                             AS n,

  -- Rohsignale (Minutenmittel)
  avg(aussentemp_bt1)                                  AS at_bt1,
  avg(aussenluft_bt28)                                 AS at_bt28,
  avg(vorlauf_bt12)                                    AS vorlauf_bt12,
  avg(ruecklauf_bt3)                                   AS ruecklauf_bt3,
  avg(volumenstrom_bf1)                                AS volumenstrom_bf1,
  avg(verdichterfrequenz)                              AS verdichterfrequenz,
  avg(stromaufnahme)                                   AS strom_kw,
  avg(waermeleistung_nibe)                             AS waerme_nibe_kw,
  avg(coalesce(enteisung, 0))                          AS anteil_enteisung,
  avg(CASE WHEN verdichterfrequenz > 0 THEN 1.0 ELSE 0.0 END) AS anteil_verdichter,
  avg(CASE WHEN prio = 30 THEN 1.0 ELSE 0.0 END)       AS anteil_prio_heizen,
  avg(CASE WHEN prio = 20 THEN 1.0 ELSE 0.0 END)       AS anteil_prio_ww,

  -- Zaehlerstaende (letzter Wert der Minute)
  last(waerme_heizen_verdichter, time)                 AS zaehler_waerme_heizen_kwh,
  last(waerme_ww_verdichter, time)                     AS zaehler_waerme_ww_kwh,
  last(waerme_ww_inkl_zh, time)                        AS zaehler_waerme_ww_inkl_zh_kwh,
  last(verdichter_starts, time)                        AS zaehler_starts,
  last(verdichter_betriebszeit, time)                  AS zaehler_betriebszeit_h,
  last(zh_betriebszeit, time)                          AS zaehler_zh_betriebszeit_h,

  -- STUFE A (Flux-Task 1.1: Zeilen mit negativem Wert werden verworfen)
  avg(CASE WHEN prio = 30 AND vorlauf_bt12 - ruecklauf_bt3 > 0
           THEN volumenstrom_bf1 / 60.0 * 4180.0 * (vorlauf_bt12 - ruecklauf_bt3) / 1000.0
           ELSE 0.0 END)
    FILTER (WHERE prio >= 0 AND vorlauf_bt12 >= 0 AND ruecklauf_bt3 >= 0 AND volumenstrom_bf1 >= 0)
                                                       AS a_heizen_kw,
  avg(CASE WHEN prio = 20 AND vorlauf_bt12 - ruecklauf_bt3 > 0
           THEN volumenstrom_bf1 / 60.0 * 4180.0 * (vorlauf_bt12 - ruecklauf_bt3) / 1000.0
           ELSE 0.0 END)
    FILTER (WHERE prio >= 0 AND vorlauf_bt12 >= 0 AND ruecklauf_bt3 >= 0 AND volumenstrom_bf1 >= 0)
                                                       AS a_ww_kw,
  avg(volumenstrom_bf1 / 60.0 * 4180.0 * (vorlauf_bt12 - ruecklauf_bt3) / 1000.0)
    FILTER (WHERE prio >= 0 AND vorlauf_bt12 >= 0 AND ruecklauf_bt3 >= 0 AND volumenstrom_bf1 >= 0)
                                                       AS a_gesamt_kw,
  avg(CASE WHEN vorlauf_bt12 - ruecklauf_bt3 < 0
           THEN volumenstrom_bf1 / 60.0 * 4180.0 * (vorlauf_bt12 - ruecklauf_bt3) / 1000.0
           ELSE 0.0 END)
    FILTER (WHERE prio >= 0 AND vorlauf_bt12 >= 0 AND ruecklauf_bt3 >= 0 AND volumenstrom_bf1 >= 0)
                                                       AS a_enteisen_kw,

  -- STUFE B (eindeutige Zuordnung je 10-s-Zeile)
  avg(CASE WHEN coalesce(enteisung, 0) = 1
           THEN volumenstrom_bf1 / 60.0 * 4180.0 * (vorlauf_bt12 - ruecklauf_bt3) / 1000.0
           ELSE 0.0 END)                               AS b_enteisung_kw,
  avg(CASE WHEN coalesce(enteisung, 0) = 0 AND verdichterfrequenz > 0 AND prio = 30
           THEN volumenstrom_bf1 / 60.0 * 4180.0 * (vorlauf_bt12 - ruecklauf_bt3) / 1000.0
           ELSE 0.0 END)                               AS b_heizen_kw,
  avg(CASE WHEN coalesce(enteisung, 0) = 0 AND verdichterfrequenz > 0 AND prio = 20
           THEN volumenstrom_bf1 / 60.0 * 4180.0 * (vorlauf_bt12 - ruecklauf_bt3) / 1000.0
           ELSE 0.0 END)                               AS b_ww_kw,
  avg(CASE WHEN coalesce(enteisung, 0) = 0
            AND NOT (verdichterfrequenz > 0 AND prio IN (20, 30))
           THEN volumenstrom_bf1 / 60.0 * 4180.0 * (vorlauf_bt12 - ruecklauf_bt3) / 1000.0
           ELSE 0.0 END)                               AS b_rest_kw,

  -- Offset-Diagnose BT12/BT3: Pumpe laeuft, Verdichter steht, keine Abtauung
  sum(vorlauf_bt12 - ruecklauf_bt3)
    FILTER (WHERE coalesce(verdichterfrequenz, 0) = 0 AND volumenstrom_bf1 > 5 AND coalesce(enteisung, 0) = 0)
                                                       AS offset_dt_summe,
  count(*)
    FILTER (WHERE coalesce(verdichterfrequenz, 0) = 0 AND volumenstrom_bf1 > 5 AND coalesce(enteisung, 0) = 0)
                                                       AS offset_n
FROM raw.wp
GROUP BY bucket
WITH NO DATA;

-- ---------------------------------------------------------------------
-- 2. Waermepumpe 1 h (aufbauend auf wp_1m)
--    Energie wie im alten Dashboard: Summe der Minutenmittel / 60
-- ---------------------------------------------------------------------
CREATE MATERIALIZED VIEW IF NOT EXISTS calc.wp_1h
WITH (timescaledb.continuous, timescaledb.materialized_only = false) AS
SELECT
  time_bucket(INTERVAL '1 hour', bucket)               AS bucket,
  count(*)                                             AS minuten,
  avg(at_bt1)                                          AS at_bt1,
  avg(at_bt28)                                         AS at_bt28,
  sum(strom_kw) / 60.0                                 AS strom_kwh,
  sum(waerme_nibe_kw) / 60.0                           AS waerme_nibe_kwh,
  sum(a_heizen_kw) / 60.0                              AS a_heizen_kwh,
  sum(a_ww_kw) / 60.0                                  AS a_ww_kwh,
  sum(a_gesamt_kw) / 60.0                              AS a_gesamt_kwh,
  sum(a_enteisen_kw) / 60.0                            AS a_enteisen_kwh,
  sum(b_enteisung_kw) / 60.0                           AS b_enteisung_kwh,
  sum(b_heizen_kw) / 60.0                              AS b_heizen_kwh,
  sum(b_ww_kw) / 60.0                                  AS b_ww_kwh,
  sum(b_rest_kw) / 60.0                                AS b_rest_kwh,
  sum(anteil_verdichter)                               AS verdichter_minuten,
  sum(anteil_enteisung)                                AS enteisung_minuten,
  sum(offset_dt_summe)                                 AS offset_dt_summe,
  sum(offset_n)                                        AS offset_n,
  last(zaehler_waerme_heizen_kwh, bucket)              AS zaehler_waerme_heizen_kwh,
  last(zaehler_waerme_ww_kwh, bucket)                  AS zaehler_waerme_ww_kwh,
  last(zaehler_waerme_ww_inkl_zh_kwh, bucket)          AS zaehler_waerme_ww_inkl_zh_kwh,
  last(zaehler_starts, bucket)                         AS zaehler_starts,
  last(zaehler_betriebszeit_h, bucket)                 AS zaehler_betriebszeit_h,
  last(zaehler_zh_betriebszeit_h, bucket)              AS zaehler_zh_betriebszeit_h
FROM calc.wp_1m
GROUP BY time_bucket(INTERVAL '1 hour', bucket)
WITH NO DATA;

-- ---------------------------------------------------------------------
-- 3. Solar (UVR1611) 1 min + 1 h  -- fuellt sich erst, wenn die CMI in
--    telegraf-haus aktiviert ist (nach Abschalten des alten telegraf)
--    Task 1.2: K1 = Vol[l/h] * dT * 4,18 / 3600, Aufteilung ueber Umschaltventile
--    Task 1.3: K2 = Vol[l/h] * dT * 3,8 / 3600 (Glykol)
-- ---------------------------------------------------------------------
CREATE MATERIALIZED VIEW IF NOT EXISTS calc.solar_1m
WITH (timescaledb.continuous, timescaledb.materialized_only = false) AS
SELECT
  time_bucket(INTERVAL '1 minute', time)               AS bucket,
  count(*)                                             AS n,
  avg(ventil_flexmaster_mitte * puffer_flexmaster_volumenstrom
      * (puffer_flexmaster_vl - puffer_flexmaster_rl) * 4.18 / 3600.0) AS a_k1_heizen_kw,
  avg(ventil_flexmaster_oben  * puffer_flexmaster_volumenstrom
      * (puffer_flexmaster_vl - puffer_flexmaster_rl) * 4.18 / 3600.0) AS a_k1_ww_kw,
  avg(kollektor_2_volumenstrom * (kollektor_2_vl - kollektor_2_rl) * 3.8 / 3600.0) AS a_k2_kw,
  -- Pruefgroesse: Volumenstrom, aber kein Ventil offen -> Waerme ginge in der Statistik verloren
  avg(CASE WHEN coalesce(ventil_flexmaster_mitte, 0) = 0 AND coalesce(ventil_flexmaster_oben, 0) = 0
           THEN puffer_flexmaster_volumenstrom * (puffer_flexmaster_vl - puffer_flexmaster_rl) * 4.18 / 3600.0
           ELSE 0.0 END)                               AS k1_ohne_ventil_kw,
  avg(kollektor_1)                                     AS kollektor_1,
  avg(kollektor_2)                                     AS kollektor_2,
  avg(puffer_oben)                                     AS puffer_oben,
  avg(puffer_mitte)                                    AS puffer_mitte,
  avg(puffer_unten)                                    AS puffer_unten
FROM raw.uvr1611
GROUP BY bucket
WITH NO DATA;

CREATE MATERIALIZED VIEW IF NOT EXISTS calc.solar_1h
WITH (timescaledb.continuous, timescaledb.materialized_only = false) AS
SELECT
  time_bucket(INTERVAL '1 hour', bucket)               AS bucket,
  count(*)                                             AS minuten,
  sum(a_k1_heizen_kw) / 60.0                           AS a_k1_heizen_kwh,
  sum(a_k1_ww_kw) / 60.0                               AS a_k1_ww_kwh,
  sum(a_k2_kw) / 60.0                                  AS a_k2_kwh,
  sum(k1_ohne_ventil_kw) / 60.0                        AS k1_ohne_ventil_kwh
FROM calc.solar_1m
GROUP BY time_bucket(INTERVAL '1 hour', bucket)
WITH NO DATA;

-- ---------------------------------------------------------------------
-- 4. Heizraum (Shelly): Leistung 1 min, Zaehler 1 h
-- ---------------------------------------------------------------------
CREATE MATERIALIZED VIEW IF NOT EXISTS calc.heizraum_1m
WITH (timescaledb.continuous, timescaledb.materialized_only = false) AS
SELECT
  time_bucket(INTERVAL '1 minute', time)               AS bucket,
  count(*)                                             AS n,
  avg(wirkleistung) / 1000.0                           AS heizraum_kw
FROM raw.shelly_heizraum
GROUP BY bucket
WITH NO DATA;

CREATE MATERIALIZED VIEW IF NOT EXISTS calc.heizraum_energie_1h
WITH (timescaledb.continuous, timescaledb.materialized_only = false) AS
SELECT
  time_bucket(INTERVAL '1 hour', time)                 AS bucket,
  first(energie_bezug, time) / 1000.0                  AS zaehler_start_kwh,
  last(energie_bezug, time) / 1000.0                   AS zaehler_ende_kwh
FROM raw.shelly_heizraum_energie
GROUP BY bucket
WITH NO DATA;

-- ---------------------------------------------------------------------
-- 5. Abgeleitete Sichten (normale Views, rechnen zur Abfragezeit)
-- ---------------------------------------------------------------------
-- Task 2.1 1:1: Minuten-COP (Stufe A). ACHTUNG: fuer Auswertungen je
-- Temperatur-Bin NICHT mitteln (Mittel von Quotienten) - dafuer Stufe B.
CREATE OR REPLACE VIEW calc.v_wp_cop_1m_a AS
SELECT
  bucket,
  at_bt1,
  strom_kw,
  a_gesamt_kw,
  CASE WHEN strom_kw < 0.1 THEN 0.0 ELSE a_gesamt_kw / strom_kw END            AS cop_gesamt,
  CASE WHEN a_heizen_kw > 0 THEN
       CASE WHEN strom_kw < 0.1 THEN 0.0 ELSE a_gesamt_kw / strom_kw END
       ELSE 0.0 END                                                            AS cop_heizen,
  CASE WHEN a_ww_kw > 0 THEN
       CASE WHEN strom_kw < 0.1 THEN 0.0 ELSE a_gesamt_kw / strom_kw END
       ELSE 0.0 END                                                            AS cop_ww,
  CASE WHEN a_enteisen_kw < 0 THEN
       CASE WHEN strom_kw < 0.1 THEN 0.0 ELSE a_gesamt_kw / strom_kw END
       ELSE 0.0 END                                                            AS cop_enteisen
FROM calc.wp_1m;

-- Stunde mit Heizraum-Strom (Shelly, Zaehlerdifferenz) fuer System-Arbeitszahl,
-- Starts/Betriebsstunden je Stunde als Zaehlerdifferenz zur Vorstunde
CREATE OR REPLACE VIEW calc.v_wp_1h AS
SELECT
  w.*,
  e.heizraum_kwh,
  (w.b_heizen_kwh + w.b_ww_kwh + w.b_enteisung_kwh)                            AS b_waerme_kwh,
  CASE WHEN w.offset_n > 0 THEN w.offset_dt_summe / w.offset_n END             AS offset_dt_k,
  w.zaehler_starts - lag(w.zaehler_starts) OVER (ORDER BY w.bucket)            AS starts,
  w.zaehler_betriebszeit_h - lag(w.zaehler_betriebszeit_h) OVER (ORDER BY w.bucket) AS betriebsstunden,
  w.zaehler_waerme_heizen_kwh - lag(w.zaehler_waerme_heizen_kwh) OVER (ORDER BY w.bucket) AS nibe_waerme_heizen_kwh
FROM calc.wp_1h w
LEFT JOIN (
  SELECT bucket,
         zaehler_ende_kwh - lag(zaehler_ende_kwh) OVER (ORDER BY bucket)       AS heizraum_kwh
  FROM calc.heizraum_energie_1h
) e USING (bucket);

-- Tageswerte in Ortszeit (Europe/Vienna) aus den Stundenwerten
CREATE OR REPLACE VIEW calc.v_wp_tag AS
SELECT
  time_bucket(INTERVAL '1 day', bucket, 'Europe/Vienna')                       AS tag,
  sum(minuten)                                                                 AS minuten,
  avg(at_bt1)                                                                  AS at_bt1,
  sum(strom_kwh)                                                               AS strom_kwh,
  sum(heizraum_kwh)                                                            AS heizraum_kwh,
  sum(a_heizen_kwh) AS a_heizen_kwh, sum(a_ww_kwh) AS a_ww_kwh,
  sum(a_enteisen_kwh) AS a_enteisen_kwh, sum(a_gesamt_kwh) AS a_gesamt_kwh,
  sum(b_heizen_kwh) AS b_heizen_kwh, sum(b_ww_kwh) AS b_ww_kwh,
  sum(b_enteisung_kwh) AS b_enteisung_kwh, sum(b_rest_kwh) AS b_rest_kwh,
  sum(b_waerme_kwh) / nullif(sum(strom_kwh), 0)                                AS b_cop_wp,
  sum(b_waerme_kwh) / nullif(sum(heizraum_kwh), 0)                             AS b_az_system,
  sum(nibe_waerme_heizen_kwh)                                                  AS nibe_waerme_heizen_kwh,
  sum(starts)                                                                  AS starts,
  sum(betriebsstunden)                                                         AS betriebsstunden,
  sum(waerme_nibe_kwh)                                                         AS waerme_nibe_kwh
FROM calc.v_wp_1h
GROUP BY 1;

GRANT SELECT ON ALL TABLES IN SCHEMA calc TO grafana;

-- ---------------------------------------------------------------------
-- 6. Refresh-Policies (Echtzeit-Anteil ueber materialized_only = false)
-- ---------------------------------------------------------------------
SELECT add_continuous_aggregate_policy('calc.wp_1m',
  start_offset => INTERVAL '3 hours', end_offset => INTERVAL '1 minute',
  schedule_interval => INTERVAL '1 minute', if_not_exists => true);
SELECT add_continuous_aggregate_policy('calc.wp_1h',
  start_offset => INTERVAL '3 days', end_offset => INTERVAL '1 hour',
  schedule_interval => INTERVAL '15 minutes', if_not_exists => true);
SELECT add_continuous_aggregate_policy('calc.solar_1m',
  start_offset => INTERVAL '3 hours', end_offset => INTERVAL '1 minute',
  schedule_interval => INTERVAL '1 minute', if_not_exists => true);
SELECT add_continuous_aggregate_policy('calc.solar_1h',
  start_offset => INTERVAL '3 days', end_offset => INTERVAL '1 hour',
  schedule_interval => INTERVAL '15 minutes', if_not_exists => true);
SELECT add_continuous_aggregate_policy('calc.heizraum_1m',
  start_offset => INTERVAL '3 hours', end_offset => INTERVAL '1 minute',
  schedule_interval => INTERVAL '1 minute', if_not_exists => true);
SELECT add_continuous_aggregate_policy('calc.heizraum_energie_1h',
  start_offset => INTERVAL '3 days', end_offset => INTERVAL '1 hour',
  schedule_interval => INTERVAL '15 minutes', if_not_exists => true);

-- Erstbefuellung (vorhandene Rohdaten). Reihenfolge: erst 1m, dann 1h.
CALL refresh_continuous_aggregate('calc.wp_1m', NULL, now() - INTERVAL '1 minute');
CALL refresh_continuous_aggregate('calc.wp_1h', NULL, now() - INTERVAL '1 hour');
CALL refresh_continuous_aggregate('calc.solar_1m', NULL, now() - INTERVAL '1 minute');
CALL refresh_continuous_aggregate('calc.solar_1h', NULL, now() - INTERVAL '1 hour');
CALL refresh_continuous_aggregate('calc.heizraum_1m', NULL, now() - INTERVAL '1 minute');
CALL refresh_continuous_aggregate('calc.heizraum_energie_1h', NULL, now() - INTERVAL '1 hour');

-- ---------------------------------------------------------------------
-- 7. Rohdaten: Kompression nach 7 Tagen, Aufbewahrung 1 Jahr
--    (Aggregate bleiben dauerhaft; Refresh-Fenster << 1 Jahr)
-- ---------------------------------------------------------------------
DO $$
DECLARE
  t text;
  seg text;
BEGIN
  FOR t IN SELECT hypertable_name FROM timescaledb_information.hypertables
           WHERE hypertable_schema = 'raw'
  LOOP
    seg := CASE WHEN t = 'heizkreis' THEN 'kreis' ELSE '' END;
    EXECUTE format('ALTER TABLE raw.%I SET (timescaledb.enable_columnstore, '
                   'timescaledb.orderby = %L, timescaledb.segmentby = %L)',
                   t, 'time DESC', seg);
    IF NOT EXISTS (SELECT 1 FROM timescaledb_information.jobs
                   WHERE hypertable_schema = 'raw' AND hypertable_name = t
                     AND proc_name = 'policy_compression') THEN
      EXECUTE format('CALL add_columnstore_policy(%L, after => INTERVAL ''7 days'')', 'raw.' || t);
    END IF;
    -- Rohdaten unbegrenzt behalten (Entscheidung Dez 2026): nur sie erlauben, die
    -- Berechnung spaeter fuer alle Jahre neu zu machen. Eine frueher angelegte
    -- Loeschregel wird entfernt.
    PERFORM remove_retention_policy(format('raw.%I', t)::regclass, if_exists => true);
  END LOOP;
END $$;

-- Uebersicht
SELECT hypertable_schema || '.' || hypertable_name AS objekt, proc_name, schedule_interval
FROM timescaledb_information.jobs
WHERE hypertable_schema IN ('raw', 'calc', '_timescaledb_internal')
ORDER BY 1, 2;
