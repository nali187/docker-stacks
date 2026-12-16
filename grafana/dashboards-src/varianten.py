#!/usr/bin/env python3
"""
Test-Dashboards fuer die Ueberarbeitung von "thermische Energie aktuell (TimescaleDB)".

Erzeugt im Ordner "Haustechnik (TimescaleDB)" (Dateien test_*.json):
  * "Test – Varianten je Panel"  : pro Thema eine (eingeklappte) Zeile,
                                   Original links/oben, Varianten A/B/C daneben
  * "Test – Übersicht" / "– Kältekreis" / "– Hydraulik" / "– Langzeit":
                                   Probe-Aufteilung in mehrere Dashboards (mit Links)

Das bestehende Dashboard bleibt unveraendert; Original-Panels werden aus
../provisioning/dashboards/json/thermische_energie.json kopiert.

Abgeleitete Kennzahlen stehen bewusst als SQL in den Panels (nicht in
timescaledb/sql/10_calc.sql), solange der Altdaten-Import laeuft. Was sich
bewaehrt, wandert spaeter in calc.*.

Aufruf:  python3 grafana/dashboards-src/varianten.py
"""
import copy
import json
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
JSON_DIR = HERE.parent / "provisioning/dashboards/json"
ORIGINAL = json.loads((JSON_DIR / "thermische_energie.json").read_text(encoding="utf-8"))
ORIG = {p["id"]: p for p in ORIGINAL["panels"]}

DS = {"type": "grafana-postgresql-datasource", "uid": "timescaledb-home"}
TZ = "Europe/Vienna"
IV = "($__interval_ms * INTERVAL '1 millisecond')"

# Hochdruck in bar (Ueberdruck), aus der Kondensationstemperatur BP9 berechnet: Die SMO S40 liefert
# den Hochdruck nur als Taupunkt-Temperatur. Saettigungskurve R290 (Propan), angepasst als
# ln(p_abs) = A - B / (T + 269.65). Gegenprobe an BP8 (dort gibt es bar und °C): mittlere
# Abweichung 0,03 bar ueber 7 Tage (2026-12-15) -> Kaeltemittel R290 bestaetigt.
HOCHDRUCK = "(exp(9.775034 - 2216.3694 / (hochdruck_bp9_dew + 269.65)) - 1.013)"

# Waermeleistung je 10-s-Zeile in kW (wie calc.wp_1m)
Q = "(volumenstrom_bf1 / 60.0 * 4.18 * (vorlauf_bt12 - ruecklauf_bt3))"
LAEUFT = "verdichterfrequenz > 0 AND coalesce(enteisung, 0) = 0"
# Notenteisung: Der Enteisungs-Index zaehlt normal langsam bis 10000, dann wird enteist.
# Bei einer Notenteisung springt er beim Start sofort auf 11000 (Beobachtung Paul,
# an den Daten 8.-15.12.2026 bestaetigt: Start-Index exakt 11000, normal 10000-10250).
NOT_INDEX = 11000

# Farben wie im Original
C = {"heizen": "light-orange", "ww": "light-red", "enteisung": "light-blue", "standby": "text",
     "k1_heizen": "super-light-green", "k1_ww": "yellow", "k2": "semi-dark-green", "at": "purple",
     "heizraum": "purple", "vl": "red", "rl": "blue", "soll": "light-yellow"}


# =========================================================================
# Bausteine
# =========================================================================
def target(sql, ref="A", fmt="table"):
    return {"refId": ref, "datasource": DS, "editorMode": "code", "format": fmt,
            "rawQuery": True, "rawSql": sql.strip()}


def ov(name, **props):
    """Override fuer eine Serie: ov('X', color='red', unit='kwatt', axis='right', ...)."""
    m = {"color": lambda v: ("color", {"mode": "fixed", "fixedColor": v}),
         "unit": lambda v: ("unit", v),
         "axis": lambda v: ("custom.axisPlacement", v),
         "label": lambda v: ("custom.axisLabel", v),
         "fill": lambda v: ("custom.fillOpacity", v),
         "width": lambda v: ("custom.lineWidth", v),
         "dash": lambda v: ("custom.lineStyle", {"fill": "dash", "dash": [10, 6]} if v else {"fill": "solid"}),
         "draw": lambda v: ("custom.drawStyle", v),
         "stack": lambda v: ("custom.stacking", {"mode": v, "group": "A"}),
         "hidden": lambda v: ("custom.hideFrom", {"legend": False, "tooltip": False, "viz": v}),
         "nolegend": lambda v: ("custom.hideFrom", {"legend": v, "tooltip": False, "viz": False}),
         "fillto": lambda v: ("custom.fillBelowTo", v),
         "points": lambda v: ("custom.showPoints", v),
         "decimals": lambda v: ("decimals", v),
         "min": lambda v: ("min", v), "max": lambda v: ("max", v),
         "name": lambda v: ("displayName", v),
         "thresholds": lambda v: ("thresholds", {"mode": "absolute", "steps": v}),
         "colormode": lambda v: ("color", {"mode": v}),
         "interp": lambda v: ("custom.lineInterpolation", v),
         "gradient": lambda v: ("custom.gradientMode", v),
         "tstyle": lambda v: ("custom.thresholdsStyle", {"mode": v})}
    return {"matcher": {"id": "byName", "options": name},
            "properties": [dict(zip(("id", "value"), m[k](v))) for k, v in props.items()]}


def steps(*pairs):
    """steps('red', None, 'green', 2) -> Grafana-Schwellen."""
    return [{"color": pairs[i], "value": pairs[i + 1]} for i in range(0, len(pairs), 2)]


def ts(title, targets, unit="none", desc="", overrides=(), bars=False, stack=False, fill=None,
       legend_calcs=("mean", "min", "max"), interval=None, time_from=None, decimals=None,
       min_=None, max_=None, step_line=False, legend="table", thresholds=None, tstyle="off",
       legend_placement="bottom"):
    custom = {"drawStyle": "bars" if bars else "line", "lineWidth": 1,
              "fillOpacity": fill if fill is not None else (80 if bars else 0),
              "showPoints": "never", "spanNulls": False, "lineInterpolation": "stepAfter" if step_line else "linear",
              "barAlignment": 1 if bars else 0, "barWidthFactor": 0.8,
              "stacking": {"mode": "normal" if stack else "none", "group": "A"},
              "axisPlacement": "auto", "thresholdsStyle": {"mode": tstyle}}
    d = {"unit": unit, "custom": custom, "color": {"mode": "palette-classic"}}
    if decimals is not None:
        d["decimals"] = decimals
    if min_ is not None:
        d["min"] = min_
    if max_ is not None:
        d["max"] = max_
    if thresholds:
        d["thresholds"] = {"mode": "absolute", "steps": thresholds}
    p = {"type": "timeseries", "title": title, "description": desc, "datasource": DS,
         "targets": targets, "fieldConfig": {"defaults": d, "overrides": list(overrides)},
         "options": {"legend": {"displayMode": legend, "placement": legend_placement, "showLegend": True,
                                "calcs": list(legend_calcs)},
                     "tooltip": {"mode": "multi", "sort": "none", "hideZeros": False}}}
    if interval:
        p["interval"] = interval
    if time_from:
        p["timeFrom"] = time_from
    return p


def stat(title, sql, unit="none", decimals=1, thresholds=None, desc="", color_mode="value",
         text_mode="value_and_name", value_size=None, title_size=None):
    return {"type": "stat", "title": title, "description": desc, "datasource": DS,
            "targets": [target(sql)],
            "fieldConfig": {"defaults": {"unit": unit, "decimals": decimals, "color": {"mode": "thresholds"},
                                         "thresholds": {"mode": "absolute",
                                                        "steps": thresholds or steps("text", None)}},
                            "overrides": []},
            "options": {"reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
                        "colorMode": color_mode, "graphMode": "none", "textMode": text_mode,
                        "justifyMode": "center", "orientation": "auto", "wideLayout": True,
                        "text": {k: v for k, v in (("valueSize", value_size), ("titleSize", title_size)) if v}}}


def text(title, md):
    return {"type": "text", "title": title, "options": {"mode": "markdown", "content": md.strip()}}


def timeline(title, targets, desc="", overrides=(), color=None, mappings=None, unit="none",
             min_=None, max_=None, row_height=0.85, show_value="never", interval=None, time_from=None):
    d = {"unit": unit, "custom": {"fillOpacity": 85, "lineWidth": 0},
         "color": color or {"mode": "thresholds"}}
    if mappings:
        d["mappings"] = mappings
    if min_ is not None:
        d["min"] = min_
    if max_ is not None:
        d["max"] = max_
    d["thresholds"] = {"mode": "absolute", "steps": steps("transparent", None)}
    p = {"type": "state-timeline", "title": title, "description": desc, "datasource": DS, "targets": targets,
         "fieldConfig": {"defaults": d, "overrides": list(overrides)},
         "options": {"mergeValues": True, "showValue": show_value, "alignValue": "left", "rowHeight": row_height,
                     "legend": {"showLegend": False, "displayMode": "list", "placement": "bottom"},
                     "tooltip": {"mode": "multi", "sort": "none"}}}
    if interval:
        p["interval"] = interval
    if time_from:
        p["timeFrom"] = time_from
    return p


def xy(title, sql, xunit, yunit, desc="", overrides=(), time_from=None, ymin=None):
    d = {"unit": yunit, "color": {"mode": "palette-classic"},
         "custom": {"show": "points", "pointSize": {"fixed": 4}, "pointShape": "circle", "pointStrokeWidth": 0,
                    "fillOpacity": 60, "axisPlacement": "auto", "lineWidth": 1, "lineStyle": {"fill": "solid"},
                    "hideFrom": {"legend": False, "tooltip": False, "viz": False}}}
    if ymin is not None:
        d["min"] = ymin
    p = {"type": "xychart", "title": title, "description": desc, "datasource": DS, "targets": [target(sql)],
         "fieldConfig": {"defaults": d, "overrides": list(overrides)},
         "options": {"mapping": "auto", "series": [{}],
                     "legend": {"showLegend": True, "displayMode": "list", "placement": "bottom", "calcs": []},
                     "tooltip": {"mode": "single", "sort": "none"}}}
    # x-Feld = erste Spalte; "byIndex" gibt es als Matcher in Grafana 13 nicht mehr -> byName
    xname = re.search(r'AS "([^"]+)"', sql).group(1)
    p["fieldConfig"]["overrides"].insert(0, {"matcher": {"id": "byName", "options": xname},
                                             "properties": [{"id": "unit", "value": xunit}]})
    if time_from:
        p["timeFrom"] = time_from
    return p


def barchart(title, sql, xfield, unit="none", desc="", overrides=(), stacking="none", decimals=None,
             time_from=None, thresholds=None, legend_right=False):
    d = {"unit": unit, "color": {"mode": "palette-classic"},
         "custom": {"fillOpacity": 85, "lineWidth": 0, "axisPlacement": "auto", "axisCenteredZero": False}}
    if decimals is not None:
        d["decimals"] = decimals
    if thresholds:
        d["thresholds"] = {"mode": "absolute", "steps": thresholds}
    p = {"type": "barchart", "title": title, "description": desc, "datasource": DS, "targets": [target(sql)],
         "fieldConfig": {"defaults": d, "overrides": list(overrides)},
         "options": {"xField": xfield, "orientation": "vertical", "stacking": stacking, "groupWidth": 0.75,
                     "barWidth": 0.9, "showValue": "never", "xTickLabelRotation": 0, "xTickLabelSpacing": 0,
                     "legend": {"displayMode": "table" if legend_right else "list",
                                "placement": "right" if legend_right else "bottom", "showLegend": True,
                                "calcs": ["sum"] if legend_right else []},
                     "tooltip": {"mode": "multi", "sort": "none"}}}
    if time_from:
        p["timeFrom"] = time_from
    return p


def table(title, sql, overrides=(), desc="", time_from=None):
    p = {"type": "table", "title": title, "description": desc, "datasource": DS, "targets": [target(sql)],
         "fieldConfig": {"defaults": {"custom": {"align": "auto", "cellOptions": {"type": "auto"}}},
                         "overrides": list(overrides)},
         "options": {"showHeader": True, "cellHeight": "sm", "footer": {"show": False}}}
    if time_from:
        p["timeFrom"] = time_from
    return p


def original(pid, title_suffix=""):
    p = copy.deepcopy(ORIG[pid])
    p["title"] = "Original: " + p["title"] + title_suffix
    p.pop("gridPos", None)
    return p


# =========================================================================
# SQL-Bausteine
# =========================================================================
def tage(sql_inner, cols, unit="day"):
    """Luecken auffuellen: generate_series ueber Zeitraum, LEFT JOIN Tageswerte."""
    return (f"SELECT g.p AS time, {cols}\n"
            f"FROM generate_series(time_bucket(INTERVAL '1 {unit}', $__timeFrom()::timestamptz, '{TZ}'),\n"
            f"                     $__timeTo()::timestamptz, INTERVAL '1 {unit}', '{TZ}') AS g(p)\n"
            f"LEFT JOIN (\n{sql_inner}\n) d ON d.p = g.p\nORDER BY 1")


def enteisungen(von="$__timeFrom()::timestamptz", bis="$__timeTo()::timestamptz"):
    """Enteisungs-Ereignisse aus raw.wp: Start, Ende, Typ (normal/Notenteisung), Kennwerte."""
    return f"""
WITH starts AS (
  SELECT time AS start
  FROM (SELECT time, enteisung, lag(enteisung) OVER (ORDER BY time) AS vorher
        FROM raw.wp
        WHERE time BETWEEN {von} - INTERVAL '1 hour' AND {bis}) x
  WHERE enteisung = 1 AND coalesce(vorher, 0) = 0 AND time >= {von}
), ev AS (
  SELECT s.start,
         coalesce(e.ende, s.start + INTERVAL '10 seconds') AS ende,
         j.idx_vorher, j.idx_start, m.at, m.waerme_kw, m.strom_kw
  FROM starts s
  CROSS JOIN LATERAL (SELECT min(time) AS ende FROM raw.wp w
                      WHERE w.time > s.start AND w.time < s.start + INTERVAL '2 hours'
                        AND coalesce(w.enteisung, 0) = 0) e
  CROSS JOIN LATERAL (SELECT (SELECT enteisung_index FROM raw.wp w
                              WHERE w.time < s.start AND w.time > s.start - INTERVAL '10 minutes'
                              ORDER BY w.time DESC LIMIT 1) AS idx_vorher,
                             (SELECT max(enteisung_index) FROM raw.wp w
                              WHERE w.time BETWEEN s.start AND s.start + INTERVAL '30 seconds') AS idx_start) j
  CROSS JOIN LATERAL (SELECT avg(aussentemp_bt1) AS at, avg({Q}) AS waerme_kw, avg(stromaufnahme) AS strom_kw
                      FROM raw.wp w
                      WHERE w.time >= s.start AND w.time < coalesce(e.ende, s.start + INTERVAL '10 seconds')) m
)
SELECT ev.*,
       CASE WHEN idx_start >= {NOT_INDEX} THEN 'Notenteisung' ELSE 'normal' END AS typ,
       extract(epoch FROM ende - start) / 60.0 AS dauer_min
FROM ev"""


ANNOTATIONS = [
    {"name": "Enteisung", "iconColor": "rgba(138, 184, 255, 0.5)", "typ": "normal"},
    {"name": "Notenteisung", "iconColor": "red", "typ": "Notenteisung"},
]


def annotations(enable=True):
    out = [{"builtIn": 1, "datasource": {"type": "grafana", "uid": "-- Grafana --"}, "enable": True,
            "hide": True, "iconColor": "rgba(0, 211, 255, 1)", "name": "Annotations & Alerts",
            "type": "dashboard"}]
    for a in ANNOTATIONS:
        sql = (f"SELECT start AS time, ende AS timeend,\n"
               f"  typ || ' (' || round(dauer_min::numeric, 1) || ' min, Index vorher ' || round(idx_vorher::numeric) || ')' AS text,\n"
               f"  typ AS tags\nFROM ({enteisungen()}) e\nWHERE typ = '{a['typ']}'")
        out.append({"name": a["name"], "datasource": DS, "enable": enable, "hide": False,
                    "iconColor": a["iconColor"], "target": target(sql, ref="Anno")})
    return out


