# Auswertungen in TimescaleDB (Schema `calc`)

Grundlage: `timescaledb/sql/10_calc.sql`. Alle Energien in kWh, Leistungen in kW.

## Objekte

| Objekt | Art | Inhalt |
|---|---|---|
| `calc.wp_1m` | Continuous Aggregate | WP je Minute: Rohsignale (Mittel), Zählerstände (letzter Wert), Stufe A + B, Offset-Diagnose |
| `calc.wp_1h` | Continuous Aggregate (auf `wp_1m`) | WP je Stunde: Energien (Σ Minutenmittel / 60), Zähler |
| `calc.solar_1m` / `calc.solar_1h` | Continuous Aggregate | Solar K1/K2 (Stufe A), Prüfgröße `k1_ohne_ventil` – leer bis CMI aktiv |
| `calc.heizraum_1m` | Continuous Aggregate | Shelly Heizraum kW |
| `calc.heizraum_energie_1h` | Continuous Aggregate | Shelly-Zählerstände je Stunde |
| `calc.v_wp_cop_1m_a` | View | Minuten-COP wie Flux-Task 2.1 |
| `calc.v_wp_1h` | View | Stunde + Heizraum-kWh (Zählerdifferenz), Starts, Betriebsstunden, Offset |
| `calc.v_wp_tag` | View | Tageswerte in Ortszeit inkl. COP (B) und System-Arbeitszahl |

## Stufe A vs. Stufe B

| | Stufe A (alt, 1:1) | Stufe B (korrigiert) |
|---|---|---|
| Heizen | prio 30 und ΔT > 0 | prio 30, Verdichter läuft, keine Enteisung |
| WW | prio 20 und ΔT > 0 | prio 20, Verdichter läuft, keine Enteisung |
| Enteisung | jedes ΔT < 0 | `enteisung = 1` |
| Rest | (in Heizen/Gesamt enthalten) | `b_rest_kw`: Verdichter aus / andere Prio → Scheinwärme aus Fühler-Offset |
| COP je AT-Bin | Mittel der Minuten-COPs | Σ Wärme / Σ Strom |

Kontrolle: `b_heizen + b_ww + b_enteisung + b_rest = a_gesamt` (exakt, je Minute).

## Beispielabfragen (Grafana, PostgreSQL-Datasource)

**Tagesenergie (Balken), Ortszeit**
```sql
SELECT tag AS time, b_heizen_kwh AS "Heizen", b_ww_kwh AS "WW",
       b_enteisung_kwh AS "Enteisung", strom_kwh AS "Strom WP"
FROM calc.v_wp_tag
WHERE $__timeFilter(tag)
ORDER BY 1;
```

**COP nach Außentemperatur – Stufe A (alt) und B (richtig) nebeneinander**
```sql
SELECT floor(at_bt1)::int AS at_bin,
       avg(CASE WHEN strom_kw >= 0.1 AND a_heizen_kw > 0 THEN a_gesamt_kw / strom_kw END) AS cop_a_mittel_minuten,
       sum(b_heizen_kw + b_enteisung_kw) / nullif(sum(strom_kw) FILTER (WHERE b_heizen_kw > 0 OR b_enteisung_kw < 0), 0)
                                                                                     AS cop_b_summe,
       count(*) FILTER (WHERE b_heizen_kw > 0) AS minuten_heizen
FROM calc.wp_1m
WHERE $__timeFilter(bucket)
GROUP BY 1 HAVING count(*) FILTER (WHERE b_heizen_kw > 0) >= 30
ORDER BY 1;
```

**Fühler-Offset BT12/BT3 (sollte ≈ 0 K sein)**
```sql
SELECT bucket AS time, offset_dt_k AS "dT bei Verdichter aus [K]", offset_n AS "Stichproben"
FROM calc.v_wp_1h
WHERE $__timeFilter(bucket) AND offset_n >= 30
ORDER BY 1;
```

**Wärme-Gegencheck: BF1×ΔT vs. Nibe-Register 406 vs. Nibe-Wärmezähler**
```sql
SELECT tag AS time, b_heizen_kwh + b_ww_kwh + b_enteisung_kwh AS "BF1 x dT (B)",
       nibe_waerme_heizen_kwh AS "Nibe-Zaehler Heizen"
FROM calc.v_wp_tag WHERE $__timeFilter(tag) ORDER BY 1;
```
