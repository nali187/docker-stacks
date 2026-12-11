#!/usr/bin/env bash
# =====================================================================
# Wirkung der Regler-Umstellung (nibe-frequenz-regler) - Vorher/Nachher
#
# NUR LESEND. Legt nur temporaere Tabellen in der eigenen psql-Sitzung an.
#
# Zeitraeume (Ortszeit Wien):
#   W25   letzter Winter            2025-11-15 .. 2026-03-01  (Referenz, anderer Stand)
#   VOR   diese Saison, alter Stand 2026-11-01 .. VORHER_BIS
#   NEU   neuer Stand               NACHHER_AB .. jetzt
#
# Aufruf auf dem Pi (laeuft im Hintergrund, Dauer ca. 1-5 min):
#   cd ~/docker-stacks && git pull
#   nohup bash timescaledb/auswertung/wp_regler_vergleich.sh > ~/wp_regler_vergleich.txt 2>&1 &
#   (spaeter)  tail -3 ~/wp_regler_vergleich.txt     -> letzte Zeile "=== fertig ==="
#
# Andere Grenzen:  VORHER_BIS='2026-12-08 09:00' NACHHER_AB='2026-12-08 12:00' nohup bash ...
# =====================================================================
set -uo pipefail

VORHER_BIS="${VORHER_BIS:-2026-12-08 00:00}"
NACHHER_AB="${NACHHER_AB:-2026-12-09 00:00}"

echo "=== Stand $(date '+%F %T') ==="
echo "VORHER_BIS=${VORHER_BIS}  NACHHER_AB=${NACHHER_AB}"
echo
echo "=== Regler-Container ==="
docker ps -a --filter name=^nibe-frequenz-regler$ --format '{{.Names}}  {{.Image}}  {{.Status}}' || true
docker inspect -f 'gestartet: {{.State.StartedAt}}  Neustarts: {{.RestartCount}}' nibe-frequenz-regler 2>/dev/null || true
echo "--- Regler-Log: Starts / Failsafe / Fehler (letzte 20)"
docker logs nibe-frequenz-regler 2>&1 | grep -E 'Failsafe:|FAILSAFE|WARN|ERROR|Traceback' | tail -20 || true
echo

docker exec -i timescaledb psql -U postgres -d home -X -q -P pager=off -P footer=off \
  -v ON_ERROR_STOP=1 -v vorher_bis="${VORHER_BIS}" -v nachher_ab="${NACHHER_AB}" <<'SQL'
SET TIME ZONE 'Europe/Vienna';
SET work_mem = '64MB';
\timing off

-- ------------------------------------------------------------------ Minutenbasis
CREATE TEMP TABLE m AS
SELECT
  time_bucket(INTERVAL '1 minute', time)                     AS t,
  CASE WHEN time <  '2026-03-01'                    THEN 'W25'
       WHEN time <  :'vorher_bis'::timestamptz      THEN 'VOR'
       WHEN time >= :'nachher_ab'::timestamptz      THEN 'NEU'
  END                                                        AS p,
  avg(aussentemp_bt1)                                        AS at,
  avg(verdichterfrequenz)                                    AS hz,
  avg(verdichterfrequenz_soll)                               AS hz_soll,
  avg(hz_cap_regler)                                         AS cap,
  avg(CASE WHEN verdichterfrequenz > 0 THEN 1.0 ELSE 0.0 END) AS lauf,
  avg(CASE WHEN prio = 30 THEN 1.0 ELSE 0.0 END)             AS p_heiz,
  avg(CASE WHEN prio = 20 THEN 1.0 ELSE 0.0 END)             AS p_ww,
  avg(coalesce(enteisung, 0))                                AS ent,
  avg(vorlauf_bt12)                                          AS vl,
  avg(ruecklauf_bt3)                                         AS rl,
  avg(ber_vorlauf_ks1)                                       AS ber_vl,
  avg(hochdruck_bp9_dew)                                     AS kond,
  avg(niederdruck_bp8_dew)                                   AS verd,
  avg(gradminuten)                                           AS gm,
  avg(stromaufnahme)                                         AS strom_kw,
  avg(CASE WHEN verdichterfrequenz > 0 OR coalesce(enteisung,0) = 1
           THEN volumenstrom_bf1 / 60.0 * 4.18 * (vorlauf_bt12 - ruecklauf_bt3) ELSE 0 END) AS waerme_kw,
  avg(CASE WHEN coalesce(enteisung,0) = 0 AND verdichterfrequenz > 0 AND prio = 30
           THEN volumenstrom_bf1 / 60.0 * 4.18 * (vorlauf_bt12 - ruecklauf_bt3) ELSE 0 END) AS heiz_kw,
  avg(CASE WHEN coalesce(enteisung,0) = 1
           THEN volumenstrom_bf1 / 60.0 * 4.18 * (vorlauf_bt12 - ruecklauf_bt3) ELSE 0 END) AS ent_kw,
  avg(CASE WHEN coalesce(enteisung,0) = 0 AND verdichterfrequenz > 0 AND prio = 20
           THEN volumenstrom_bf1 / 60.0 * 4.18 * (vorlauf_bt12 - ruecklauf_bt3) ELSE 0 END) AS ww_kw,
  max(verdichter_starts)                                     AS starts_z