# =========================================================================
# Panels: Energieverbrauch
# =========================================================================
STROM_MODI = f"""
  avg(CASE WHEN coalesce(enteisung, 0) = 0 AND verdichterfrequenz > 0 AND prio = 30 THEN stromaufnahme ELSE 0 END) AS "Heizen",
  avg(CASE WHEN coalesce(enteisung, 0) = 0 AND verdichterfrequenz > 0 AND prio = 20 THEN stromaufnahme ELSE 0 END) AS "Warmwasser",
  avg(CASE WHEN coalesce(enteisung, 0) = 1 THEN stromaufnahme ELSE 0 END) AS "Enteisung",
  avg(CASE WHEN coalesce(enteisung, 0) = 0 AND NOT (verdichterfrequenz > 0 AND prio IN (20, 30))
           THEN stromaufnahme ELSE 0 END) AS "Standby/sonst\""""

STROM_OV = [ov("Heizen", color=C["heizen"]), ov("Warmwasser", color=C["ww"]),
            ov("Enteisung", color=C["enteisung"]), ov("Standby/sonst", color="#808080")]


def strom_a(title="A: Stromleistung WP nach Betriebsart + Heizraum gesamt", legend_calcs=("mean", "min", "max"),
            legend_placement="bottom"):
    return ts(title, [
        target(f"SELECT time_bucket({IV}, time) AS time,{STROM_MODI}\n"
               f"FROM raw.wp WHERE $__timeFilter(time) GROUP BY 1 ORDER BY 1"),
        target(f"SELECT time_bucket({IV}, bucket) AS time, avg(heizraum_kw) AS \"Heizraum gesamt (Shelly)\"\n"
               f"FROM calc.heizraum_1m WHERE $__timeFilter(bucket) GROUP BY 1 ORDER BY 1", ref="B")],
        unit="kwatt", stack=True, fill=60, interval="1m", legend_calcs=legend_calcs,
        legend_placement=legend_placement,
        overrides=STROM_OV + [ov("Heizraum gesamt (Shelly)", color=C["heizraum"], stack="none", fill=0, width=2)],
        desc="Gestapelte Flächen = Stromaufnahme der WP (Reg. 2305) je Betriebsart. Lila Linie = ganzer Heizraum "
             "(Shelly, inkl. Pumpen). Der Abstand zwischen Fläche und Linie sind Pumpen & Nebenverbraucher.")


def strom_b():
    inner = (f"  SELECT time_bucket(INTERVAL '1 hour', time) AS p,{STROM_MODI}\n"
             f"  FROM raw.wp WHERE $__timeFilter(time) GROUP BY 1")
    return ts("B: Stromverbrauch je Stunde (kWh) nach Betriebsart", [
        target(f"SELECT p AS time, \"Heizen\", \"Warmwasser\", \"Enteisung\", \"Standby/sonst\"\nFROM (\n{inner}\n) s ORDER BY 1"),
        target("SELECT bucket AS time, heizraum_kwh AS \"Heizraum gesamt (Shelly)\"\n"
               "FROM calc.v_wp_1h WHERE $__timeFilter(bucket) ORDER BY 1", ref="B")],
        unit="kwatth", bars=True, stack=True, legend_calcs=("sum",), decimals=2,
        overrides=STROM_OV + [ov("Heizraum gesamt (Shelly)", color=C["heizraum"], stack="none", draw="line",
                                 fill=0, width=2, points="always")],
        desc="Stundenmittel der Leistung = kWh je Stunde. Summe in der Legende = Tagesverbrauch je Betriebsart.")


# =========================================================================
# Panels: Kaeltekreis
# =========================================================================
def kk_ueberhitzung():
    return ts("A: Überhitzung & Expansionsventil", [target(f"""
SELECT time_bucket({IV}, time) AS time,
  avg(sauggas_bt17 - niederdruck_bp8_dew) FILTER (WHERE {LAEUFT}) AS "Überhitzung BT17 − BP8",
  avg(ueberhitzung_eev) FILTER (WHERE {LAEUFT})                    AS "Überhitzung (Nibe)",
  avg(ueberhitzung_ref_eev) FILTER (WHERE {LAEUFT})                AS "Sollwert EEV",
  avg(oeffnung_eev) FILTER (WHERE {LAEUFT})                        AS "EEV-Öffnung (Rohwert)"
FROM raw.wp WHERE $__timeFilter(time) GROUP BY 1 ORDER BY 1""")],
        unit="kelvin", decimals=1, interval="30s",
        overrides=[ov("Sollwert EEV", color="green", dash=True, width=2),
                   ov("Überhitzung BT17 − BP8", color="orange", width=2),
                   ov("Überhitzung (Nibe)", color="light-orange"),
                   ov("EEV-Öffnung (Rohwert)", unit="none", axis="right", color="#8F8F8F", fill=10, min=0, decimals=0)],
        desc="Nur bei laufendem Verdichter, ohne Enteisung. Überhitzung = Sauggas BT17 − Verdampfungstemperatur "
             "(BP8 Taupunkt). Gute Regelung: Ist pendelt eng um den Sollwert. Dauerhaft zu hohe Überhitzung bei "
             "weit offenem Ventil = Hinweis auf Kältemittelmangel.")


def kk_kennzahlen(dt=True):
    dtz = (f'  avg(aussenluft_bt28 - niederdruck_bp8_dew) FILTER (WHERE {LAEUFT}) AS "Verdampfer-ΔT BT28 − BP8",\n'
           if dt else "")
    return ts("B: Unterkühlung, " + ("Verdampfer-ΔT, " if dt else "Heißgas-Überhitzung, ") + "Temperaturhub", [target(f"""
SELECT time_bucket({IV}, time) AS time,
  avg(hochdruck_bp9_dew - fluessigkeit_bt15) FILTER (WHERE {LAEUFT}) AS "Unterkühlung BP9 − BT15",
{dtz}
  avg(heissgas_bt14 - hochdruck_bp9_dew) FILTER (WHERE {LAEUFT})     AS "Heißgas-Überhitzung BT14 − BP9",
  avg(hochdruck_bp9_dew - niederdruck_bp8_dew) FILTER (WHERE {LAEUFT}) AS "Temperaturhub BP9 − BP8"
FROM raw.wp WHERE $__timeFilter(time) GROUP BY 1 ORDER BY 1""")],
        unit="kelvin", decimals=1, interval="30s",
        overrides=[ov("Unterkühlung BP9 − BT15", color="yellow", width=2),
                   ov("Verdampfer-ΔT BT28 − BP8", color="blue", width=2),
                   ov("Heißgas-Überhitzung BT14 − BP9", color="red"),
                   ov("Temperaturhub BP9 − BP8", color="purple", axis="right", dash=True)],
        desc="Unterkühlung (Kondensationstemp. − Flüssigkeitsleitung): zweiter Indikator für die Füllmenge, "
             "über Monate stabil = gut. Verdampfer-ΔT (Außenluft − Verdampfung): steigt bei gleicher Frequenz, "
             "wenn der Verdampfer vereist. Temperaturhub (rechts): bestimmt den theoretisch möglichen COP.")


def kk_guetegrad():
    return ts("C: Gütegrad = COP ÷ Carnot-COP", [target(f"""
SELECT time_bucket({IV}, time) AS time,
  sum({Q}) FILTER (WHERE {LAEUFT} AND stromaufnahme > 0.1)
    / nullif(sum(stromaufnahme) FILTER (WHERE {LAEUFT} AND stromaufnahme > 0.1), 0)
    / nullif(avg((hochdruck_bp9_dew + 273.15) / nullif(hochdruck_bp9_dew - niederdruck_bp8_dew, 0))
             FILTER (WHERE {LAEUFT} AND stromaufnahme > 0.1), 0)                  AS "Gütegrad Kältemittel",
  sum({Q}) FILTER (WHERE {LAEUFT} AND stromaufnahme > 0.1)
    / nullif(sum(stromaufnahme) FILTER (WHERE {LAEUFT} AND stromaufnahme > 0.1), 0) AS "COP",
  avg((hochdruck_bp9_dew + 273.15) / nullif(hochdruck_bp9_dew - niederdruck_bp8_dew, 0))
    FILTER (WHERE {LAEUFT} AND stromaufnahme > 0.1)                               AS "Carnot-COP",
  sum({Q}) FILTER (WHERE {LAEUFT} AND stromaufnahme > 0.1)
    / nullif(sum(stromaufnahme) FILTER (WHERE {LAEUFT} AND stromaufnahme > 0.1), 0)
    / nullif(avg((vorlauf_bt12 + 273.15) / nullif(vorlauf_bt12 - aussenluft_bt28, 0))
             FILTER (WHERE {LAEUFT} AND stromaufnahme > 0.1), 0)                  AS "Gütegrad Anlage",
  avg((vorlauf_bt12 + 273.15) / nullif(vorlauf_bt12 - aussenluft_bt28, 0))
    FILTER (WHERE {LAEUFT} AND stromaufnahme > 0.1)                               AS "Carnot-COP Anlage"
FROM (
  -- Spitzen > 100 % ausblenden: 10 min nach Verdichterstart und nach Enteisung ist die Waerme (Delta T Wasser)
  -- traege, der Strom nicht. Fenster beginnt 10 min vor dem Zeitraum, damit der Anfang richtig bewertet wird.
  -- Auch 10 min nach dem Wechsel Warmwasser <-> Heizen (prio aendert sich): Wasser im Kondensator hat noch
  -- die Temperatur der anderen Betriebsart.
  SELECT *, (max(CASE WHEN verdichterfrequenz > 0 AND coalesce(enteisung, 0) = 0 THEN 0 ELSE 1 END) OVER fe
             + CASE WHEN max(coalesce(prio, 0)) OVER fe <> min(coalesce(prio, 0)) OVER fe THEN 1 ELSE 0 END) AS stoerung
  FROM raw.wp
  WHERE time BETWEEN $__timeFrom()::timestamptz - INTERVAL '10 minutes' AND $__timeTo()::timestamptz
  WINDOW fe AS (ORDER BY time RANGE BETWEEN INTERVAL '10 minutes' PRECEDING AND CURRENT ROW)
) w WHERE $__timeFilter(time) AND stoerung = 0 GROUP BY 1 ORDER BY 1""")],
        unit="percentunit", decimals=2, interval="1m", min_=0, max_=1,
        overrides=[ov("Gütegrad Kältemittel", color="green", width=2, fill=15),
                   ov("Gütegrad Anlage", color="blue", width=2),
                   ov("Carnot-COP Anlage", unit="none", axis="right", color="#5A5A5A", dash=True, min=0, max=12),
                   ov("COP", unit="none", axis="right", color=C["heizen"], min=0, max=12),
                   ov("Carnot-COP", unit="none", axis="right", color="#8F8F8F", dash=True, min=0, max=12)],
        desc="Carnot-COP = T_Kond / (T_Kond − T_Verd) aus den Taupunkten BP9/BP8 (Kelvin). Der COP hängt stark "
             "von Außen- und Vorlauftemperatur ab, der Gütegrad kaum: Er zeigt, wie gut die Maschine selbst "
             "arbeitet. Fällt er über Monate bei vergleichbaren Bedingungen, ist das ein Verschleiß-/Füllmengen-"
             "Signal. Typisch 0,4–0,6. Nur Betrieb ohne Enteisung, ohne die ersten 10 min nach Start, Enteisung und Wechsel Warmwasser/Heizen. „Anlage“ rechnet mit Vorlauf BT12 und Außenluft BT28 "
             "statt mit den Kältemittel-Taupunkten und enthält damit auch die Verluste der Wärmetauscher "
             "(vereister/verschmutzter Verdampfer, Kondensator).")


def kk_verdichter():
    return ts("Verdichter, Lüfter, Inverter", [target(f"""
SELECT time_bucket({IV}, time) AS time,
  avg(verdichterfrequenz)      AS "Frequenz Ist",
  avg(verdichterfrequenz_soll) AS "Frequenz Soll",
  avg(hz_cap_regler)           AS "Hz-Cap Regler",
  avg(ventilator_upm)          AS "Lüfter",
  avg(temp_inverter)           AS "Inverter-Temp."
FROM raw.wp WHERE $__timeFilter(time) GROUP BY 1 ORDER BY 1""")],
        unit="hertz", interval="30s",
        overrides=[ov("Frequenz Ist", color="semi-dark-purple", width=2), ov("Frequenz Soll", color="purple", dash=True),
                   ov("Hz-Cap Regler", color="#8F8F8F", dash=True),
                   ov("Lüfter", unit="rotrpm", axis="right", color="light-blue"),
                   ov("Inverter-Temp.", unit="celsius", axis="right", color="orange")])


# =========================================================================
# Panels: Enteisung
# =========================================================================
def ent_index(dt=False):
    """dt=True: Verdampfer-ΔT (BT28 − BP8) statt Verdampfer BT16 – Vereisung direkt neben dem Index."""
    zusatz = (f'avg(aussenluft_bt28 - niederdruck_bp8_dew) FILTER (WHERE {LAEUFT}) AS "Verdampfer-ΔT BT28 − BP8"'
              if dt else 'avg(verdampfer_bt16)        AS "Verdampfer BT16"')
    titel = ("Enteisungs-Index, Enteisungsphasen und Verdampfer-ΔT" if dt
             else "A: Enteisungs-Index mit Schwelle 10 000 + Enteisungsphasen")
    return ts(titel, [target(f"""
SELECT time_bucket({IV}, time) AS time,
  max(enteisung_index)        AS "Enteisungs-Index",
  max(enteisung) * 12000      AS "Enteisung aktiv",
  avg(aussenluft_bt28)        AS "Außenluft BT28",
  {zusatz}
FROM raw.wp WHERE $__timeFilter(time) GROUP BY 1 ORDER BY 1""")],
        unit="none", decimals=0, interval="30s", min_=0, max_=12000, tstyle="dashed",
        thresholds=steps("transparent", None, "red", 10000),
        overrides=[ov("Enteisungs-Index", color="blue", width=2, interp="stepAfter"),
                   ov("Enteisung aktiv", color=C["enteisung"], fill=35, width=0, interp="stepAfter",
                      tstyle="off"),
                   ov("Außenluft BT28", unit="celsius", axis="right", color=C["at"], tstyle="off", decimals=1,
                      min=-25, max=25),
                   ov("Verdampfer BT16", unit="celsius", axis="right", color="light-purple", tstyle="off",
                      decimals=1, min=-25, max=25),
                   ov("Verdampfer-ΔT BT28 − BP8", unit="kelvin", axis="right", color="blue", width=2, tstyle="off",
                      decimals=1, min=0, max=15)],
        desc="Normal steigt der Index bei laufendem Verdichter langsam bis 10 000 (rote Linie), dann folgt die "
             "Enteisung (hellblaue Fläche) und der Index fällt auf 0. Eine Notenteisung erkennt man am senkrechten "
             f"Sprung auf {NOT_INDEX}. Zusätzlich markiert die Annotation „Notenteisung“ (rot) automatisch jeden Start, "
             f"bei dem der Index auf {NOT_INDEX} springt. Verdampfer-ΔT (Außenluft − Verdampfung, rechte Achse): "
             "kriecht es zwischen zwei Enteisungen bei gleicher Frequenz nach oben, setzt der Verdampfer Eis an.")


def ent_liste():
    return table("B: Enteisungen als Liste", f"""
SELECT start AS "Start", typ AS "Typ", dauer_min AS "Dauer",
       idx_vorher AS "Index vor Start", at AS "Außentemp.",
       waerme_kw * dauer_min / 60.0 AS "Wärme entzogen", strom_kw * dauer_min / 60.0 AS "Strom"
FROM ({enteisungen()}) e
ORDER BY start DESC""", overrides=[
        ov("Typ", **{}) | {"properties": [
            {"id": "custom.cellOptions", "value": {"type": "color-background", "mode": "basic"}},
            {"id": "mappings", "value": [{"type": "value", "options": {
                "Notenteisung": {"color": "red", "index": 0}, "normal": {"color": "transparent", "index": 1}}}]}]},
        ov("Dauer", unit="m", decimals=1), ov("Index vor Start", decimals=0),
        ov("Außentemp.", unit="celsius", decimals=1), ov("Wärme entzogen", unit="kwatth", decimals=2),
        ov("Strom", unit="kwatth", decimals=2), ov("Start", unit="dateTimeAsLocal")],
        desc=f"Typ „Notenteisung“ = Index springt beim Start auf {NOT_INDEX} (normal: langsam bis 10 000). "
             f"„Index vor Start“ zeigt, wie weit er normal schon gezählt hatte. Wärme entzogen = negative Wärme aus dem Heizkreis während der Enteisung.")


