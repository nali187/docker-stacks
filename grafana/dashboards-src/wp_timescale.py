#!/usr/bin/env python3
"""
Erzeugt grafana/provisioning/dashboards/json/wp_timescale.json
(Dashboard "Wärmepumpe & Solar (TimescaleDB)").

Aufruf:  python3 grafana/dashboards-src/wp_timescale.py
Danach JSON committen; Grafana laedt es binnen 60 s neu.
"""
import json
from pathlib import Path

DS = {"type": "grafana-postgresql-datasource", "uid": "timescaledb-home"}
OUT = Path(__file__).resolve().parents[1] / "provisioning/dashboards/json/wp_timescale.json"

panels = []
_next_id = [1]
_y = [0]


def pid():
    _next_id[0] += 1
    return _next_id[0]


def target(sql, fmt="time_series", ref="A"):
    return {"refId": ref, "datasource": DS, "editorMode": "code",
            "rawQuery": True, "format": fmt, "rawSql": sql.strip()}


def row(title):
    panels.append({"id": pid(), "type": "row", "title": title, "collapsed": False,
                   "gridPos": {"h": 1, "w": 24, "x": 0, "y": _y[0]}, "panels": []})
    _y[0] += 1


def stat(title, sql, unit, x, w=4, h=4, decimals=1, thresholds=None):
    panels.append({
        "id": pid(), "type": "stat", "title": title, "datasource": DS,
        "gridPos": {"h": h, "w": w, "x": x, "y": _y[0]},
        "targets": [target(sql, "table")],
        "fieldConfig": {"defaults": {"unit": unit, "decimals": decimals,
                                     "thresholds": thresholds or {"mode": "absolute", "steps": [{"color": "blue", "value": None}]}},
                        "overrides": []},
        "options": {"reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
                    "colorMode": "value", "graphMode": "none", "textMode": "value"},
    })


def timeseries(title, targets, unit, h=8, w=24, x=0, bars=False, desc="", overrides=None, newline=True):
    custom = {"drawStyle": "bars" if bars else "line", "lineWidth": 1,
              "fillOpacity": 70 if bars else 10, "spanNulls": False, "showPoints": "never"}
    if bars:
        custom["barAlignment"] = 0
    panels.append({
        "id": pid(), "type": "timeseries", "title": title, "description": desc, "datasource": DS,
        "gridPos": {"h": h, "w": w, "x": x, "y": _y[0]},
        "targets": targets,
        "fieldConfig": {"defaults": {"unit": unit, "custom": custom}, "overrides": overrides or []},
        "options": {"legend": {"displayMode": "table", "placement": "bottom",
                               "calcs": ["mean", "max", "sum"] if bars else ["mean", "min", "max"]},
                    "tooltip": {"mode": "multi", "sort": "none"}},
    })
    if newline:
        _y[0] += h


# ---------------------------------------------------------------- Heute
HEUTE = "time_bucket('1 day', now(), 'Europe/Vienna')"
row("Heute (Stufe B)")
stat("Wärme WP", f"SELECT b_heizen_kwh + b_ww_kwh + b_enteisung_kwh FROM calc.v_wp_tag WHERE tag = {HEUTE}", "kwatth", 0)
stat("Strom WP", f"SELECT strom_kwh FROM calc.v_wp_tag WHERE tag = {HEUTE}", "kwatth", 4)
stat("COP WP", f"SELECT b_cop_wp FROM calc.v_wp_tag WHERE tag = {HEUTE}", "none", 8, decimals=2,
     thresholds={"mode": "absolute", "steps": [{"color": "red", "value": None}, {"color": "orange", "value": 2.5},
                                               {"color": "green", "value": 3.5}]})
stat("Arbeitszahl System (inkl. Pumpen)", f"SELECT b_az_system FROM calc.v_wp_tag WHERE tag = {HEUTE}", "none", 12, decimals=2)
stat("Abtau-Verlust", f"SELECT -b_enteisung_kwh / nullif(b_heizen_kwh, 0) FROM calc.v_wp_tag WHERE tag = {HEUTE}",
     "percentunit", 16)
stat("Verdichter-Starts", f"SELECT starts FROM calc.v_wp_tag WHERE tag = {HEUTE}", "none", 20, decimals=0)
_y[0] += 4