FROM (      -- UNION ALL statt OR, damit nur die benoetigten Chunks gelesen werden
  SELECT * FROM raw.wp WHERE time >= '2025-11-15' AND time < '2026-03-01'
  UNION ALL
  SELECT * FROM raw.wp WHERE time >= '2026-11-01' AND time < :'vorher_bis'::timestamptz
  UNION ALL
  SELECT * FROM raw.wp WHERE time >= :'nachher_ab'::timestamptz
) r
GROUP BY 1, 2;

ALTER TABLE m ADD COLUMN starts numeric;
UPDATE m SET starts = d.ds
FROM (SELECT t, starts_z - lag(starts_z) OVER (ORDER BY t) AS ds FROM m) d
WHERE m.t = d.t AND d.ds BETWEEN 0 AND 5;   -- Zaehlerspruenge/Luecken ignorieren
ALTER TABLE m ADD COLUMN bin int;
UPDATE m SET bin = (floor(at / 2) * 2)::int;
ANALYZE m;

-- ------------------------------------------------------------------ Laeufe (Inseln)
CREATE TEMP TABLE laeufe AS
WITH x AS (
  SELECT *, (lauf >= 0.5) AS an,
         CASE WHEN (lauf >= 0.5) IS DISTINCT FROM lag(lauf >= 0.5) OVER (ORDER BY t)
                OR t - lag(t) OVER (ORDER BY t) > INTERVAL '3 minutes'
              THEN 1 ELSE 0 END AS neu
  FROM m),
g AS (SELECT *, sum(neu) OVER (ORDER BY t) AS gid FROM x)
SELECT gid, min(p) AS p, bool_and(an) AS an, min(t) AS von, count(*) AS minuten,
       avg(at) AS at, (floor(avg(at) / 2) * 2)::int AS bin,
       avg(p_ww) > 0.5 AS ww, avg(hz) AS hz, avg(cap) AS cap
FROM g GROUP BY gid;

\echo
\echo '=== 0. Datenabdeckung je Zeitraum ==='
SELECT p, min(t)::date AS von, max(t)::date AS bis, count(*) AS minuten,
       round(count(*) / 1440.0, 1) AS tage,
       round(100.0 * count(at) / count(*), 1) AS "% mit AT",
       round(100.0 * count(cap) / count(*), 1) AS "% mit cap",
       round(100.0 * count(starts) / count(*), 1) AS "% mit Starts"
FROM m GROUP BY p ORDER BY min(t);

\echo
\echo '=== 1. Tageswerte ab 20.11. (Heizlaeufe = Verdichterlaeufe ohne WW, Laufzeit ab 1 min) ==='
WITH d AS (
  SELECT date_trunc('day', t) AS tag, min(p) AS p,
         avg(at) AS at, min(at) AS at_min, max(at) AS at_max,
         sum(starts) AS starts, sum(lauf) / 60 AS lauf_h,
         avg(hz) FILTER (WHERE lauf >= 0.5) AS hz,
         avg(cap) FILTER (WHERE lauf >= 0.5 AND p_heiz > 0.5) AS cap_heiz,
         avg(hz_soll) FILTER (WHERE lauf >= 0.5 AND p_heiz > 0.5) AS soll_heiz,
         avg(vl - ber_vl) FILTER (WHERE p_heiz > 0.5 AND lauf >= 0.5) AS vl_abw,
         avg(gm) AS gm,
         sum(strom_kw) / 60 AS strom, sum(waerme_kw) / 60 AS waerme, sum(ww_kw) / 60 AS ww,
         sum(ent) AS ent_min, sum(GREATEST(18 - at, 0)) / 1440 AS kd18
  FROM m WHERE t >= '2026-11-20' GROUP BY 1),