def ent_tage(time_from="30d"):
    inner = (f"  SELECT time_bucket(INTERVAL '1 day', start, '{TZ}') AS p,\n"
             f"         count(*) FILTER (WHERE typ = 'normal')       AS n_normal,\n"
             f"         count(*) FILTER (WHERE typ = 'Notenteisung') AS n_not,\n"
             f"         sum(dauer_min)                               AS dauer,\n"
             f"         avg(at)                                      AS at\n"
             f"  FROM ({enteisungen()}) e GROUP BY 1")
    return ts(f"C: Enteisungen je Tag ({time_from})", [target(tage(inner,
        'coalesce(n_normal, 0) AS "normal", coalesce(n_not, 0) AS "Notenteisung", '
        'dauer AS "Dauer gesamt", at AS "Außentemp. (Ø während Enteisung)"'))],
        unit="none", bars=True, stack=True, decimals=0, legend_calcs=("sum",), time_from=time_from,
        overrides=[ov("normal", color=C["enteisung"]), ov("Notenteisung", color="red"),
                   ov("Dauer gesamt", unit="m", axis="right", draw="line", stack="none", fill=0,
                      color="#8F8F8F", points="always"),
                   ov("Außentemp. (Ø während Enteisung)", unit="celsius", axis="right", draw="line",
                      stack="none", fill=0, color=C["at"], hidden=True)])


# =========================================================================
# Panels: Heizkreise
# =========================================================================
def hk(kreis, name):
    return ts(f"A: Heizkreis {name} – Soll/Ist, Spreizung, Mischer", [target(f"""
SELECT time_bucket({IV}, time) AS time,
  avg(ber_vorlauf)          AS "Vorlauf Soll",
  avg(vorlauf)              AS "Vorlauf Ist",
  avg(ruecklauf)            AS "Rücklauf",
  avg(vorlauf - ruecklauf)  AS "Spreizung",
  avg(mischer_signal)       AS "Mischer"
FROM raw.heizkreis WHERE $__timeFilter(time) AND kreis = '{kreis}' GROUP BY 1 ORDER BY 1""")],
        unit="celsius", decimals=1, interval="1m",
        overrides=[ov("Vorlauf Soll", color=C["soll"], dash=True, width=2),
                   ov("Vorlauf Ist", color=C["vl"], width=2, fillto="Vorlauf Soll", fill=25),
                   ov("Rücklauf", color=C["rl"]),
                   ov("Spreizung", unit="kelvin", axis="right", color="green", fill=10, min=0),
                   ov("Mischer", unit="none", axis="right", color="#8F8F8F", width=1, hidden=True)],
        desc="Rote Fläche zwischen Ist und Soll = Regelabweichung. Spreizung (rechts) = Vorlauf − Rücklauf; "
             "klein bei hohem Durchfluss. Mischer-Stellsignal ist ausgeblendet (Klick in der Legende zeigt es).")


def heizkurve(time_from="7d"):
    return xy(f"B: Tatsächliche Heizkurve ({time_from}, 15-min-Mittel)", f"""
SELECT avg(w.aussentemp_bt1)                                     AS "Außentemperatur",
       avg(h.vorlauf) FILTER (WHERE h.kreis = '2')               AS "FBH Vorlauf Ist",
       avg(h.ber_vorlauf) FILTER (WHERE h.kreis = '2')           AS "FBH Soll",
       avg(h.vorlauf) FILTER (WHERE h.kreis = '3')               AS "Radiatoren Vorlauf Ist",
       avg(h.ber_vorlauf) FILTER (WHERE h.kreis = '3')           AS "Radiatoren Soll"
FROM raw.heizkreis h
JOIN raw.wp w ON w.time = h.time
WHERE $__timeFilter(h.time) AND $__timeFilter(w.time)
GROUP BY time_bucket(INTERVAL '15 minutes', h.time)
HAVING avg(w.aussentemp_bt1) IS NOT NULL""", "celsius", "celsius", time_from=time_from,
        overrides=[ov("FBH Vorlauf Ist", color="orange"), ov("FBH Soll", color="light-yellow"),
                   ov("Radiatoren Vorlauf Ist", color="red"), ov("Radiatoren Soll", color="#FFB3B8")],
        desc="Jeder Punkt = 15 Minuten. x = Außentemperatur, y = Vorlauf. Liegt die Ist-Wolke über/unter der "
             "Soll-Linie, weicht der Kreis systematisch von der Heizkurve ab.")


# =========================================================================
# Panels: Puffer / FlexMaster / Solar (UVR1611)
# =========================================================================
def schichtung():
    return timeline("A: Schichtung Puffer & FlexMaster (Farbe = Temperatur)", [
        target(f"""
SELECT time_bucket(INTERVAL '10 minutes', time) AS time,
  round(avg(flexmaster_oben)::numeric, 0)  AS "Flex oben",
  round(avg(flexmaster_mitte)::numeric, 0) AS "Flex mitte",
  round(avg(flexmaster_unten)::numeric, 0) AS "Flex unten",
  round(avg(puffer_oben)::numeric, 0)      AS "Puffer oben",
  round(avg(puffer_mitte)::numeric, 0)     AS "Puffer mitte",
  round(avg(puffer_unten)::numeric, 0)     AS "Puffer unten"
FROM raw.uvr1611 WHERE $__timeFilter(time) GROUP BY 1 ORDER BY 1"""),
        target(f"""
SELECT time_bucket(INTERVAL '10 minutes', time) AS time, round(avg(ww_bt6)::numeric, 0) AS "Warmwasser BT6"
FROM raw.wp WHERE $__timeFilter(time) GROUP BY 1 ORDER BY 1""", ref="B")],
        unit="celsius", color={"mode": "continuous-BlYlRd"}, min_=20, max_=65, show_value="auto",
        desc="Jede Zeile ein Fühler, Farbe von blau (20 °C) bis rot (65 °C), 10-min-Mittel auf 1 °C gerundet. "
             "Man sieht, wann sich die Schichtung auflöst und wo Solar bzw. WP einspeisen.")


AN_AUS = [{"type": "value", "options": {"0": {"text": "aus", "color": "transparent", "index": 0},
                                        "1": {"text": "an", "color": "green", "index": 1}}},
          {"type": "range", "options": {"from": 0.5, "to": 1000, "result": {"text": "an", "color": "green", "index": 2}}}]


def pumpen():
    return timeline("B: Pumpen & Ventile", [target("""
SELECT time,
  pumpe_solar_1_digital        AS "Pumpe Solar 1 (A01)",
  ladepumpe_speicher_digital   AS "Pumpe Solar 1 nach WT (A07)",
  pumpe_solar_2_digital        AS "Pumpe Solar 2 (A02)",
  ladepumpe_flexmaster_digital AS "Ladepumpe FlexMaster (A06)",
  ventil_flexmaster_mitte      AS "Ventil Flex Mitte (A08)",
  ventil_flexmaster_oben       AS "Ventil Flex Oben (A09)"
FROM raw.uvr1611 WHERE $__timeFilter(time) ORDER BY 1"""),
        target(f"""
SELECT time_bucket(INTERVAL '1 minute', time) AS time,
  CASE WHEN max(verdichterfrequenz) > 0 THEN 1 ELSE 0 END AS "WP Verdichter",
  CASE WHEN max(prio) = 20 THEN 1 ELSE 0 END              AS "WP Warmwasser",
  max(coalesce(enteisung, 0))                              AS "WP Enteisung"
FROM raw.wp WHERE $__timeFilter(time) GROUP BY 1 ORDER BY 1""", ref="B")],
        mappings=AN_AUS, row_height=0.8,
        overrides=[{"matcher": {"id": "byName", "options": "WP Enteisung"},
                    "properties": [{"id": "mappings", "value": [{"type": "value", "options": {
                        "0": {"text": "aus", "color": "transparent", "index": 0},
                        "1": {"text": "Enteisung", "color": "light-blue", "index": 1}}}]}]}],
        desc="Grün = an. Unten zum Vergleich der Verdichter der Wärmepumpe.")


def puffer_flex():
    return ts("B: Ladung Puffer → FlexMaster", [target(f"""
SELECT time_bucket({IV}, time) AS time,
  avg(puffer_flexmaster_vl) AS "Puffer→Flex VL",
  avg(puffer_flexmaster_rl) AS "Puffer→Flex RL",
  avg(puffer_oben)          AS "Puffer oben",
  avg(flexmaster_mitte)     AS "Flex mitte",
  avg(flexmaster_oben)      AS "Flex oben"
FROM raw.uvr1611 WHERE $__timeFilter(time) GROUP BY 1 ORDER BY 1"""),
        target(f"""
SELECT time_bucket({IV}, bucket) AS time,
  avg(a_k1_heizen_kw) AS "Ladeleistung → Flex mitte",
  avg(a_k1_ww_kw)     AS "Ladeleistung → Flex oben"
FROM calc.solar_1m WHERE $__timeFilter(bucket) GROUP BY 1 ORDER BY 1""", ref="B")],
        unit="celsius", decimals=1, interval="1m",
        overrides=[ov("Puffer→Flex VL", color="red"), ov("Puffer→Flex RL", color="blue"),
                   ov("Puffer oben", color="light-red", dash=True), ov("Flex mitte", color="light-blue", dash=True),
                   ov("Flex oben", color="orange", dash=True),
                   ov("Ladeleistung → Flex mitte", unit="kwatt", axis="right", color=C["k1_heizen"], fill=40,
                      stack="normal", width=0),
                   ov("Ladeleistung → Flex oben", unit="kwatt", axis="right", color=C["k1_ww"], fill=40,
                      stack="normal", width=0)])


def solar_kombi():
    return ts("A: Solarfelder 1 + 2 gegen ihren Speicher", [target(f"""
SELECT time_bucket({IV}, time) AS time,
  avg(kollektor_1)                    AS "Kollektor 1 (Dach)",
  avg(kollektor_1_vl_nach_wt)         AS "K1 VL nach WT",
  avg(puffer_unten)                   AS "Puffer unten (Bezug K1)",
  avg(kollektor_2)                    AS "Kollektor 2 (Carport)",
  avg(flexmaster_unten)               AS "Flex unten (Bezug K2)"
FROM raw.uvr1611 WHERE $__timeFilter(time) GROUP BY 1 ORDER BY 1"""),
        target(f"""
SELECT time_bucket({IV}, bucket) AS time,
  avg(coalesce(a_k1_heizen_kw, 0) + coalesce(a_k1_ww_kw, 0)) AS "Leistung Puffer→Flex (K1)",
  avg(a_k2_kw)                                               AS "Leistung K2"
FROM calc.solar_1m WHERE $__timeFilter(bucket) GROUP BY 1 ORDER BY 1""", ref="B")],
        unit="celsius", decimals=1, interval="1m",
        overrides=[ov("Kollektor 1 (Dach)", color="orange", width=2), ov("K1 VL nach WT", color="light-red"),
                   ov("Puffer unten (Bezug K1)", color="orange", dash=True),
                   ov("Kollektor 2 (Carport)", color="green", width=2),
                   ov("Flex unten (Bezug K2)", color="green", dash=True),
                   ov("Leistung Puffer→Flex (K1)", unit="kwatt", axis="right", color=C["k1_heizen"], fill=30, width=0),
                   ov("Leistung K2", unit="kwatt", axis="right", color=C["k2"], fill=30, width=0)],
        desc="Volle Linie = Kollektor, gestrichelt = Speicherfühler, gegen den die Regelung vergleicht. "
             "Abstand Kollektor − Speicher = Antrieb für die Solarpumpe. Achtung: Für Feld 1 gibt es keinen "
             "eigenen Volumenstrom; die Leistung K1 ist die Ladung Puffer → FlexMaster (wie im alten Task 1.2).")


# =========================================================================
# Panels: COP
# =========================================================================
COP_SUMMEN = """
    sum(b_heizen_kw + b_ww_kw) / 60.0                                       AS w_ohne,
    sum(strom_kw * (1 - anteil_enteisung)) FILTER (WHERE anteil_verdichter > 0) / 60.0 AS s_ohne,
    sum(b_heizen_kw + b_ww_kw + b_enteisung_kw) / 60.0                      AS w_mit,
    sum(strom_kw) FILTER (WHERE anteil_verdichter > 0 OR anteil_enteisung > 0) / 60.0 AS s_mit,
    sum(strom_kw) / 60.0                                                    AS s_alles"""
COP_DESC = ("COP ohne Enteisung = Wärme Heizen+WW ÷ Strom in diesen Minuten (ohne Abtau-Anteil). "
            "COP mit Enteisung = inkl. der entzogenen Abtauwärme und des Abtaustroms. Beide energiegewichtet "
            "(Σ Wärme ÷ Σ Strom, Stufe B), nicht als Mittel von Minuten-COPs. Standby-Strom zählt nicht.")
COP_OV = [ov("ohne Enteisung", color="green"), ov("mit Enteisung", color="semi-dark-green")]
# Farbe nach Wert wie die Original-Balken (rot < 3, gelb 3–4, gruen >= 4); ohne Enteisung kraeftig, mit Enteisung blass
COP_STUFEN_ORIG = steps("red", None, "yellow", 3, "green", 4)


def _verlauf_stufen():
    """Annaeherung an Pauls Original (Balkenanzeige „Verlauf“, Schwellen rot / 3 gelb / 4 gruen, 0–6):
    unten rot, ab 1,5 weich nach Gelb (bei 3), dann weich nach Gruen (bei 4). Grafana-Zeitreihen koennen nur
    Schwellen, daher 0,1er-Stufen mit gemischten Farben."""
    rot, gelb, gruen = (0xF2, 0x49, 0x5C), (0xFA, 0xDE, 0x2A), (0x73, 0xBF, 0x69)
    def mix(a, b, t):
        return "#" + "".join(f"{round(a[i] + (b[i] - a[i]) * t):02X}" for i in range(3))
    out = [{"color": mix(rot, rot, 0), "value": None}]
    for i in range(1, 26):              # 1,6 .. 4,0
        v = round(1.5 + i / 10, 2)
        col = mix(rot, gelb, (v - 1.5) / 1.5) if v <= 3 else mix(gelb, gruen, min(1, v - 3))
        out.append({"color": col, "value": round(v - 0.05, 2)})
    return out


COP_VERLAUF = _verlauf_stufen()
# Paul 2026-12-16: Verlauf auf beiden Serien unuebersichtlich. Jetzt: „mit Enteisung“ = Hauptwert,
# „ohne Enteisung“ = graue Referenz. Zeitreihe: Balken + Linie; Balkendiagramm: nur „mit“ nach Wert gefaerbt.
# Verlauf wie die Original-Balken: Balken von unten nach oben rot -> gelb (ab 3) -> gruen (ab 4)
# Original = Balkenanzeige „gradient“ 0–6: weicher Uebergang rot -> gelb -> gruen. In der Zeitreihe nachgebaut mit
# stufenloser Farbskala Rot-Gelb-Gruen ueber 0–6 und Verlauf in der Hoehe (gradientMode scheme).
COP_OV_TAGE = [ov("mit Enteisung", colormode="thresholds", thresholds=COP_VERLAUF, fill=90, gradient="scheme"),
               ov("ohne Enteisung", draw="line", fill=0, color="#B0B0B0", width=2, points="always", dash=True)]
# Balkendiagramm kann keinen Hoehenverlauf: jeder Balken einfarbig nach Wert, gleiche Skala 0–6
# Balkendiagramm: einfarbig in der Farbe des Werts wie die Zahl im Original (rot < 3, gelb 3–4, gruen >= 4)
COP_OV_BINS = [ov("mit Enteisung", colormode="thresholds", thresholds=COP_STUFEN_ORIG, fill=90),
               ov("ohne Enteisung", color="#9A9A9A", fill=35)]


def cop_tage(time_from="30d"):
    inner = (f"  SELECT time_bucket(INTERVAL '1 day', bucket, '{TZ}') AS p, avg(at_bt1) AS at,{COP_SUMMEN}\n"
             f"  FROM calc.wp_1m WHERE $__timeFilter(bucket) GROUP BY 1")
    p = ts(f"A: COP je Tag ohne/mit Enteisung ({time_from})", [target(tage(inner,
        'w_mit / nullif(s_mit, 0) AS "mit Enteisung", w_ohne / nullif(s_ohne, 0) AS "ohne Enteisung", '
        'at AS "Außentemp. Ø"'))],
        unit="none", decimals=2, bars=True, fill=85, legend_calcs=(), legend="list", time_from=time_from,
        overrides=COP_OV_TAGE + [ov("Außentemp. Ø", unit="celsius", axis="right", draw="line", fill=0,
                                         color=C["at"], width=2, points="always", decimals=1)],
        desc=COP_DESC + " Balken = mit Enteisung (echter Wert), Farbverlauf wie im Original (rot bis 3, gelb 3–4, grün ab 4), graue Linie = ohne Enteisung; der Abstand ist der Enteisungsverlust. Lila = Tagesmittel Außentemperatur (rechte Achse).")
    # weiche Untergrenze 0: COP-Achse beginnt bei 0, die Temperatur-Achse rechts geht bei Frost dynamisch darunter
    p["fieldConfig"]["defaults"]["custom"]["axisSoftMin"] = 0
    return p