# ---------------------------------------------------------------- Leistung
row("Leistung")
timeseries("Wärme- und Stromleistung", [
    target("""
SELECT $__timeGroupAlias(bucket, $__interval),
       avg(b_heizen_kw + b_ww_kw + b_enteisung_kw) AS "Wärme WP (B)",
       avg(a_gesamt_kw)                            AS "Wärme alt (A)",
       avg(waerme_nibe_kw)                         AS "Wärme Nibe (Reg. 406)",
       avg(strom_kw)                               AS "Strom WP (2305)"
FROM calc.wp_1m WHERE $__timeFilter(bucket) GROUP BY 1 ORDER BY 1"""),
    target("""
SELECT $__timeGroupAlias(bucket, $__interval), avg(heizraum_kw) AS "Strom Heizraum (Shelly)"
FROM calc.heizraum_1m WHERE $__timeFilter(bucket) GROUP BY 1 ORDER BY 1""", ref="B"),
], "kwatt", desc="B = Wärme nur bei laufendem Verdichter bzw. Abtauung; A = alte Flux-Logik (inkl. Scheinwärme).")

timeseries("Temperaturen", [target("""
SELECT $__timeGroupAlias(time, $__interval),
       avg(vorlauf_bt12)       AS "Vorlauf BT12",
       avg(ruecklauf_bt3)      AS "Rücklauf BT3",
       avg(ext_vorlauf_bt25)   AS "ext. Vorlauf BT25",
       avg(ww_bt6)             AS "Warmwasser BT6",
       avg(aussentemp_bt1)     AS "Außen BT1",
       avg(aussenluft_bt28)    AS "Außenluft BT28"
FROM raw.wp WHERE $__timeFilter(time) GROUP BY 1 ORDER BY 1""")], "celsius", w=12, newline=False)

timeseries("Verdichter & Regler", [target("""
SELECT $__timeGroupAlias(time, $__interval),
       avg(verdichterfrequenz)      AS "Frequenz Ist",
       avg(verdichterfrequenz_soll) AS "Frequenz Soll",
       avg(hz_cap_regler)           AS "Hz-Cap Regler (5298)",
       max(enteisung) * 100         AS "Enteisung (100 = aktiv)"
FROM raw.wp WHERE $__timeFilter(time) GROUP BY 1 ORDER BY 1""")], "hertz", w=12, x=12)

timeseries("Kältekreis", [target("""
SELECT $__timeGroupAlias(time, $__interval),
       avg(sauggas_bt17 - niederdruck_bp8_dew) AS "Überhitzung (BT17 - BP8 dew)",
       avg(ueberhitzung_eev)                   AS "Überhitzung EEV (Nibe)",
       avg(niederdruck_bp8_dew)                AS "Verdampfung BP8 dew",
       avg(hochdruck_bp9_dew)                  AS "Kondensation BP9 dew",
       avg(heissgas_bt14)                      AS "Heißgas BT14"
FROM raw.wp WHERE $__timeFilter(time) GROUP BY 1 ORDER BY 1""")], "celsius")

# ---------------------------------------------------------------- Tage
row("Tageswerte")
timeseries("Tagesenergie (Stufe B)", [target("""
SELECT tag AS time,
       b_heizen_kwh    AS "Heizen",
       b_ww_kwh        AS "Warmwasser",
       b_enteisung_kwh AS "Abtauung",
       strom_kwh       AS "Strom WP",
       heizraum_kwh    AS "Strom Heizraum"
FROM calc.v_wp_tag WHERE $__timeFilter(tag) ORDER BY 1""")], "kwatth", bars=True, w=12, newline=False)

timeseries("COP je Tag: alt (A) vs. korrigiert (B)", [target("""
SELECT tag AS time,
       a_gesamt_kwh / nullif(strom_kwh, 0) AS "COP alt (A)",
       b_cop_wp                            AS "COP WP (B)",
       b_az_system                         AS "Arbeitszahl System (B, Shelly)"
FROM calc.v_wp_tag WHERE $__timeFilter(tag) ORDER BY 1""")], "none", w=12, x=12)