l AS (SELECT date_trunc('day', von) AS tag, count(*) AS heizlaeufe,
             avg(minuten) AS lauf_min, percentile_cont(0.5) WITHIN GROUP (ORDER BY minuten) AS lauf_med
      FROM laeufe WHERE an AND NOT ww AND von >= '2026-11-20' GROUP BY 1)
SELECT to_char(d.tag, 'DD.MM.') AS tag, d.p,
       round(d.at::numeric, 1) AS at, round(d.at_min::numeric, 1) AS at_min, round(d.at_max::numeric, 1) AS at_max,
       d.starts, l.heizlaeufe AS "läufe_h", round(l.lauf_min::numeric) AS "Ø_min", round(l.lauf_med::numeric) AS med_min,
       round(d.lauf_h::numeric, 1) AS lauf_h, round(d.hz::numeric, 1) AS hz,
       round(d.cap_heiz::numeric, 1) AS cap, round(d.soll_heiz::numeric, 1) AS soll,
       round(d.vl_abw::numeric, 1) AS "vl-ber", round(d.gm::numeric) AS gm,
       round(d.strom::numeric, 1) AS strom_kwh, round(d.waerme::numeric, 1) AS waerme_kwh,
       round(d.ww::numeric, 1) AS ww_kwh, round(d.ent_min::numeric) AS ent_min,
       round((d.waerme / nullif(d.strom, 0))::numeric, 2) AS cop,
       round((d.waerme / nullif(d.kd18, 0))::numeric, 2) AS "kWh/Kd18"
FROM d LEFT JOIN l USING (tag) ORDER BY d.tag;

\echo
\echo '=== 2. Je Zeitraum und AT-Band (2 K), nur Minuten mit AT ==='
\echo '    starts_h = Verdichterstarts je Stunde (Zaehler); cop_heiz = (Heizwaerme+Abtauung)/Strom in Heiz-Prio-Minuten'
\echo '    lift = Kondensation BP9 - Verdampfung BP8 waehrend Heizbetrieb'
WITH b AS (
  SELECT p, bin, count(*) / 60.0 AS h,
         sum(starts) / (count(*) / 60.0) AS starts_h,
         avg(lauf) AS lauf_anteil,
         avg(hz) FILTER (WHERE lauf >= 0.5 AND p_heiz > 0.5) AS hz,
         avg(cap) FILTER (WHERE lauf >= 0.5 AND p_heiz > 0.5) AS cap,
         avg(vl) FILTER (WHERE lauf >= 0.5 AND p_heiz > 0.5) AS vl,
         avg(vl - ber_vl) FILTER (WHERE lauf >= 0.5 AND p_heiz > 0.5) AS vl_abw,
         avg(kond - verd) FILTER (WHERE lauf >= 0.5 AND p_heiz > 0.5 AND ent < 0.5) AS lift,
         sum(heiz_kw + ent_kw) FILTER (WHERE p_heiz > 0.5) / nullif(sum(strom_kw) FILTER (WHERE p_heiz > 0.5), 0) AS cop_heiz,
         sum(heiz_kw + ent_kw) / count(*) AS heiz_kw_mittel,
         sum(ent) / (count(*) / 60.0) AS ent_min_h
  FROM m WHERE at IS NOT NULL AND p IS NOT NULL GROUP BY p, bin),
l AS (SELECT p, bin, count(*) AS n, avg(minuten) AS lauf_min,
             percentile_cont(0.5) WITHIN GROUP (ORDER BY minuten) AS lauf_med
      FROM laeufe WHERE an AND NOT ww GROUP BY p, bin)
SELECT b.bin AS at_von, b.p, round(b.h::numeric) AS h,
       round(b.starts_h::numeric, 2) AS starts_h, l.n AS heizlaeufe,
       round(l.lauf_min::numeric) AS "Ø_min", round(l.lauf_med::numeric) AS med_min,
       round(100 * b.lauf_anteil::numeric) AS "lauf_%",
       round(b.hz::numeric, 1) AS hz, round(b.cap::numeric, 1) AS cap,
       round(b.vl::numeric, 1) AS vl, round(b.vl_abw::numeric, 2) AS "vl-ber",
       round(b.lift::numeric, 1) AS lift,
       round(b.cop_heiz::numeric, 2) AS cop_heiz, round(b.heiz_kw_mittel::numeric, 2) AS heiz_kw,
       round(b.ent_min_h::numeric, 1) AS ent_min_h