def cop_streu(time_from="1y"):
    return xy(f"B: Tages-COP über Außentemperatur ({time_from}, 1 Punkt = 1 Tag)", f"""
SELECT avg(at_bt1) AS "Außentemp. Ø",
       (sum(b_heizen_kw + b_ww_kw) / nullif(sum(strom_kw * (1 - anteil_enteisung)) FILTER (WHERE anteil_verdichter > 0), 0))
         AS "ohne Enteisung",
       (sum(b_heizen_kw + b_ww_kw + b_enteisung_kw)
         / nullif(sum(strom_kw) FILTER (WHERE anteil_verdichter > 0 OR anteil_enteisung > 0), 0)) AS "mit Enteisung"
FROM calc.wp_1m
WHERE $__timeFilter(bucket)
GROUP BY time_bucket(INTERVAL '1 day', bucket, '{TZ}')
HAVING sum(anteil_verdichter) >= 60""", "celsius", "none", time_from=time_from, ymin=0, overrides=COP_OV,
        desc="Die Wolke ist die Leistungskurve der Anlage. Über die Jahre verglichen zeigt sie, ob die WP bei "
             "gleicher Außentemperatur schlechter wird. Nur Tage mit ≥ 1 h Verdichterlaufzeit.")


def cop_bins(time_from=None, title_suffix=""):
    return barchart("C: COP je Außentemperatur, ohne/mit Enteisung" + title_suffix, f"""
SELECT floor(at_bt1)::int::text AS "Außentemperatur",
       sum(b_heizen_kw + b_ww_kw) / nullif(sum(strom_kw * (1 - anteil_enteisung)) FILTER (WHERE anteil_verdichter > 0), 0)
         AS "ohne Enteisung",
       sum(b_heizen_kw + b_ww_kw + b_enteisung_kw)
         / nullif(sum(strom_kw) FILTER (WHERE anteil_verdichter > 0 OR anteil_enteisung > 0), 0) AS "mit Enteisung",
       sum(anteil_verdichter) / 60.0 AS "Laufzeit"
FROM calc.wp_1m
WHERE $__timeFilter(bucket) AND at_bt1 IS NOT NULL
GROUP BY floor(at_bt1)
HAVING sum(anteil_verdichter) >= 30
ORDER BY floor(at_bt1)""", "Außentemperatur", unit="none", decimals=2, time_from=time_from,
        overrides=COP_OV_BINS + [ov("Außentemperatur", label="Außentemperatur °C"), ov("Laufzeit", unit="suffix: h", axis="right", color="#5794F2", fill=25, decimals=0)],
        desc=COP_DESC + " Farbiger Balken = mit Enteisung, mit Farbverlauf wie im Original (rot bis 3, gelb 3–4, grün ab 4); grauer Balken = ohne Enteisung. Blau = Verdichter-Laufzeit im Temperaturbereich (rechte Achse): zeigt, wie belastbar "
             "der Balken ist. Bins mit < 30 min Laufzeit werden weggelassen.")


def az_perioden():
    """Arbeitszahl (Waerme inkl. Enteisung / gesamter WP-Strom inkl. Standby) fuer feste Zeitraeume,
    unabhaengig vom Zeitraum oben (Paul 2026-12-16: Langzeit soll ohne Umstellen funktionieren)."""
    def az(cond):
        return (f"sum(b_heizen_kwh + b_ww_kwh + b_enteisung_kwh) FILTER (WHERE {cond})\n"
                f"         / nullif(sum(strom_kwh) FILTER (WHERE {cond}), 0)")
    saison = ("bucket >= make_timestamptz(extract(year FROM now() - INTERVAL '9 months')::int, 10, 1, 0, 0, 0, "
              f"'{TZ}')")
    spalten = [("bucket > now() - INTERVAL '7 days'", "7 Tage"), ("bucket > now() - INTERVAL '30 days'", "30 Tage"),
               (saison, "Heizsaison (ab 1.10.)"), ("bucket > now() - INTERVAL '365 days'", "12 Monate")]
    sql = ("SELECT " + ",\n       ".join(f'{az(c)} AS "{n}"' for c, n in spalten)
           + "\nFROM calc.wp_1h WHERE bucket > now() - INTERVAL '366 days'")
    return stat("Arbeitszahl WP (inkl. Enteisung und Standby)", sql, decimals=2,
                thresholds=steps("red", None, "orange", 2.5, "green", 3.5),
                desc="Wärme (Heizen + WW − Enteisung) ÷ gesamter WP-Strom inkl. Standby, aus calc.wp_1h. "
                     "Feste Zeiträume bis jetzt, unabhängig vom Zeitraum oben. Heizsaison ab 1. Oktober.")


def cop_stats():
    sql = (f"SELECT w_ohne / nullif(s_ohne, 0) AS \"COP ohne Enteisung\", w_mit / nullif(s_mit, 0) AS \"COP mit Enteisung\",\n"
           f"       w_mit / nullif(s_alles, 0) AS \"Arbeitszahl WP inkl. Standby\"\n"
           f"FROM (SELECT{COP_SUMMEN}\n  FROM calc.wp_1m WHERE $__timeFilter(bucket)) s")
    p = stat("Arbeitszahlen im gewählten Zeitraum", sql, decimals=2,
             thresholds=steps("red", None, "orange", 2.5, "green", 3.5), desc=COP_DESC)
    return p


# =========================================================================
# Panels: Tages-/Monatsleistung WP + Solar
# =========================================================================
def leistung_perioden(unit, time_from, title):
    wp = (f"    SELECT time_bucket(INTERVAL '1 {unit}', bucket, '{TZ}') AS p,\n"
          f"           sum(b_heizen_kwh) AS heizen, sum(b_ww_kwh) AS ww, sum(b_enteisung_kwh) AS ent,\n"
          f"           sum(strom_kwh) AS strom, avg(at_bt1) AS at\n"
          f"    FROM calc.wp_1h WHERE $__timeFilter(bucket) GROUP BY 1")
    so = (f"    SELECT time_bucket(INTERVAL '1 {unit}', bucket, '{TZ}') AS p,\n"
          f"           sum(a_k1_heizen_kwh) AS k1h, sum(a_k1_ww_kwh) AS k1w, sum(a_k2_kwh) AS k2\n"
          f"    FROM calc.solar_1h WHERE $__timeFilter(bucket) GROUP BY 1")
    inner = f"  SELECT w.p, w.heizen, w.ww, w.ent, w.strom, w.at, s.k1h, s.k1w, s.k2\n  FROM (\n{wp}\n  ) w\n  FULL JOIN (\n{so}\n  ) s USING (p)"
    inner = inner.replace("SELECT w.p,", "SELECT coalesce(w.p, s.p) AS p,")
    cols = ('coalesce(heizen, 0) AS "WP Heizen", coalesce(ww, 0) AS "WP Warmwasser", coalesce(k1h, 0) AS "Solar K1 Heizen", '
            'coalesce(k1w, 0) AS "Solar K1 WW", coalesce(k2, 0) AS "Solar K2", coalesce(ent, 0) AS "WP Enteisung", '
            'strom AS "Strom WP", at AS "Außentemp. Ø"')
    return ts(title, [target(tage(inner, cols, unit))], unit="kwatth", bars=True, stack=True, decimals=0,
              legend_calcs=("sum", "mean"), time_from=time_from,
              overrides=[ov("WP Heizen", color=C["heizen"]), ov("WP Warmwasser", color=C["ww"]),
                         ov("Solar K1 Heizen", color=C["k1_heizen"]), ov("Solar K1 WW", color=C["k1_ww"]),
                         ov("Solar K2", color=C["k2"]), ov("WP Enteisung", color=C["enteisung"]),
                         ov("Strom WP", draw="line", stack="none", fill=0, color="#8F8F8F", width=2,
                            points="always", dash=True),
                         ov("Außentemp. Ø", unit="celsius", axis="right", draw="line", stack="none", fill=0,
                            color=C["at"], width=2, decimals=1)],
              desc="Gestapelte Wärme nach Quelle (WP Stufe B, Solar wie alter Task). Die Enteisung ist negativ "
                   "und hängt unter der Nulllinie. Graue Linie = Strom WP, damit der Abstand zur Wärme den COP "
                   "sichtbar macht. Lila = mittlere Außentemperatur (rechts).")


# =========================================================================
# Panel: Schema (Canvas) Kaeltekreis + Hydraulik
# =========================================================================
class Canvas:
    def __init__(self, fs=1.0):
        self.fs = fs              # Schriftfaktor
        self.el = []
        self.n = 0
        self.fields = {}          # feldname -> (unit, decimals, thresholds)

    def _add(self, typ, x, y, w, h, config=None, bg=None, border=None, radius=0):
        self.n += 1
        e = {"type": typ, "name": f"E{self.n}", "constraint": {"horizontal": "left", "vertical": "top"},
             "placement": {"left": x, "top": y, "width": w, "height": h},
             "config": config or {}, "connections": [], "links": [],
             "background": {"color": {"fixed": bg or "transparent"}},
             "border": {"color": {"fixed": border or "transparent"}, "width": 1 if border else 0,
                        "radius": radius}}
        self.el.append(e)
        return e

    def box(self, x, y, w, h, label, bg, border="#8F8F8F", size=13, radius=6, valign="top"):
        return self._add("rectangle", x, y, w, h, bg=bg, border=border, radius=radius, config={
            "text": {"fixed": label, "mode": "fixed"}, "align": "center", "valign": valign,
            "color": {"fixed": "text"}, "size": round(size * self.fs)})

    def oval(self, x, y, w, h, label, bg, size=13):
        return self._add("ellipse", x, y, w, h, bg=bg, border="#8F8F8F", config={
            "text": {"fixed": label, "mode": "fixed"}, "align": "center", "valign": "middle",
            "color": {"fixed": "text"}, "size": round(size * self.fs)})

    def label(self, x, y, txt, w=130, size=11, align="left", color="#A0A0A0"):
        return self._add("text", x, y, w, round(16 * self.fs), config={
            "text": {"fixed": txt, "mode": "fixed"}, "align": align, "valign": "middle",
            "color": {"fixed": color}, "size": round(size * self.fs)})

    def value(self, x, y, field, w=90, size=15, align="left", colored=False):
        return self._add("metric-value", x, y, w, round(max(22, size * 1.4) * self.fs), config={
            "text": {"field": field, "fixed": "", "mode": "field"}, "align": align, "valign": "middle",
            "color": {"field": field, "fixed": "text"} if colored else {"fixed": "text"}, "size": round(size * self.fs)})

    def kv(self, x, y, txt, field, w=130, colored=False, size=15, align="left"):
        """Beschriftung + Wert darunter (fuer Felder unter einer Leitung: Beschriftung naeher an der Leitung)."""
        self.label(x, y, txt, w=w, align=align)
        self.value(x, y + round(15 * self.fs), field, w=w, size=size, colored=colored, align=align)

    def vk(self, x, y, txt, field, w=130, colored=False, size=15, align="left"):
        """Wert oben, Beschriftung darunter (fuer Felder ueber einer Leitung). y = Oberkante des Werts."""
        hv = round(max(22, size * 1.4) * self.fs)
        self.value(x, y, field, w=w, size=size, colored=colored, align=align)
        self.label(x, y + hv - 2, txt, w=w, align=align)

    def dreieck(self, x, y, d, color, a=34):
        """Pfeilspitze als Dreieck, Mittelpunkt genau auf der Leitung (x, y)."""
        e = self._add("triangle", x - a / 2, y - a / 2, a, a, bg=color)
        e["placement"]["rotation"] = {"r": 90, "l": 270, "u": 0, "d": 180}[d]
        return e

    def luefter(self, cx, cy, r, color="#C8C8C8"):
        """Ventilator-Symbol: Ring, Nabe, 3 Fluegel (gedrehte Ellipsen)."""
        import math
        self._add("ellipse", cx - r, cy - r, 2 * r, 2 * r, bg=color)          # Ring = 2 Kreise, ohne Rahmen
        self._add("ellipse", cx - r + 3, cy - r + 3, 2 * r - 6, 2 * r - 6, bg="#1F2A3A")
        lw, lh = r * 0.42, r * 0.78               # Fluegel: Breite x Laenge
        for wnk in (0, 120, 240):
            bx = cx + math.sin(math.radians(wnk)) * r * 0.45
            by = cy - math.cos(math.radians(wnk)) * r * 0.45
            e = self._add("ellipse", bx - lw / 2, by - lh / 2, lw, lh, bg=color)
            e["placement"]["rotation"] = wnk
        self._add("ellipse", cx - r * 0.2, cy - r * 0.2, r * 0.4, r * 0.4, bg=color)
        self._add("ellipse", cx - r * 0.1, cy - r * 0.1, r * 0.2, r * 0.2, bg="#22252B")

    def ecke(self, x, y, color, t=5):
        """Quadrat auf einem Leitungsknick, damit die Ecke sicher geschlossen aussieht."""
        self._add("rectangle", x - t / 2 - 0.5, y - t / 2 - 0.5, t + 1, t + 1, bg=color)

    def skalieren(self, W, H):
        """Alle Elemente auf Prozent-Platzierung (Constraint "scale") umstellen: das Schema fuellt dann
        das Panel in jeder Groesse aus. W/H = Groesse der Entwurfsflaeche in px."""
        for e in self.el:
            pl = e["placement"]
            x, y, w, h = pl["left"], pl["top"], pl["width"], pl["height"]
            e["constraint"] = {"horizontal": "scale", "vertical": "scale"}
            e["placement"] = {"left": round(x / W * 100, 3), "right": round((W - x - w) / W * 100, 3),
                              "top": round(y / H * 100, 3), "bottom": round((H - y - h) / H * 100, 3),
                              **({"rotation": pl["rotation"]} if pl.get("rotation") else {})}

    def hpipe(self, x1, x2, y, color, t=5):
        """Waagrechte Leitung, um t/2 verlaengert, damit Ecken mit senkrechten Leitungen geschlossen sind."""
        self._add("rectangle", min(x1, x2) - t / 2, y - t / 2, abs(x2 - x1) + t, t, bg=color)

    def vpipe(self, x, y1, y2, color, t=5):
        self._add("rectangle", x - t / 2, min(y1, y2) - t / 2, t, abs(y2 - y1) + t, bg=color)

    def arrow(self, x, y, d, color, size=13):
        a = size * 2
        self._add("text", x - a / 2, y - a / 2, a, a, config={
            "text": {"fixed": {"r": "▶", "l": "◀", "u": "▲", "d": "▼"}[d], "mode": "fixed"},
            "align": "center", "valign": "middle", "color": {"fixed": color}, "size": round(size * self.fs)})


HEISS, FLUESSIG, SAUG, ZWEIPH = "#E02F44", "#FF9830", "#5794F2", "#8AB8FF"
VL, RL, GLYKOL = "#F2495C", "#3274D9", "#73BFB8"