panels.append({
    "id": pid(), "type": "barchart", "title": "COP nach Außentemperatur: Mittel der Minuten (A) vs. Σ Wärme / Σ Strom (B)",
    "description": "A mittelt Minuten-COPs (verzerrt durch Teillast-/Startminuten). B ist energiegewichtet. Nur Bins mit >= 30 Heizminuten.",
    "datasource": DS, "gridPos": {"h": 9, "w": 24, "x": 0, "y": _y[0]},
    "targets": [target("""
SELECT floor(at_bt1)::int::text || ' °C' AS "Außentemperatur",
       avg(CASE WHEN strom_kw >= 0.1 AND a_heizen_kw > 0 THEN a_gesamt_kw / strom_kw END) AS "COP A (Mittel Minuten)",
       sum(b_heizen_kw + b_enteisung_kw)
         / nullif(sum(strom_kw) FILTER (WHERE b_heizen_kw > 0 OR b_enteisung_kw < 0), 0) AS "COP B (Σ/Σ)"
FROM calc.wp_1m
WHERE $__timeFilter(bucket) AND at_bt1 IS NOT NULL
GROUP BY floor(at_bt1)
HAVING count(*) FILTER (WHERE b_heizen_kw > 0) >= 30
ORDER BY floor(at_bt1)""", "table")],
    "fieldConfig": {"defaults": {"unit": "none", "decimals": 2}, "overrides": []},
    "options": {"xField": "Außentemperatur", "orientation": "vertical", "groupWidth": 0.7, "barWidth": 0.9,
                "showValue": "auto", "legend": {"displayMode": "list", "placement": "bottom"}},
})
_y[0] += 9

# ---------------------------------------------------------------- Plausibilitaet
row("Plausibilität")
timeseries("Fühler-Offset BT12 − BT3 bei stehendem Verdichter", [target("""
SELECT bucket AS time, offset_dt_k AS "ΔT bei Verdichter aus [K]"
FROM calc.v_wp_1h WHERE $__timeFilter(bucket) AND offset_n >= 30 ORDER BY 1""")], "celsius", w=12, newline=False,
           desc="Pumpe läuft, Verdichter steht, keine Abtauung: ΔT sollte ~0 sein. Abweichung = systematischer Fehler im COP.")

timeseries("Wärme-Gegencheck je Tag", [target("""
SELECT tag AS time,
       b_heizen_kwh + b_ww_kwh + b_enteisung_kwh AS "BF1 x ΔT (B)",
       waerme_nibe_kwh                           AS "Nibe Reg. 406",
       b_heizen_kwh                              AS "BF1 x ΔT nur Heizen (B)",
       nibe_waerme_heizen_kwh                    AS "Nibe-Zähler Heizen"
FROM calc.v_wp_tag WHERE $__timeFilter(tag) ORDER BY 1""")], "kwatth", bars=True, w=12, x=12)

# ---------------------------------------------------------------- Solar
row("Solar (UVR1611 – füllt sich nach Aktivierung der CMI)")
timeseries("Solar-Ladeleistung", [target("""
SELECT $__timeGroupAlias(bucket, $__interval),
       avg(a_k1_heizen_kw)    AS "K1 → Heizen",
       avg(a_k1_ww_kw)        AS "K1 → Warmwasser",
       avg(a_k2_kw)           AS "K2",
       avg(k1_ohne_ventil_kw) AS "K1 ohne Ventil (Prüfgröße, soll 0)"
FROM calc.solar_1m WHERE $__timeFilter(bucket) GROUP BY 1 ORDER BY 1""")], "kwatt")

dashboard = {
    "uid": "wp-timescale",
    "title": "Wärmepumpe & Solar (TimescaleDB)",
    "tags": ["timescaledb", "wärmepumpe", "provisioned"],
    "timezone": "Europe/Vienna",
    "editable": True,
    "graphTooltip": 1,
    "refresh": "1m",
    "time": {"from": "now-24h", "to": "now"},
    "schemaVersion": 39,
    "version": 1,
    "panels": panels,
}
OUT.parent.mkdir(parents=True, exist_ok=True)
OUT.write_text(json.dumps(dashboard, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
print(f"{OUT} geschrieben: {len(panels)} Elemente")