FROM b LEFT JOIN l USING (p, bin)
WHERE b.h >= 3 AND b.bin BETWEEN -14 AND 16
ORDER BY b.bin, CASE b.p WHEN 'W25' THEN 1 WHEN 'VOR' THEN 2 ELSE 3 END;

\echo
\echo '=== 3. Laufdauer-Verteilung Heizlaeufe je Zeitraum (Anteil der Laeufe in %) ==='
SELECT p, count(*) AS laeufe,
       round(100.0 * count(*) FILTER (WHERE minuten < 10) / count(*)) AS "<10",
       round(100.0 * count(*) FILTER (WHERE minuten >= 10 AND minuten < 20) / count(*)) AS "10-20",
       round(100.0 * count(*) FILTER (WHERE minuten >= 20 AND minuten < 40) / count(*)) AS "20-40",
       round(100.0 * count(*) FILTER (WHERE minuten >= 40 AND minuten < 90) / count(*)) AS "40-90",
       round(100.0 * count(*) FILTER (WHERE minuten >= 90 AND minuten < 240) / count(*)) AS "90-240",
       round(100.0 * count(*) FILTER (WHERE minuten >= 240) / count(*)) AS ">=240"
FROM laeufe WHERE an AND NOT ww AND p IS NOT NULL GROUP BY p
ORDER BY CASE p WHEN 'W25' THEN 1 WHEN 'VOR' THEN 2 ELSE 3 END;

\echo
\echo '=== 4. Deckel: greift er? (Heizbetrieb, Verdichter laeuft) ==='
\echo '    am_deckel = Ist-Hz >= Deckel-1; soll<deckel = NIBE fordert weniger als der Deckel (Deckel wirkungslos, Windup-Gefahr)'
SELECT p, bin AS at_von,
       round(count(*) / 60.0) AS h,
       round(100.0 * avg(CASE WHEN hz >= cap - 1 THEN 1 ELSE 0 END)) AS "am_deckel_%",
       round(100.0 * avg(CASE WHEN hz_soll < cap - 1 THEN 1 ELSE 0 END)) AS "soll<deckel_%",
       round(min(cap)::numeric) AS cap_min, round(percentile_cont(0.5) WITHIN GROUP (ORDER BY cap)::numeric) AS cap_med,
       round(max(cap)::numeric) AS cap_max
FROM m WHERE lauf >= 0.5 AND p_heiz > 0.5 AND cap IS NOT NULL AND p IS NOT NULL AND bin BETWEEN -14 AND 16
GROUP BY p, bin HAVING count(*) >= 180
ORDER BY bin, CASE p WHEN 'W25' THEN 1 WHEN 'VOR' THEN 2 ELSE 3 END;

\echo
\echo '=== 5. Stundenprofil NEU (seit NACHHER_AB) ==='
SELECT to_char(date_trunc('hour', t), 'DD.MM. HH24') AS stunde,
       round(avg(at)::numeric, 1) AS at, round(sum(lauf)::numeric) AS lauf_min,
       sum(starts) AS starts, round(avg(hz) FILTER (WHERE lauf >= 0.5)::numeric) AS hz,
       round(avg(cap)::numeric) AS cap, round(avg(hz_soll)::numeric) AS soll,
       round(avg(vl)::numeric, 1) AS vl, round(avg(ber_vl)::numeric, 1) AS ber_vl,
       round(avg(gm)::numeric) AS gm, round(avg(p_ww)::numeric, 2) AS ww,
       round(sum(ent)::numeric) AS ent_min
FROM m WHERE p = 'NEU' GROUP BY 1 ORDER BY min(t);

\echo
\echo '=== 6. Umstellungstag 07.12. 18 Uhr - 09.12. 06 Uhr: Deckel je Stunde (zum Pruefen der Grenzen) ==='
SELECT to_char(time_bucket(INTERVAL '1 hour', time), 'DD.MM. HH24') AS stunde,
       round(avg(aussentemp_bt1)::numeric, 1) AS at,
       min(hz_cap_regler) AS cap_min, max(hz_cap_regler) AS cap_max,
       round(avg(verdichterfrequenz) FILTER (WHERE verdichterfrequenz > 0)::numeric) AS hz,
       count(*) AS zeilen
FROM raw.wp WHERE time >= '2026-12-07 18:00' AND time < '2026-12-09 06:00'
GROUP BY 1 ORDER BY 1;

\echo
\echo '=== fertig ==='
SQL