def schema_canvas(hydraulik=True):
    """Kaeltekreis links; mit hydraulik=True rechts die Wasserseite (Test 3), sonst rechts die Kennzahlen
    (Test 2, breites Format mit groesserer Schrift, damit es ueber die volle Panelbreite gut lesbar ist)."""
    c = Canvas(fs=1.0 if hydraulik else 1.3)
    vb = 110 if hydraulik else 160                     # Breite Verdampfer-Spalte
    # Hoehen: hydraulik braucht den hohen Kondensator (Anschluesse VL/RL bei y=170/440)
    B, U = (500, 580) if hydraulik else (400, 470)      # Unterkante Waermetauscher, untere Leitung
    # ------------------------------------------------ Kaeltekreis (links)
    c.label(20, 4, "KÄLTEKREIS (Ø der letzten 60 s im gewählten Zeitraum)", w=520, size=12, color="text")
    # Verdampfer (breiter, damit Beschriftung und Wert nicht ueberlappen)
    c.box(20, 110, vb + 10, B - 110, "Verdampfer", "rgba(87,148,242,0.15)")
    dy = (B - 190) // 5 if hydraulik else (B - 150) // 5
    for i, (lab, f, col) in enumerate([("Verdampfer BT16", "Verdampfer BT16", False),
                                       ("Außenluft BT28", "Außenluft BT28", False), ("Lüfter", "Lüfter", False),
                                       ("Enteisungs-Index", "Enteisungs-Index", False),
                                       ("Enteisung", "Enteisung", True)]):
        c.kv(28, 140 + i * dy, lab, f, w=vb, size=14, colored=col)
    # Verdichter
    ox = 285 if hydraulik else 315
    c.oval(ox, 40, 110, 90, "Verdichter", "rgba(184,119,217,0.2)")
    c.kv(ox + 120, 95, "Frequenz", "Frequenz Ist", w=90 if hydraulik else 130)
    c.kv(ox + 120, 135 if hydraulik else 145, "Inverter", "Inverter-Temp.", w=90 if hydraulik else 130)
    # Kondensator
    c.box(560, 110, 80, B - 110, "Konden-\nsator", "rgba(242,73,92,0.15)")
    # EEV
    c.box(300, U - 25, 80, 50, "EEV", "rgba(255,152,48,0.2)", valign="middle")
    c.kv(390, U - 45 if hydraulik else U - 62, "Öffnung", "EEV-Öffnung", w=80)
    # Leitungen: Sauggas Verdampfer oben -> Verdichter
    c.vpipe(80, 85, 110, SAUG); c.hpipe(80, ox, 85, SAUG); c.arrow(200, 85, "r", SAUG)
    c.kv(95, 40, "Sauggas BT17", "Sauggas BT17", w=100)
    c.kv(195 if hydraulik else 200, 40, "Niederdruck BP8" if hydraulik else "Niederdr. BP8", "Niederdruck BP8",
         w=90 if hydraulik else 110)
    # Heissgas Verdichter -> Kondensator oben
    c.hpipe(ox + 110, 600, 85, HEISS); c.vpipe(600, 85, 110, HEISS); c.arrow(520, 85, "r", HEISS)
    c.kv(500, 40, "Heißgas BT14", "Heißgas BT14", w=100 if hydraulik else 160)
    # Fluessigkeit Kondensator unten -> EEV
    c.vpipe(600, B, U, FLUESSIG); c.hpipe(380, 600, U, FLUESSIG); c.arrow(480, U, "l", FLUESSIG)
    c.kv(470, U + 12, "Flüssigkeit BT15", "Flüssigkeit BT15", w=120 if hydraulik else 170)
    # nach EEV (2-phasig) -> Verdampfer unten
    c.hpipe(80, 300, U, ZWEIPH); c.vpipe(80, B, U, ZWEIPH); c.arrow(190, U, "l", ZWEIPH)
    c.kv(100, U + 12, "Verdampfung BP8 (Taupunkt)", "Verdampfung BP8", w=190 if hydraulik else 300)
    # Kennzahlen: mit Hydraulik in der Mitte des Kreises, sonst rechts daneben
    kz = [("Überhitzung (Soll)", "Überhitzung", "Überhitzung Soll"),
          ("Unterkühlung", "Unterkühlung", None),
          ("Verdampfer-ΔT (BT28 − BP8)", "Verdampfer-ΔT", None),
          ("Heißgas-Überhitzung", "Heißgas-Überhitzung", None),
          ("Kondensation BP9 / Hub", "Kondensation BP9", "Temperaturhub"),
          ("COP aktuell / Carnot", "COP", "Carnot-COP"),
          ("Gütegrad", "Gütegrad", None),
          ("Wärme / Strom", "Wärmeleistung", "Stromaufnahme")]
    if hydraulik:   # eine Spalte in der Mitte des Kreises
        kx, ky, kw, kh = 160, 150, 380, 385
        pos = [(kx + 12, ky + 32 + i * 43, kw) for i in range(len(kz))]
        vs1, vs2 = 16, 14
    else:           # rechts daneben, 2 Spalten x 4 Zeilen (breites Format fuer volle Panelbreite)
        kx, ky, kw, kh = 700, 30, 1180, 520
        pos = [(kx + 20 + (i // 4) * 590, ky + 60 + (i % 4) * 115, 590) for i in range(len(kz))]
        vs1, vs2 = 22, 18
    c.box(kx, ky, kw, kh, "Kennzahlen (nur bei laufendem Verdichter)", "rgba(128,128,128,0.08)",
          border="#555555", size=12)
    for (lab, f1, f2), (x0, yy, cw) in zip(kz, pos):
        if hydraulik:
            c.label(x0, yy + 3, lab, w=cw - 200, size=12)
            c.value(x0 + cw - 197, yy, f1, w=90, size=vs1, colored=f1 in ("Überhitzung", "Gütegrad", "Unterkühlung"))
            if f2:
                c.value(x0 + cw - 107, yy, f2, w=90, size=vs2)
        else:       # Beschriftung oben, Werte gross darunter
            c.label(x0, yy, lab, w=cw - 40, size=13)
            c.value(x0, yy + 30, f1, w=200, size=vs1, colored=f1 in ("Überhitzung", "Gütegrad", "Unterkühlung"))
            if f2:
                c.value(x0 + 210, yy + 30, f2, w=200, size=vs2)
    if not hydraulik:
        c.skalieren(1900, 570)
        return c
    # ------------------------------------------------ Wasserseite / Hydraulik (rechts)
    c.label(690, 4, "HYDRAULIK", w=200, size=12, color="text")
    # WP-Kreis Kondensator -> Hydrobox -> FlexMaster
    c.hpipe(640, 1080, 170, VL); c.arrow(700, 170, "r", VL)
    # Ruecklauf unter dem Puffer durch zum FlexMaster-Boden
    c.hpipe(640, 860, 440, RL); c.vpipe(860, 440, 615, RL); c.hpipe(860, 1145, 615, RL)
    c.vpipe(1145, 580, 615, RL); c.arrow(700, 440, "l", RL)
    c.kv(650, 120, "Vorlauf BT12", "Vorlauf BT12", w=100)
    c.kv(650, 450, "Rücklauf BT3", "Rücklauf BT3", w=100)
    c.box(730, 230, 150, 150, "Hydrobox / Prio", "rgba(128,128,128,0.08)", border="#555555", size=12)
    c.kv(745, 255, "Betriebsart", "Betriebsart", w=130, colored=True)
    c.kv(745, 295, "Volumenstrom BF1", "Volumenstrom BF1", w=130)
    c.kv(745, 335, "Ladepumpe GP12", "Ladepumpe GP12", w=130)
    c.vpipe(805, 170, 230, VL); c.vpipe(805, 380, 440, RL)
    # Puffer
    c.box(905, 250, 120, 300, "Puffer 1000 l", "rgba(184,119,217,0.12)")
    c.kv(915, 290, "oben (E04)", "Puffer oben", w=100)
    c.kv(915, 380, "mitte (E05)", "Puffer mitte", w=100)
    c.kv(915, 470, "unten (E06)", "Puffer unten", w=100)
    # Solar 1 -> WT -> Puffer
    c.box(890, 30, 150, 60, "Kollektorfeld 1 (Dach)", "rgba(255,152,48,0.15)", size=11)
    c.value(905, 58, "Kollektor 1", w=120, size=16)
    c.vpipe(930, 90, 250, GLYKOL); c.vpipe(990, 90, 250, VL)
    c.kv(1000, 92, "VL nach WT", "K1 VL nach WT", w=80, size=13)
    c.kv(1000, 128, "Pumpe Solar 1", "Pumpe Solar 1", w=80, size=13, colored=True)
    # Puffer -> FlexMaster (Ladepumpe, Ventile)
    c.hpipe(1025, 1080, 290, VL); c.hpipe(1025, 1080, 520, RL)
    c.kv(1030, 530, "Ladepumpe A06", "Ladepumpe FlexMaster", w=80, size=13, colored=True)
    # FlexMaster
    c.box(1080, 120, 130, 460, "FlexMaster 800 l", "rgba(242,73,92,0.10)")
    c.kv(1090, 150, "Warmwasser BT6", "Warmwasser BT6", w=110)
    c.kv(1090, 200, "oben (E10)", "Flex oben", w=110)
    c.kv(1090, 300, "mitte (E11)", "Flex mitte", w=110)
    c.kv(1090, 400, "ext. Vorlauf BT25", "ext. Vorlauf BT25", w=110)
    c.kv(1090, 500, "unten (E14)", "Flex unten", w=110)
    # Solar 2 -> FlexMaster unten
    c.box(1100, 30, 150, 60, "Kollektorfeld 2 (Carport)", "rgba(115,191,105,0.15)", size=11)
    c.value(1115, 58, "Kollektor 2", w=120, size=16)
    c.vpipe(1235, 90, 560, GLYKOL); c.hpipe(1210, 1235, 560, GLYKOL)
    c.kv(1245, 520, "Pumpe Solar 2", "Pumpe Solar 2", w=90, size=13, colored=True)
    # Heizkreise
    for i, (name, kreis) in enumerate((("FBH (KS2)", "2"), ("Radiatoren (KS3)", "3"))):
        y0 = 130 + i * 170
        c.hpipe(1210, 1290, y0 + 40, VL); c.hpipe(1210, 1290, y0 + 110, RL)
        c.box(1290, y0, 200, 150, name, "rgba(128,128,128,0.08)", border="#555555", size=12)
        c.kv(1300, y0 + 22, "Vorlauf Ist", f"KS{kreis} Vorlauf", w=90)
        c.kv(1395, y0 + 22, "Soll", f"KS{kreis} Soll", w=90)
        c.kv(1300, y0 + 62, "Rücklauf", f"KS{kreis} Rücklauf", w=90)
        c.kv(1395, y0 + 62, "Mischer", f"KS{kreis} Mischer", w=90)
        c.kv(1300, y0 + 102, "Spreizung", f"KS{kreis} Spreizung", w=90)
    c.label(1345, 475, "Außentemperatur BT1", w=150, size=11)
    c.value(1345, 490, "Außentemperatur BT1", w=150, size=20)
    return c


def schema_kk():
    """Kaeltekreis allein (Test 2): Kreis in der Mitte, Werte dort, wo sie gemessen werden.
    Regeln (Paul, 2026-12-15):
      * Beschriftung steht immer naeher an der Leitung als der Wert, Abstand ober- und unterhalb gleich.
      * Die vier Zustaende (Sauggas, Heissgas, Fluessigkeit, Verdampfung) aussen an den vier Ecken,
        die Differenzen (Ueberhitzung, Heissgas-Ueberhitzung, Unterkuehlung) innen in den Ecken.
      * Verdichter, Frequenz, EEV-Oeffnung und EEV auf der Mittelachse MX, Pfeile buendig untereinander.
    Links Luft/Luefter am Verdampfer, rechts Vorlauf/Ruecklauf am Kondensator."""
    c = Canvas(fs=1.3)
    W, H, MX = 1900, 570, 950
    T, U = 95, 500                                  # obere / untere Leitung
    VX, KX = 700, 1200                              # Mitte Verdampfer / Kondensator
    BT, BB = 175, 425                               # Ober-/Unterkante Waermetauscher
    PT = 6                                          # Leitungsstaerke
    LUFT = "#73BF69"
    GAP = 14                                        # Leitung -> Beschriftung, oben und unten gleich
    lh = round(16 * c.fs)                           # Hoehe Beschriftungsfeld

    def hv(size):
        return round(max(22, size * 1.4) * c.fs)

    def unter(x, linie, txt, field, w=150, size=15, **kw):
        c.kv(x, linie + GAP, txt, field, w=w, size=size, **kw)

    def ueber(x, linie, txt, field, w=150, size=15, **kw):
        c.vk(x, linie - GAP - lh - hv(size) + 2, txt, field, w=w, size=size, **kw)

    # Keine Textfelder mehr (Paul 2026-12-15): links/rechts bleibt die Flaeche frei, damit der Kreis mittig bleibt.
    # Waermetauscher: Name oben, darunter die Temperatur im Waermetauscher, im Verdampfer der Ventilator
    ym = BT + 25
    # Verdampfer faerbt sich waehrend der Enteisung hellblau (Feld "Enteisung Status")
    v = c.box(VX - 65, BT, 130, BB - BT, "", "rgba(87,148,242,0.18)")
    v["background"]["color"] = {"field": "Enteisung Status", "fixed": "rgba(87,148,242,0.18)"}
    c.box(KX - 65, BT, 130, BB - BT, "", "rgba(242,73,92,0.18)")
    for x, txt in ((VX, "Verdampfer"), (KX, "Kondensator")):
        c._add("text", x - 65, ym - 15, 130, 30, config={"text": {"fixed": txt, "mode": "fixed"},
               "align": "center", "valign": "middle", "color": {"fixed": "text"}, "size": round(13 * c.fs)})
    c.kv(VX - 65, BT + 52, "Verdampfer BT16", "Verdampfer BT16", w=130, size=18, align="center")
    c.kv(KX - 65, BT + 52, "BP9 berechnet", "Kondensation BP9", w=130, size=18, align="center")
    c.luefter(VX, 340, 38)
    c.value(VX - 65, 384, "Lüfter", w=130, size=15, align="center")
    c.oval(MX - 70, T - 50, 140, 100, "Verdichter", "rgba(184,119,217,0.3)")
    c.box(MX - 50, U - 28, 100, 56, "EEV", "rgba(255,152,48,0.3)", valign="middle")
    # Kaeltekreis; nach links zeigende Dreiecke erscheinen in Grafana ~5 px nach rechts versetzt -> ausgleichen
    PL, PR, KORR = 825, 1075, 5
    c.vpipe(VX, T, BT, SAUG, PT); c.hpipe(VX, MX - 70, T, SAUG, PT); c.dreieck(PL, T, "r", SAUG)
    c.hpipe(MX + 70, KX, T, HEISS, PT); c.vpipe(KX, T, BT, HEISS, PT); c.dreieck(PR, T, "r", HEISS)
    c.vpipe(KX, BB, U, FLUESSIG, PT); c.hpipe(MX + 50, KX, U, FLUESSIG, PT); c.dreieck(PR - KORR, U, "l", FLUESSIG)
    c.hpipe(VX, MX - 50, U, ZWEIPH, PT); c.vpipe(VX, BB, U, ZWEIPH, PT); c.dreieck(PL - KORR, U, "l", ZWEIPH)
    c.ecke(VX, T, SAUG, PT); c.ecke(KX, T, HEISS, PT)
    # Druckgeber als Symbol an der senkrechten Saug- bzw. Heissgasleitung (Lage im Geraet nicht geprueft)
    yp = (T + BT) / 2 + 5
    for x, txt, col in ((VX, "Niederdruck BP8", SAUG), (KX, "Hochdruck BP9", HEISS)):
        # ohne Rahmen: Grafana zeichnet Rahmen ausserhalb der Box, das verschiebt den Kreis
        c._add("ellipse", x - 17, yp - 17, 34, 34, bg=col)
        e = c._add("ellipse", x - 13, yp - 13, 26, 26, bg="#22252B")
        e["config"] = {"text": {"fixed": "P", "mode": "fixed"}, "align": "center", "valign": "middle",
                       "color": {"fixed": "text"}, "size": round(12 * c.fs)}
    c.kv(VX - 205, yp - 25, "Niederdruck BP8", "Niederdruck BP8", w=180, align="right")
    c.kv(KX + 25, yp - 25, "Hochdruck BP9 (berechnet)", "Hochdruck BP9", w=230)
    c.ecke(KX, U, FLUESSIG, PT); c.ecke(VX, U, ZWEIPH, PT)
    # Enteisung: Hinweis links neben der Zweiphasen-Leitung (nur sichtbar, wenn aktiv), Index links am Verdampfer
    c._add("metric-value", VX - 215, 445, 195, 30, config={
        "text": {"field": "Enteisung Text", "fixed": "", "mode": "field"}, "align": "right", "valign": "middle",
        "color": {"field": "Enteisung Text", "fixed": "text"}, "size": round(16 * c.fs)})
    c.kv(VX - 215, BT + 10, "Enteisungs-Index", "Enteisungs-Index", w=140, align="right")
    # Zustaende aussen an den Ecken
    ueber(VX - 5, T, "Sauggas BT17", "Sauggas BT17")
    ueber(KX - 145, T, "Heißgas BT14", "Heißgas BT14", align="right")
    unter(KX - 145, U, "Flüssigkeit BT15", "Flüssigkeit BT15", align="right")
    unter(VX - 5, U, "Verdampfung BP8 (berechnet)", "Verdampfung BP8", w=220)
    # Differenzen innen in den Ecken
    unter(VX + 28, T, "Überhitzung (Soll)", "Überhitzung", w=170, colored=True)
    c.value(VX + 116, T + GAP + round(15 * c.fs), "Überhitzung Soll", w=80, size=13)
    unter(KX - 198, T, "Heißgas-Überh.", "Heißgas-Überhitzung", w=170, align="right")
    ueber(KX - 182, U, "Unterkühlung", "Unterkühlung", w=170, colored=True, align="right")
    ueber(VX + 28, U, "Hub BP9 − BP8", "Temperaturhub", w=170)
    # Mittelachse: Frequenz unter dem Verdichter, EEV-Oeffnung ueber dem EEV
    unter(MX - 75, T + 50, "Frequenz", "Frequenz Ist", size=18, align="center")
    ueber(MX - 75, U - 28, "EEV-Öffnung", "EEV-Öffnung", size=18, align="center")
    # Mitte: Leistung
    c.kv(MX - 160, 218, "Wärme", "Wärmeleistung", w=150, size=20, align="center")
    c.kv(MX + 10, 218, "Strom", "Stromaufnahme", w=150, size=20, align="center")
    c.kv(MX - 160, 280, "COP aktuell", "COP", w=150, size=24, align="center")
    c.kv(MX + 10, 280, "Volumenstrom BF1", "Volumenstrom BF1", w=150, size=20, align="center")
    c.kv(MX - 160, 348, "Gütegrad Kältem.", "Gütegrad", w=150, size=16, align="center", colored=True)
    c.kv(MX + 10, 348, "Gütegrad Anlage", "Gütegrad Anlage", w=150, size=16, align="center", colored=True)
    # Luftseite: Aussenluft als gruener Pfeil in den Verdampfer
    c.hpipe(480, VX - 90, 340, LUFT, 10); c.dreieck(VX - 82, 340, "r", LUFT, 36)   # Hoehe = Ventilator-Mitte
    ueber(480, 340, "Außenluft BT28", "Außenluft BT28", w=160)
    unter(480, 340, "Verdampfer-ΔT", "Verdampfer-ΔT", w=150)
    # Wasserseite: Vorlauf (raus) und Ruecklauf (rein) am Kondensator
    c.hpipe(KX + 65, 1430, 245, VL, PT); c.dreieck(1405, 245, "r", VL)
    ueber(KX + 75, 245, "Vorlauf BT12", "Vorlauf BT12", w=160)
    c.hpipe(KX + 65, 1430, 385, RL, PT); c.dreieck(1405 - KORR, 385, "l", RL)
    unter(KX + 75, 385, "Rücklauf BT3", "Rücklauf BT3", w=160)
    c.skalieren(W, H)
    return c


def schema_hy():
    """Hydraulik & Solar allein (Test 3), gleiche Gestaltung wie schema_kk() (Paul 2026-12-15).
    Topologie nach Plan „250306 Schema Heizung“: WP -> Hydrobox -> FlexMaster mitte (Anschluss 09), RL vom
    FlexMaster unten; Solar 1 (Dach) ueber Plattentauscher in den Puffer; Puffer -> FlexMaster ueber Ladepumpe A06
    und Umschaltventile oben/mitte, RL unten zurueck; Solar 2 (Carport) direkt in den Solartauscher des FlexMaster;
    Heizkreise FBH (KS2) und Radiatoren (KS3) aus dem FlexMaster.
    Regeln wie im Kaeltekreis: Beschriftung naeher an der Leitung als der Wert, Pfeile = Dreiecke."""
    c = Canvas(fs=1.3)
    W, H = 1900, 570
    PT, GAP = 6, 14
    GW, GK = "#D36BD6", "#5FD3E0"                   # Glykol warm (magenta) / kalt (cyan) wie im Plan
    lh = round(16 * c.fs)

    def hv(size):
        return round(max(22, size * 1.4) * c.fs)

    def unter(x, linie, txt, field, w=170, size=15, **kw):
        c.kv(x, linie + GAP, txt, field, w=w, size=size, **kw)

    def ueber(x, linie, txt, field, w=170, size=15, **kw):
        c.vk(x, linie - GAP - lh - hv(size) + 2, txt, field, w=w, size=size, **kw)

    def titel(x, y, w, txt, size=13):
        c._add("text", x, y, w, 30, config={"text": {"fixed": txt, "mode": "fixed"}, "align": "center",
               "valign": "middle", "color": {"fixed": "text"}, "size": round(size * c.fs)})

    PX0, PX1, PY0, PY1 = 600, 740, 100, 410          # Puffer
    FX0, FX1, FY0, FY1 = 1080, 1240, 60, 540          # FlexMaster
    VLW, RLW = 420, 490                               # WP-Vorlauf / -Ruecklauf
    SV, SR = 155, 330                                 # Solar 1 sekundaer VL / RL
    PFV, PFR = 155, 370                               # Puffer -> Flex VL / RL
    K2 = 500                                          # Solar 2 Glykol am FlexMaster

    # ---------------- Speicher
    c.box(PX0, PY0, PX1 - PX0, PY1 - PY0, "", "rgba(184,119,217,0.18)")
    titel(PX0, PY0 + 8, PX1 - PX0, "Puffer 1000 l")
    for i, (lab, f) in enumerate((("oben E04", "Puffer oben"), ("mitte E05", "Puffer mitte"), ("unten E06", "Puffer unten"))):
        c.kv(PX0 + 5, PY0 + 60 + i * 85, lab, f, w=PX1 - PX0 - 10, size=18, align="center")
    c.box(FX0, FY0, FX1 - FX0, FY1 - FY0, "", "rgba(242,73,92,0.14)")
    titel(FX0, FY0 + 8, FX1 - FX0, "FlexMaster 800 l")
    for i, (lab, f) in enumerate((("Warmwasser BT6", "Warmwasser BT6"), ("oben E10", "Flex oben"),
                                  ("mitte E11", "Flex mitte"), ("ext. Vorlauf BT25", "ext. Vorlauf BT25"),
                                  ("unten E14", "Flex unten"))):
        c.kv(FX0 + 5, FY0 + 55 + i * 90, lab, f, w=FX1 - FX0 - 10, size=18, align="center")

    # ---------------- Waermepumpe + Hydrobox (links unten)
    c.box(30, 370, 200, 180, "", "rgba(184,119,217,0.25)")
    titel(30, 376, 200, "Wärmepumpe")
    c.kv(38, 410, "Betriebsart", "Betriebsart", w=110, size=15, colored=True)
    c.kv(150, 410, "COP", "COP", w=72, size=15, align="right")
    c.kv(38, 475, "Wärme", "Wärmeleistung", w=90, size=15)
    c.kv(132, 475, "Strom", "Stromaufnahme", w=90, size=15, align="right")
    c.hpipe(230, FX0, VLW, VL, PT); c.dreieck(520, VLW, "r", VL); c.dreieck(1000, VLW, "r", VL)
    c.hpipe(230, FX0, RLW, RL, PT); c.dreieck(525, RLW, "l", RL); c.dreieck(1005, RLW, "l", RL)
    ueber(250, VLW, "Vorlauf BT12", "Vorlauf BT12", w=150)
    ueber(250, RLW, "Rücklauf BT3", "Rücklauf BT3", w=150)
    # Hydrobox: Pumpe GP12 und Durchfluss BF1 sitzen im Ruecklauf
    c._add("ellipse", 400 - 17, RLW - 17, 34, 34, bg=RL)
    e = c._add("ellipse", 400 - 13, RLW - 13, 26, 26, bg="#22252B")
    e["config"] = {"text": {"fixed": "▶", "mode": "fixed"}, "align": "center", "valign": "middle",
                   "color": {"fixed": "text"}, "size": round(10 * c.fs)}
    unter(250, RLW, "Hydrobox-Pumpe GP12", "Ladepumpe GP12", w=180)
    unter(440, RLW, "Durchfluss BF1", "Volumenstrom BF1", w=150)

    # ---------------- Solar 1 (Dach) ueber Plattentauscher in den Puffer
    c.box(30, 15, 330, 60, "", "rgba(211,107,214,0.20)")
    titel(30, 17, 200, "Kollektor 1 (Dach)", size=12)
    c.value(30, 42, "Kollektor 1", w=200, size=18, align="center")
    c.kv(230, 20, "Pumpe Solar 1", "Pumpe Solar 1", w=120, align="center", colored=True)
    c.vpipe(110, 75, 150, GW, PT); c.dreieck(110, 112, "d", GW)
    c.vpipe(150, 75, 150, GK, PT); c.dreieck(150, 112, "u", GK)
    c.kv(165, 88, "vor WT", "K1 VL vor WT", w=110)
    c.box(90, 150, 80, 36, "WT", "rgba(128,128,128,0.35)", valign="middle")
    c.hpipe(170, PX0, SV, VL, PT); c.dreieck(520, SV, "r", VL)
    ueber(330, SV, "Solar 1 nach WT", "K1 VL nach WT", w=170)
    c.hpipe(150, PX0, SR, RL, PT); c.vpipe(150, 186, SR, RL, PT); c.ecke(150, SR, RL, PT)
    c.dreieck(425, SR, "l", RL)
    ueber(250, SR, "Pumpe nach WT (A07)", "Pumpe Solar 1 nach WT", w=190, colored=True)

    # ---------------- Puffer -> FlexMaster
    c.hpipe(PX1, FX0, PFV, VL, PT); c.dreieck(800, PFV, "r", VL)
    ueber(760, PFV, "Puffer → Flex VL", "Puffer-Flex VL", w=170)
    unter(760, PFV, "Ladepumpe A06", "Ladepumpe FlexMaster", w=150, colored=True)
    unter(915, PFV, "Ventil oben | mitte", "Ventil Flex oben", w=150, align="right", colored=True)
    c.value(915, PFV + GAP + lh + hv(15) - 4, "Ventil Flex mitte", w=150, size=15, align="right", colored=True)
    c.hpipe(PX1, FX0, PFR, RL, PT); c.dreieck(805, PFR, "l", RL)
    ueber(760, PFR, "Flex → Puffer RL", "Puffer-Flex RL", w=170)
    ueber(930, PFR, "Durchfluss", "Puffer-Flex Volumenstrom", w=130, align="right")

    # ---------------- Solar 2 (Carport) direkt in den FlexMaster
    c.hpipe(FX1, 1310, K2 - 18, GW, PT); c.dreieck(1270, K2 - 18, "l", GW)
    c.hpipe(FX1, 1310, K2 + 18, GK, PT); c.dreieck(1275, K2 + 18, "r", GK)
    c.box(1310, K2 - 45, 200, 90, "", "rgba(211,107,214,0.20)")
    titel(1310, K2 - 42, 200, "Kollektor 2 (Carport)", size=12)
    c.value(1310, K2 - 15, "Kollektor 2", w=200, size=18, align="center")
    c.kv(1520, K2 - 48, "VL | RL", "Kollektor 2 VL", w=90)
    c.value(1520, K2 - 48 + round(15 * c.fs) + hv(15) - 4, "Kollektor 2 RL", w=90, size=15)
    c.kv(1620, K2 - 48, "Durchfluss", "Kollektor 2 Volumenstrom", w=120)
    c.kv(1750, K2 - 48, "Pumpe Solar 2", "Pumpe Solar 2", w=130, colored=True)

    # ---------------- Heizkreise aus dem FlexMaster
    for name, k, yv, yr in (("Fußbodenheizung KS2", "2", 100, 160), ("Radiatoren KS3", "3", 320, 380)):
        c.hpipe(FX1, 1520, yv, VL, PT); c.dreieck(1470, yv, "r", VL)
        c.hpipe(FX1, 1520, yr, RL, PT); c.dreieck(1475, yr, "l", RL)
        ueber(1270, yv, "Vorlauf Ist", f"KS{k} Vorlauf", w=110)
        ueber(1385, yv, "Soll", f"KS{k} Soll", w=90)
        unter(1270, yr, "Rücklauf", f"KS{k} Rücklauf", w=110)
        c.box(1520, yv - 30, 260, yr - yv + 60, "", "rgba(128,128,128,0.14)")
        titel(1520, yv - 26, 260, name)
        c.kv(1530, yv + 8, "Mischer", f"KS{k} Mischer", w=115, size=16, align="center")
        c.kv(1655, yv + 8, "Spreizung", f"KS{k} Spreizung", w=115, size=16, align="center")
    c.kv(1790, 10, "Außen BT1", "Außentemperatur BT1", w=110, size=18, align="right")
    c.skalieren(W, H)
    return c


def schema_panel(hydraulik=True):
    # hydraulik: True = altes Kombi-Schema (Varianten), False = Kaeltekreis (Test 2), "hy" = Hydraulik (Test 3)
    c = schema_hy() if hydraulik == "hy" else (schema_canvas(hydraulik) if hydraulik else schema_kk())
    last60 = ("FROM raw.wp WHERE $__timeFilter(time)\n"
              "  AND time > (SELECT max(time) FROM raw.wp WHERE $__timeFilter(time)) - INTERVAL '60 seconds'")
    wp = f"""
SELECT
  avg(verdampfer_bt16)  AS "Verdampfer BT16", avg(aussenluft_bt28) AS "Außenluft BT28",
  avg(ventilator_upm)   AS "Lüfter", max(enteisung_index) AS "Enteisungs-Index",
  max(coalesce(enteisung, 0)) AS "Enteisung",
  max(coalesce(enteisung, 0)) AS "Enteisung Status", max(coalesce(enteisung, 0)) AS "Enteisung Text",
  avg(verdichterfrequenz) AS "Frequenz Ist", avg(temp_inverter) AS "Inverter-Temp.",
  avg(oeffnung_eev) AS "EEV-Öffnung",
  avg(sauggas_bt17) AS "Sauggas BT17", avg(niederdruck_bp8) AS "Niederdruck BP8",
  avg(heissgas_bt14) AS "Heißgas BT14", avg(fluessigkeit_bt15) AS "Flüssigkeit BT15",
  avg(niederdruck_bp8_dew) AS "Verdampfung BP8", avg(hochdruck_bp9_dew) AS "Kondensation BP9",
  avg(sauggas_bt17 - niederdruck_bp8_dew) FILTER (WHERE {LAEUFT}) AS "Überhitzung",
  avg(ueberhitzung_ref_eev) FILTER (WHERE {LAEUFT})               AS "Überhitzung Soll",
  avg(hochdruck_bp9_dew - fluessigkeit_bt15) FILTER (WHERE {LAEUFT}) AS "Unterkühlung",
  avg(aussenluft_bt28 - niederdruck_bp8_dew) FILTER (WHERE {LAEUFT}) AS "Verdampfer-ΔT",
  avg(heissgas_bt14 - hochdruck_bp9_dew) FILTER (WHERE {LAEUFT})     AS "Heißgas-Überhitzung",
  avg(hochdruck_bp9_dew - niederdruck_bp8_dew) FILTER (WHERE {LAEUFT}) AS "Temperaturhub",
  sum({Q}) FILTER (WHERE {LAEUFT}) / nullif(sum(stromaufnahme) FILTER (WHERE {LAEUFT}), 0) AS "COP",
  avg((hochdruck_bp9_dew + 273.15) / nullif(hochdruck_bp9_dew - niederdruck_bp8_dew, 0)) FILTER (WHERE {LAEUFT}) AS "Carnot-COP",
  sum({Q}) FILTER (WHERE {LAEUFT}) / nullif(sum(stromaufnahme) FILTER (WHERE {LAEUFT}), 0)
    / nullif(avg((hochdruck_bp9_dew + 273.15) / nullif(hochdruck_bp9_dew - niederdruck_bp8_dew, 0)) FILTER (WHERE {LAEUFT}), 0) AS "Gütegrad",
  avg((vorlauf_bt12 + 273.15) / nullif(vorlauf_bt12 - aussenluft_bt28, 0)) FILTER (WHERE {LAEUFT}) AS "Carnot-COP Anlage",
  avg({HOCHDRUCK}) AS "Hochdruck BP9",
  sum({Q}) FILTER (WHERE {LAEUFT}) / nullif(sum(stromaufnahme) FILTER (WHERE {LAEUFT}), 0)
    / nullif(avg((vorlauf_bt12 + 273.15) / nullif(vorlauf_bt12 - aussenluft_bt28, 0)) FILTER (WHERE {LAEUFT}), 0) AS "Gütegrad Anlage",
  avg({Q}) AS "Wärmeleistung", avg(stromaufnahme) AS "Stromaufnahme",
  avg(vorlauf_bt12) AS "Vorlauf BT12", avg(ruecklauf_bt3) AS "Rücklauf BT3",
  CASE WHEN max(coalesce(enteisung, 0)) = 1 THEN 3 WHEN max(verdichterfrequenz) = 0 THEN 0
       WHEN max(prio) = 20 THEN 2 ELSE 1 END AS "Betriebsart",
  avg(volumenstrom_bf1) AS "Volumenstrom BF1", avg(ladepumpe_gp12) AS "Ladepumpe GP12",
  avg(ww_bt6) AS "Warmwasser BT6", avg(ext_vorlauf_bt25) AS "ext. Vorlauf BT25",
  avg(aussentemp_bt1) AS "Außentemperatur BT1"
{last60}"""
    hk = """
SELECT
  avg(vorlauf) FILTER (WHERE kreis = '2') AS "KS2 Vorlauf", avg(ber_vorlauf) FILTER (WHERE kreis = '2') AS "KS2 Soll",
  avg(ruecklauf) FILTER (WHERE kreis = '2') AS "KS2 Rücklauf", avg(mischer_signal) FILTER (WHERE kreis = '2') AS "KS2 Mischer",
  avg(vorlauf - ruecklauf) FILTER (WHERE kreis = '2') AS "KS2 Spreizung",
  avg(vorlauf) FILTER (WHERE kreis = '3') AS "KS3 Vorlauf", avg(ber_vorlauf) FILTER (WHERE kreis = '3') AS "KS3 Soll",
  avg(ruecklauf) FILTER (WHERE kreis = '3') AS "KS3 Rücklauf", avg(mischer_signal) FILTER (WHERE kreis = '3') AS "KS3 Mischer",
  avg(vorlauf - ruecklauf) FILTER (WHERE kreis = '3') AS "KS3 Spreizung"
FROM raw.heizkreis WHERE $__timeFilter(time)
  AND time > (SELECT max(time) FROM raw.heizkreis WHERE $__timeFilter(time)) - INTERVAL '60 seconds'"""
    uvr = """
SELECT puffer_oben AS "Puffer oben", puffer_mitte AS "Puffer mitte", puffer_unten AS "Puffer unten",
  kollektor_1 AS "Kollektor 1", kollektor_1_vl_nach_wt AS "K1 VL nach WT", pumpe_solar_1_digital AS "Pumpe Solar 1",
  ladepumpe_flexmaster_digital AS "Ladepumpe FlexMaster",
  flexmaster_oben AS "Flex oben", flexmaster_mitte AS "Flex mitte", flexmaster_unten AS "Flex unten",
  kollektor_2 AS "Kollektor 2", pumpe_solar_2_digital AS "Pumpe Solar 2",
  kollektor_1_vl_vor_wt AS "K1 VL vor WT", ladepumpe_speicher_digital AS "Pumpe Solar 1 nach WT",
  puffer_flexmaster_vl AS "Puffer-Flex VL", puffer_flexmaster_rl AS "Puffer-Flex RL",
  puffer_flexmaster_volumenstrom AS "Puffer-Flex Volumenstrom",
  ventil_flexmaster_oben AS "Ventil Flex oben", ventil_flexmaster_mitte AS "Ventil Flex mitte",
  kollektor_2_vl AS "Kollektor 2 VL", kollektor_2_rl AS "Kollektor 2 RL",
  kollektor_2_volumenstrom AS "Kollektor 2 Volumenstrom"
FROM raw.uvr1611 WHERE $__timeFilter(time) ORDER BY time DESC LIMIT 1"""
    targets = [target(wp)]
    if hydraulik:
        targets += [target(hk, ref="B"), target(uvr, ref="C")]

    temps = ["Verdampfer BT16", "Außenluft BT28", "Inverter-Temp.", "Sauggas BT17", "Heißgas BT14",
             "Flüssigkeit BT15", "Verdampfung BP8", "Kondensation BP9", "Vorlauf BT12", "Rücklauf BT3",
             "Warmwasser BT6", "ext. Vorlauf BT25", "Außentemperatur BT1", "Puffer oben", "Puffer mitte",
             "Puffer unten", "Kollektor 1", "K1 VL nach WT", "K1 VL vor WT", "Puffer-Flex VL", "Puffer-Flex RL",
             "Kollektor 2 VL", "Kollektor 2 RL", "Flex oben", "Flex mitte", "Flex unten", "Kollektor 2",
             "KS2 Vorlauf", "KS2 Soll", "KS2 Rücklauf", "KS3 Vorlauf", "KS3 Soll", "KS3 Rücklauf"]
    kelvin = ["Verdampfer-ΔT", "Heißgas-Überhitzung", "Temperaturhub", "Überhitzung Soll", "KS2 Spreizung",
              "KS3 Spreizung"]
    ovs = [ov(f, unit="celsius", decimals=1) for f in temps] + [ov(f, unit="kelvin", decimals=1) for f in kelvin]
    an_aus = [{"type": "value", "options": {"0": {"text": "aus", "color": "#8F8F8F", "index": 0},
                                            "1": {"text": "an", "color": "green", "index": 1}}}]
    ovs += [
        ov("Überhitzung", unit="kelvin", decimals=1, colormode="thresholds",
           thresholds=steps("red", None, "orange", 2, "green", 3, "orange", 9, "red", 12)),
        ov("Unterkühlung", unit="kelvin", decimals=1, colormode="thresholds",
           thresholds=steps("orange", None, "green", 1.5, "orange", 10)),
        ov("Gütegrad", unit="percentunit", decimals=0, colormode="thresholds",
           thresholds=steps("red", None, "orange", 0.35, "green", 0.45)),
        ov("Gütegrad Anlage", unit="percentunit", decimals=0, colormode="thresholds",
           thresholds=steps("red", None, "orange", 0.3, "green", 0.4)),
        ov("COP", decimals=2), ov("Carnot-COP", decimals=1), ov("Carnot-COP Anlage", decimals=1),
        ov("Wärmeleistung", unit="kwatt", decimals=1), ov("Stromaufnahme", unit="kwatt", decimals=2),
        ov("Frequenz Ist", unit="hertz", decimals=0), ov("Lüfter", unit="rotrpm", decimals=0),
        ov("EEV-Öffnung", unit="none", decimals=0), ov("Niederdruck BP8", unit="pressurebar", decimals=2),
        ov("Hochdruck BP9", unit="pressurebar", decimals=1),
        ov("Enteisungs-Index", decimals=0), ov("Volumenstrom BF1", unit="l/min", decimals=1),
        ov("Ladepumpe GP12", unit="percent", decimals=0),
        ov("KS2 Mischer", decimals=0), ov("KS3 Mischer", decimals=0)]
    ovs += [ov(f, unit="suffix: l/h", decimals=0) for f in ("Puffer-Flex Volumenstrom", "Kollektor 2 Volumenstrom")]
    for f in ("Ventil Flex oben", "Ventil Flex mitte"):
        ovs.append({"matcher": {"id": "byName", "options": f}, "properties": [
            {"id": "mappings", "value": [{"type": "value", "options": {
                "0": {"text": "zu", "color": "#8F8F8F", "index": 0}, "1": {"text": "offen", "color": "green", "index": 1}}},
                {"type": "range", "options": {"from": 0.5, "to": 1000, "result": {"text": "offen", "color": "green", "index": 2}}}]},
            {"id": "color", "value": {"mode": "thresholds"}}]})
    for f in ("Pumpe Solar 1", "Pumpe Solar 2", "Ladepumpe FlexMaster", "Pumpe Solar 1 nach WT"):
        ovs.append({"matcher": {"id": "byName", "options": f}, "properties": [
            {"id": "mappings", "value": an_aus}, {"id": "color", "value": {"mode": "thresholds"}}]})
    ovs.append({"matcher": {"id": "byName", "options": "Enteisung"}, "properties": [
        {"id": "mappings", "value": [{"type": "value", "options": {
            "0": {"text": "nein", "color": "#8F8F8F", "index": 0}, "1": {"text": "AKTIV", "color": "light-blue", "index": 1}}}]},
        {"id": "color", "value": {"mode": "thresholds"}}]})
    for f, aus, an in (("Enteisung Status", ("Verdampfer", "rgba(87,148,242,0.18)"), ("Enteisung", "rgba(138,184,255,0.8)")),
                       ("Enteisung Text", (" ", "transparent"), ("ENTEISUNG", "#8AB8FF"))):
        ovs.append({"matcher": {"id": "byName", "options": f}, "properties": [
            {"id": "mappings", "value": [{"type": "value", "options": {
                "0": {"text": aus[0], "color": aus[1], "index": 0}, "1": {"text": an[0], "color": an[1], "index": 1}}}]},
            {"id": "color", "value": {"mode": "thresholds"}}]})
    ovs.append({"matcher": {"id": "byName", "options": "Betriebsart"}, "properties": [
        {"id": "mappings", "value": [{"type": "value", "options": {
            "0": {"text": "Verdichter aus", "color": "#8F8F8F", "index": 0},
            "1": {"text": "Heizen", "color": "orange", "index": 1},
            "2": {"text": "Warmwasser", "color": "red", "index": 2},
            "3": {"text": "Enteisung", "color": "light-blue", "index": 3}}}]},
        {"id": "color", "value": {"mode": "thresholds"}}]})
    vorhanden = set(re.findall(r'AS "([^"]+)"', "\n".join(t["rawSql"] for t in targets)))
    ovs = [o for o in ovs if o["matcher"]["options"] in vorhanden]
    title = ("Schema Hydraulik & Solar" if hydraulik == "hy" else
             "A: Schema Kältekreis + Hydraulik" if hydraulik else "Schema Kältekreis")
    return {"type": "canvas", "title": title, "datasource": DS, "targets": targets,
            "description": "Werte = Mittel der letzten 60 s am Ende des gewählten Zeitraums (Solar: letzter "
                           "Minutenwert). Für einen bestimmten Moment den Zeitraum so wählen, dass er dort endet. "
                           "Kennzahlen nur bei laufendem Verdichter ohne Enteisung, sonst leer.",
            "fieldConfig": {"defaults": {"color": {"mode": "fixed", "fixedColor": "text"}, "noValue": "–",
                                         "thresholds": {"mode": "absolute", "steps": steps("text", None)}},
                            "overrides": ovs},
            "options": {"inlineEditing": False, "showAdvancedTypes": True, "panZoom": False,
                        "zoomToContent": hydraulik is True, "infinitePan": False,
                        "tooltip": {"mode": "single", "disableForOneClick": False},
                        "root": {"type": "frame", "name": "root", "elements": c.el,
                                 "background": {"color": {"fixed": "transparent"}},
                                 "border": {"color": {"fixed": "transparent"}},
                                 "constraint": {"horizontal": "left", "vertical": "top"}}}}


# =========================================================================
# Kacheln fuer die Uebersicht (folgen dem Zeitraum oben, Standard: heute)
# =========================================================================
KACHEL_WERT = 40                    # gleiche Schriftgroesse in allen Kacheln
KWH = "suffix: kWh"                 # fest kWh, Grafana soll nicht auf Wh/MWh umschalten
COP_STUFEN = steps("red", None, "orange", 2.5, "green", 3.5)
WP_ZEITRAUM = "FROM calc.v_wp_1h WHERE $__timeFilter(bucket)"


def kachel(title, sql, unit="none", decimals=1, thresholds=None, desc=""):
    """Nur der Wert (ohne Namen davor), einheitliche Groesse."""
    return stat(title, sql, unit, decimals, thresholds, desc, text_mode="value", value_size=KACHEL_WERT)


def kacheln_heute():
    ent = (f"SELECT count(*) FILTER (WHERE typ = 'normal') AS \"normal\", "
           f"count(*) FILTER (WHERE typ = 'Notenteisung') AS \"Not\"\n"
           f"FROM ({enteisungen()}) e")
    out = [
        kachel("Wärme WP", f"SELECT sum(b_heizen_kwh + b_ww_kwh + b_enteisung_kwh) AS \"Wärme\" {WP_ZEITRAUM}",
               KWH, 0, desc="Wärme der WP (Heizen + WW, abzüglich Enteisung) im gewählten Zeitraum."),
        kachel("Strom WP", f"SELECT sum(strom_kwh) AS \"Strom\" {WP_ZEITRAUM}", KWH, 1,
               desc="Stromaufnahme der WP (Reg. 2305) im gewählten Zeitraum."),
        kachel("COP", f"""SELECT w_mit / nullif(s_mit, 0) AS "COP"
FROM (SELECT{COP_SUMMEN}
  FROM calc.wp_1m WHERE $__timeFilter(bucket)) s""", decimals=2, thresholds=COP_STUFEN,
               desc="Mit Enteisung. " + COP_DESC),
        kachel("AZ System", f"SELECT sum(b_waerme_kwh) / nullif(sum(heizraum_kwh), 0) AS \"AZ\" {WP_ZEITRAUM}",
               decimals=2, thresholds=COP_STUFEN,
               desc="Arbeitszahl System = Wärme WP ÷ Strom des ganzen Heizraums (Shelly, inkl. Pumpen und Standby)."),
        kachel("Solar", "SELECT greatest(sum(coalesce(a_k1_heizen_kwh, 0) + coalesce(a_k1_ww_kwh, 0) + coalesce(a_k2_kwh, 0)), 0) "
                        "AS \"Solar\" FROM calc.solar_1h WHERE $__timeFilter(bucket)", KWH, 1,
               desc="Solarwärme K1 (Heizen + WW) und K2 im gewählten Zeitraum. Kleine negative Summen (Fühlerrauschen bei stehender Anlage) werden als 0 gezeigt."),
        stat("Enteisungen", ent, decimals=0, value_size=KACHEL_WERT, text_mode="value",
             desc=f"Weiß = normale Enteisungen, rot = Notenteisungen (Enteisungs-Index springt beim Start auf {NOT_INDEX})."),
        kachel("Starts", f"SELECT sum(starts) AS \"Starts\" {WP_ZEITRAUM}", decimals=0,
               desc="Verdichterstarts im gewählten Zeitraum."),
        kachel("Außentemp.", "SELECT aussentemp_bt1 AS \"BT1\" FROM raw.wp WHERE $__timeFilter(time) "
                             "AND aussentemp_bt1 IS NOT NULL ORDER BY time DESC LIMIT 1", "celsius", 1,
               desc="Letzter Wert BT1 im gewählten Zeitraum (heute: aktuell)."),
    ]
    out[5]["fieldConfig"]["overrides"] = [ov("Not", colormode="thresholds", thresholds=steps("red", None))]
    return out


# =========================================================================
# Vorschlaege statt "Waerme je Tag nach Quelle" auf der Uebersicht
# =========================================================================
BIS = "$__timeTo()::timestamptz"
TAG_GEWAEHLT = f"time_bucket(INTERVAL '1 day', {BIS} - INTERVAL '1 second', '{TZ}')"
SOLAR_TAG = ("SELECT time_bucket(INTERVAL '1 day', bucket, '{tz}') AS {col},\n"
             "         greatest(sum(coalesce(a_k1_heizen_kwh, 0) + coalesce(a_k1_ww_kwh, 0) + coalesce(a_k2_kwh, 0)), 0) AS solar\n"
             "  FROM calc.solar_1h WHERE bucket >= {von} AND bucket < {bis} GROUP BY 1")
WOCHENTAG = "(ARRAY['Mo','Di','Mi','Do','Fr','Sa','So'])[extract(isodow FROM {t} AT TIME ZONE '%s')::int]" % TZ


def balken(name, farbe):
    """Tabellenzelle mit Balken (Gauge) und Wert, Skala ab 0."""
    return {"matcher": {"id": "byName", "options": name},
            "properties": [{"id": "custom.cellOptions", "value": {"type": "gauge", "mode": "basic",
                                                                  "valueDisplayMode": "text"}},
                           {"id": "min", "value": 0}, {"id": "color", "value": {"mode": "fixed", "fixedColor": farbe}}]}


def tage_tabelle(tage=7):
    von = f"({TAG_GEWAEHLT} - INTERVAL '{tage - 1} days')"
    tag = WOCHENTAG.format(t="w.tag")
    sql = f"""WITH w AS (
  SELECT time_bucket(INTERVAL '1 day', bucket, '{TZ}') AS tag, avg(at_bt1) AS at,
         sum(b_heizen_kwh + b_ww_kwh + b_enteisung_kwh) AS waerme, sum(strom_kwh) AS strom,
         sum(b_waerme_kwh) / nullif(sum(heizraum_kwh), 0) AS az, sum(starts) AS starts, sum(minuten) AS minuten
  FROM calc.v_wp_1h WHERE bucket >= {von} AND bucket < {BIS} GROUP BY 1
), c AS (
  SELECT time_bucket(INTERVAL '1 day', bucket, '{TZ}') AS tag,{COP_SUMMEN}
  FROM calc.wp_1m WHERE bucket >= {von} AND bucket < {BIS} GROUP BY 1
), s AS (
  {SOLAR_TAG.format(tz=TZ, col="tag", von=von, bis=BIS)}
), e AS (
  SELECT time_bucket(INTERVAL '1 day', start, '{TZ}') AS tag,
         count(*) FILTER (WHERE typ = 'normal') AS normal, count(*) FILTER (WHERE typ = 'Notenteisung') AS nott
  FROM ({enteisungen(von, BIS)}) ev GROUP BY 1
)
SELECT {tag} || to_char(w.tag AT TIME ZONE '{TZ}', ' DD.MM.') || CASE WHEN w.minuten < 1380 THEN ' *' ELSE '' END AS "Tag",
       w.at AS "Außentemp. Ø", w.waerme AS "Wärme WP", w.strom AS "Strom WP",
       c.w_mit / nullif(c.s_mit, 0) AS "COP", w.az AS "AZ System", coalesce(s.solar, 0) AS "Solar",
       coalesce(e.normal, 0) AS "Enteisungen", coalesce(e.nott, 0) AS "Notenteisungen", w.starts AS "Starts"
FROM w LEFT JOIN c USING (tag) LEFT JOIN s USING (tag) LEFT JOIN e USING (tag)
ORDER BY w.tag DESC"""
    farbe = {"id": "custom.cellOptions", "value": {"type": "color-text"}}
    p = table(f"Letzte {tage} Tage", sql, desc=(
        "Eine Zeile je Tag, endet mit dem oben gewählten Tag. * = Tag noch nicht vollständig. "
        "Gleiche Kennzahlen wie die Kacheln. " + COP_DESC), overrides=[
        ov("Außentemp. Ø", unit="celsius", decimals=1),
        {"matcher": {"id": "byRegexp", "options": "Wärme WP|Strom WP|Solar"},
         "properties": [{"id": "unit", "value": "suffix: kWh"}, {"id": "decimals", "value": 0}]},
        balken("Wärme WP", C["heizen"]),
        balken("Solar", C["k1_heizen"]),
        {"matcher": {"id": "byRegexp", "options": "COP|AZ System"},
         "properties": [{"id": "decimals", "value": 2}, farbe,
                        {"id": "thresholds", "value": {"mode": "absolute", "steps": COP_STUFEN}}]},
        {"matcher": {"id": "byName", "options": "Notenteisungen"},
         "properties": [farbe, {"id": "thresholds", "value": {"mode": "absolute", "steps": steps("text", None, "red", 1)}}]},
    ])
    p["fieldConfig"]["defaults"]["custom"]["align"] = "center"
    return p


# =========================================================================
# Layout
# =========================================================================
class Dash:
    def __init__(self, uid, title, time_from, desc, tags=("timescaledb", "test"), refresh="1m", tz="browser",
                 time_to="now"):
        self.uid, self.title, self.time_from, self.time_to, self.desc = uid, title, time_from, time_to, desc
        self.tags, self.refresh, self.tz = list(tags), refresh, tz
        self.panels, self.y, self.x, self.rowh, self.id = [], 0, 0, 0, 0
        self.cur_row = None
        self.links = []
        self.annotations = annotations(False)

    def _id(self):
        self.id += 1
        return self.id

    def row(self, title, collapsed=False):
        self.newline()
        r = {"type": "row", "id": self._id(), "title": title, "collapsed": collapsed,
             "gridPos": {"h": 1, "w": 24, "x": 0, "y": self.y}, "panels": []}
        self.panels.append(r)
        self.cur_row = r if collapsed else None
        self.y += 1

    def add(self, p, w=24, h=9):
        if self.x + w > 24:
            self.newline()
        p = dict(p)
        p["id"] = self._id()
        p["gridPos"] = {"h": h, "w": w, "x": self.x, "y": self.y}
        (self.cur_row["panels"] if self.cur_row else self.panels).append(p)
        self.x += w
        self.rowh = max(self.rowh, h)
        if self.x >= 24:
            self.newline()
        return p

    def stack_right(self, left, left_wh, right):
        """links ein hohes Panel, rechts mehrere Panels uebereinander: right = [(panel, h), ...]."""
        self.newline()
        y0 = self.y
        self.add(left, w=left_wh[0], h=left_wh[1])
        self.x, self.y = 0, y0
        yy = y0
        for q, h in right:
            q = dict(q)
            q["id"] = self._id()
            q["gridPos"] = {"h": h, "w": 24 - left_wh[0], "x": left_wh[0], "y": yy}
            self.panels.append(q)
            yy += h
        self.y, self.x, self.rowh = max(y0 + left_wh[1], yy), 0, 0

    def newline(self):
        if self.x:
            self.y += self.rowh
        self.x, self.rowh = 0, 0

    def json(self):
        self.newline()
        return {"uid": self.uid, "title": self.title, "description": self.desc, "tags": self.tags,
                "editable": True, "graphTooltip": 1, "timezone": self.tz, "refresh": self.refresh,
                "time": {"from": self.time_from, "to": self.time_to}, "fiscalYearStartMonth": 0, "liveNow": False,
                "timepicker": {}, "templating": {"list": []}, "links": self.links,
                "annotations": {"list": self.annotations}, "schemaVersion": 41, "version": 1,
                "panels": self.panels}


def write(d, fname):
    j = d.json()
    (JSON_DIR / fname).write_text(json.dumps(j, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    n = sum(1 for p in j["panels"] if p["type"] != "row") + sum(len(p.get("panels", [])) for p in j["panels"])
    print(f"{fname}: {n} Panels")


# =========================================================================
# Dashboard 1: Varianten je Panel
# =========================================================================
def varianten():
    d = Dash("test-varianten", "Test – Varianten je Panel", "now/d",
             "Original und Varianten je Thema nebeneinander. Generiert von grafana/dashboards-src/varianten.py.",
             time_to="now/d")
    d.links = [{"title": "Test-Dashboards", "type": "dashboards", "tags": ["test"], "asDropdown": True,
                "includeVars": False, "keepTime": True}]
    d.annotations = annotations(False)
    d.add(text("So bewerten", f"""
**Original** = 1:1 aus dem bestehenden Dashboard, **A/B/C** = Varianten. Alle Zeilen sind eingeklappt, damit der Pi
nur die geöffnete Zeile rechnet. Rückmeldung am einfachsten als *Thema: Variante + was fehlt/stört*,
z. B. „Enteisung: A + C, B weg“.

* Zeitraum oben gilt für alle Panels ohne eigenen Zeitraum (steht dann im Titel, z. B. „30d“).
* Annotationen **Enteisung / Notenteisung** oben ein-/ausschaltbar (Notenteisung = Index springt beim Start
  auf {NOT_INDEX}).
* Solar/Puffer bleiben leer, bis die CMI in telegraf-haus läuft. Langzeit-Panels füllen sich mit dem Altdaten-Import.
"""), h=6)

    d.row("1 · Energieverbrauch WP", collapsed=True)
    d.add(original(45), w=24, h=7)
    d.add(strom_a(), w=12, h=10)
    d.add(strom_b(), w=12, h=10)

    d.row("2 · Kältekreis (statt „Niederdruck BP8“ / „Sauggas − BP8 dew“)", collapsed=True)
    d.add(original(44), w=12, h=8)
    d.add(original(43), w=12, h=8)
    d.add(kk_ueberhitzung(), w=12, h=10)
    d.add(kk_kennzahlen(), w=12, h=10)
    d.add(kk_guetegrad(), w=24, h=9)

    d.row("3 · Enteisung", collapsed=True)
    d.add(original(42), w=12, h=10)
    d.add(ent_index(), w=12, h=10)
    d.add(ent_liste(), w=12, h=10)
    d.add(ent_tage(), w=12, h=10)

    d.row("4 · Heizkreise FBH / Radiatoren", collapsed=True)
    d.add(original(10), w=12, h=9)
    d.add(original(11), w=12, h=9)
    d.add(hk("2", "FBH"), w=12, h=9)
    d.add(hk("3", "Radiatoren"), w=12, h=9)
    d.add(heizkurve(), w=24, h=10)

    d.row("5 · Puffer / FlexMaster", collapsed=True)
    d.add(original(25), w=12, h=9)
    d.add(original(9), w=12, h=9)
    d.add(schichtung(), w=24, h=8)
    d.add(puffer_flex(), w=12, h=9)
    d.add(pumpen(), w=12, h=9)

    d.row("6 · Solar", collapsed=True)
    d.add(original(23), w=12, h=9)
    d.add(original(24), w=12, h=9)
    d.add(solar_kombi(), w=24, h=10)

    d.row("7 · COP", collapsed=True)
    d.add(original(4), w=12, h=8)
    d.add(original(20), w=12, h=8)
    d.add(cop_stats(), w=24, h=4)
    d.add(cop_bins(), w=12, h=10)
    d.add(cop_tage(), w=12, h=10)
    d.add(cop_streu(), w=24, h=10)

    d.row("8 · Leistung je Tag / Monat (WP + Solar)", collapsed=True)
    d.add(original(30), w=12, h=10)
    d.add(leistung_perioden("day", "30d", "A: Wärme je Tag nach Quelle (30d)"), w=12, h=10)
    d.add(original(38), w=12, h=12)
    d.add(leistung_perioden("month", "1y", "B: Wärme je Monat nach Quelle (1y)"), w=12, h=12)

    d.row("9 · Schema", collapsed=True)
    d.add(original(47), w=24, h=16)
    d.add(schema_panel(True), w=24, h=22)

    # Annotationen nur auf das Enteisungs-Panel A beziehen
    ent_a = [p for r in d.panels if r["type"] == "row" for p in r["panels"] if p["title"].startswith("A: Enteisungs-Index")]
    for a in d.annotations[1:]:
        a["filter"] = {"exclude": False, "ids": [ent_a[0]["id"]]}
        a["enable"] = True
    return d


# =========================================================================
# Dashboards 2-5: Probe-Aufteilung
# =========================================================================
SPLIT_LINKS = [{"title": "Test-Aufteilung", "type": "dashboards", "tags": ["test-aufteilung"], "asDropdown": False,
                "includeVars": False, "keepTime": True}]


def split():
    out = []
    tags = ("timescaledb", "test", "test-aufteilung")

    d = Dash("heizung-uebersicht", "Test – 1 Übersicht", "now/d",
             "Probe-Aufteilung: Übersicht. Generiert von varianten.py.", tags=tags, time_to="now/d")
    d.links = SPLIT_LINKS
    for k in kacheln_heute():
        d.add(k, w=3, h=3)
    d.add(original(2, " (unverändert)"), w=24, h=13)
    d.add(original(54, " (unverändert)"), w=24, h=14)
    d.add(strom_a("Stromleistung WP nach Betriebsart", legend_calcs=("mean", "max"), legend_placement="right"),
          w=24, h=9)
    d.add(tage_tabelle(), w=24, h=11)   # 7 Zeilen + Kopf ohne Scrollen
    out.append((d, "heizung_1_uebersicht.json"))

    d = Dash("heizung-kaeltekreis", "Test – 2 Kältekreis & Enteisung", "now-6h",
             "Probe-Aufteilung: Kältekreis. Generiert von varianten.py.", tags=tags)
    d.links = SPLIT_LINKS
    d.annotations = annotations(True)
    d.add(schema_panel(False), w=24, h=17)
    # Zeitreihen volle Breite (Zeitachsen untereinander), Legende rechts = immer vollstaendig sichtbar
    # Reihenfolge (Paul 2026-12-15): Enteisung oben, Liste darunter, Verdichter ganz unten
    def rechts(q):
        q["options"]["legend"]["placement"] = "right"
        q["options"]["legend"]["width"] = 420     # gleiche Breite -> Zeitachsen exakt untereinander
        return q
    d.add(rechts(ent_index(dt=True)), w=24, h=8)
    d.add(ent_liste(), w=24, h=8)
    for q in (kk_guetegrad(), kk_ueberhitzung(), kk_kennzahlen(dt=False), kk_verdichter()):
        d.add(rechts(q), w=24, h=8)
    out.append((d, "heizung_2_kaeltekreis.json"))

    d = Dash("heizung-hydraulik", "Test – 3 Hydraulik & Solar", "now/d",
             "Probe-Aufteilung: Hydraulik. Generiert von varianten.py.", tags=tags, time_to="now/d")
    d.links = SPLIT_LINKS
    d.add(schema_panel("hy"), w=24, h=17)
    # Heizkreise: Original-Panels unveraendert (Paul 2026-12-16)
    for pid in (10, 11):
        q = original(pid)
        q["title"] = ORIG[pid]["title"]
        d.add(q, w=12, h=9)
    d.add(schichtung(), w=24, h=8)
    d.add(solar_kombi(), w=12, h=10)
    d.add(pumpen(), w=12, h=10)
    d.add(puffer_flex(), w=12, h=9)
    d.add(heizkurve(), w=12, h=9)
    out.append((d, "heizung_3_hydraulik.json"))

    d = Dash("heizung-langzeit", "Test – 4 Langzeit", "now-30d",
             "Probe-Aufteilung: Langzeit. Generiert von varianten.py.", tags=tags, refresh="")
    d.links = SPLIT_LINKS
    # Jedes Panel hat seinen festen Zeitraum (Paul 2026-12-16): der Zeitraum oben (per Link meist „Heute“) wirkt hier nicht.
    d.add(az_perioden(), w=24, h=4)
    for zr in ("30d", "1y"):          # Legende rechts: alle 8 Reihen ohne Scrollen (Paul 2026-12-16)
        q = leistung_perioden("day", zr, f"Wärme je Tag nach Quelle ({zr})")
        q["options"]["legend"].update(placement="right", width=360, calcs=["sum"])
        q["fieldConfig"]["defaults"].update(unit="suffix: kWh", decimals=0)   # Summe immer in kWh, nie MWh
        for o in q["fieldConfig"]["overrides"]:          # Summe der Aussentemperatur ist sinnlos -> nicht in Legende
            if o["matcher"]["options"] == "Außentemp. Ø":
                o["properties"].append(ov("x", nolegend=True)["properties"][0])
        d.add(q, w=24, h=11)
    d.add(cop_tage("30d"), w=12, h=10)
    d.add(cop_bins("1y", " (1y)"), w=12, h=10)
    d.add(cop_streu("1y"), w=12, h=10)
    d.add(ent_tage("30d"), w=12, h=10)
    d.add(original(40, " (Matrix, 1y)"), w=12, h=14)
    d.add(original(39, " (Matrix, 1y)"), w=12, h=14)
    out.append((d, "heizung_4_langzeit.json"))
    return out


def fix_titles(d):
    """Titel ohne Zeitraum-Klammer, wenn time_from=None uebergeben wurde."""
    for p in d.panels + [q for r in d.panels if r["type"] == "row" for q in r["panels"]]:
        p["title"] = p.get("title", "").replace(" (None)", "")


# Endfassung der vier Heizungs-Dashboards (Paul 2026-12-16): keine Varianten-Buchstaben, keine Verweise auf
# Original/InfluxDB2/alte Tasks/Berechnungsstufen. UIDs heizung-*, Dateien heizung_*.json (vorher test-*).
FINAL_TITEL = {"heizung-uebersicht": "Heizung – 1 Übersicht", "heizung-kaeltekreis": "Heizung – 2 Kältekreis & Enteisung",
               "heizung-hydraulik": "Heizung – 3 Hydraulik & Solar", "heizung-langzeit": "Heizung – 4 Langzeit"}
FINAL_TEXT = [(", Stufe B)", ")"), (" (WP Stufe B, Solar wie alter Task)", ""), (" (wie im alten Task 1.2)", ""),
              ("Farbverlauf wie im Original (rot bis 3, gelb 3–4, grün ab 4)", "Farbverlauf rot bis 3, gelb 3–4, grün ab 4"),
              ("mit Farbverlauf wie im Original (rot bis 3, gelb 3–4, grün ab 4)", "mit Farbverlauf rot bis 3, gelb 3–4, grün ab 4")]


def final(d):
    d.title = FINAL_TITEL[d.uid]
    d.tags = ["timescaledb", "heizung"]
    d.desc = "Generiert von grafana/dashboards-src/varianten.py – Änderungen dort, nicht in Grafana."
    d.links = [{"title": "Heizung", "type": "dashboards", "tags": ["heizung"], "asDropdown": False,
                "includeVars": False, "keepTime": True}]
    for p in d.panels + [q for r in d.panels if r["type"] == "row" for q in r["panels"]]:
        t = re.sub(r"^[A-Z]: ", "", p.get("title", ""))
        t = t.replace("Original: ", "").replace(" (unverändert)", "").replace(" (Matrix, 1y)", " (1y)")
        p["title"] = t
        if p.get("description"):
            for a, b in FINAL_TEXT:
                p["description"] = p["description"].replace(a, b)


if __name__ == "__main__":
    v = varianten()
    fix_titles(v)
    write(v, "test_varianten.json")
    for dash, fname in split():
        fix_titles(dash)
        final(dash)
        write(dash, fname)
