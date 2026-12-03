#!/usr/bin/env python3
"""
1:1-Nachbau des InfluxDB2-Dashboards "thermische Energie aktuell" auf TimescaleDB.

Quelle : thermische_energie_influx2.v2.json  (Export aus Grafana, Schema v2, unveraendert)
Ziel   : ../provisioning/dashboards/json/thermische_energie.json  (klassisches Panel-JSON)

Uebernommen werden Layout, Zeilen, Panel-Typen, Optionen, Feldkonfiguration,
Overrides und Transformationen. Ersetzt werden nur die Flux-Abfragen durch SQL.

Regeln fuer die Uebersetzung (damit die Bilder gleich aussehen wie bisher):
  * Seriennamen = alter Influx-Feldname ohne Tags, z.B. "Vorlauf (EB101-BT12)".
    Die Override-Matcher werden entsprechend umgeschrieben
    ('Vorlauf (EB101-BT12) {Origin="SMO S40", bucket="KNV"}' -> 'Vorlauf (EB101-BT12)').
  * Flux aggregateWindow ohne timeSrc stempelt das Fensterende -> SQL ebenso
    (time_bucket + Intervall). Mit timeSrc "_start" -> Fensteranfang.
  * Tages-/Monatswerte in Ortszeit (Europe/Vienna, = "Europe/Berlin" im Flux).
  * COP je Temperatur: Flux lieferte pro Bin eine eigene Tabelle (labelsToFields).
    SQL liefert Zeilen (temp_bin, COP) -> Transformation rowsToFields; Anzeige-
    name ${__series.name} -> ${__field.name}. Ergebnis optisch identisch.

Aufruf:  python3 grafana/dashboards-src/thermische_energie.py
"""
import csv
import json
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
SRC = HERE / "thermische_energie_influx2.v2.json"
OUT = HERE.parent / "provisioning/dashboards/json/thermische_energie.json"
MAPPING = REPO / "docs/feldmapping-influx2.csv"

UID = "thermische-energie-ts"
TITLE = "thermische Energie aktuell (TimescaleDB)"
DS = {"type": "grafana-postgresql-datasource", "uid": "timescaledb-home"}
TZ = "Europe/Vienna"

AUTO = "($__interval_ms * INTERVAL '1 millisecond')"

# ---------------------------------------------------------------------------
# Quellen: alter (bucket, measurement, field) -> (tabelle, zeitspalte, ausdruck)
# ---------------------------------------------------------------------------
CALC = {
    ("WP Leistung 1m", "WP Heizen"): ("calc.wp_1m", "a_heizen_kw"),
    ("WP Leistung 1m", "WP WWB"): ("calc.wp_1m", "a_ww_kw"),
    ("WP Leistung 1m", "WP Enteisen"): ("calc.wp_1m", "a_enteisen_kw"),
    ("WP Leistung 1m", "WP Gesamt"): ("calc.wp_1m", "a_gesamt_kw"),
    ("WP Leistung 1m", "WP Energie"): ("calc.wp_1m", "strom_kw"),
    ("SO LadeLeistung 1m", "K1 Heizen"): ("calc.solar_1m", "a_k1_heizen_kw"),
    ("SO LadeLeistung 1m", "K1 WWB"): ("calc.solar_1m", "a_k1_ww_kw"),
    ("SO LadeLeistung 1m", "K2 Heizen"): ("calc.solar_1m", "a_k2_kw"),
    ("Div 1m", "AT"): ("calc.wp_1m", "at_bt1"),
    ("WP COP 1m", "WP Gesamt"): ("calc.v_wp_cop_1m_a", "cop_gesamt"),
}
# Stundensummen (kWh) fuer Tages-/Monatsbalken
CALC_1H = {
    ("WP Leistung 1m", "WP Heizen"): ("calc.wp_1h", "a_heizen_kwh"),
    ("WP Leistung 1m", "WP WWB"): ("calc.wp_1h", "a_ww_kwh"),
    ("WP Leistung 1m", "WP Enteisen"): ("calc.wp_1h", "a_enteisen_kwh"),
    ("WP Leistung 1m", "WP Gesamt"): ("calc.wp_1h", "a_gesamt_kwh"),
    ("WP Leistung 1m", "WP Energie"): ("calc.wp_1h", "strom_kwh"),
    ("SO LadeLeistung 1m", "K1 Heizen"): ("calc.solar_1h", "a_k1_heizen_kwh"),
    ("SO LadeLeistung 1m", "K1 WWB"): ("calc.solar_1h", "a_k1_ww_kwh"),
    ("SO LadeLeistung 1m", "K2 Heizen"): ("calc.solar_1h", "a_k2_kwh"),
}
KREIS = {"Klimatisierungssystem 2": "2", "Klimatisierungssystem 3": "3"}


def load_mapping():
    m = {}
    with open(MAPPING, encoding="utf-8") as f:
        for r in csv.DictReader(f, delimiter=";"):
            if r["neu_tabelle"] and r["neu_spalte"]:
                m[(r["alt_origin"], r["alt_feld"])] = (r["neu_tabelle"], r["neu_spalte"])
    return m


MAP = load_mapping()


def source(bucket, meas, origin, field):
    """-> (tabelle, zeitspalte, spalte, zusatz_where)"""
    if bucket == "Calc":
        t, c = CALC[(meas, field)]
        return t, "bucket", c, ""
    if bucket == "Shelly":
        return "calc.heizraum_1m", "bucket", "heizraum_kw", ""   # Flux: W/1000 -> kW
    if origin in KREIS:
        t, c = MAP[(origin, field)]
        return t, "time", c, f" AND kreis = '{KREIS[origin]}'"
    for o in ([origin] if origin else ["SMO S40", "Wärmepumpe", "UVR1611"]):
        if (o, field) in MAP:
            t, c = MAP[(o, field)]
            return t, "time", c, ""
    raise KeyError((bucket, meas, origin, field))


# ---------------------------------------------------------------------------
# Flux zerlegen
# ---------------------------------------------------------------------------
def flux_info(q):
    g = lambda p: (re.search(p, q) or [None, None])[1]
    fields = re.findall(r'r\["_field"\] == "([^"]+)"', q) or re.findall(r'r\._field == "([^"]+)"', q)
    origins = re.findall(r'r\["Origin"\] == "([^"]+)"', q) or re.findall(r'r\.Origin == "([^"]+)"', q)
    origin = origins[0] if len(origins) == 1 and origins[0] != "Task" else None
    return {
        "bucket": g(r'from\(bucket: "([^"]+)"\)'),
        "meas": g(r'_measurement"?\]? == "([^"]+)"') or g(r'_measurement == "([^"]+)"'),
        "origin": origin,
        "fields": fields,
        "every": g(r"aggregateWindow\(\s*every:\s*([^,\s]+)"),
        "fn": g(r"aggregateWindow\(\s*every:\s*[^,]+,\s*fn:\s*(\w+)"),
        "start": 'timeSrc: "_start"' in q,
    }


def iv(every):
    return AUTO if every in (None, "v.windowPeriod") else {
        "1m": "INTERVAL '1 minute'", "5m": "INTERVAL '5 minutes'", "1h": "INTERVAL '1 hour'"}[every]


def q_timeseries(i):
    """aggregateWindow(every, mean|median) -> Zeitreihe, Stempel = Fensterende."""
    cols, table, tcol, where = [], None, None, ""
    for f in i["fields"]:
        t, tc, c, w = source(i["bucket"], i["meas"], i["origin"], f)
        assert table in (None, t)
        table, tcol, where = t, tc, w
        agg = f"percentile_cont(0.5) WITHIN GROUP (ORDER BY {c})" if i["fn"] == "median" else f"avg({c})"
        cols.append(f'{agg} AS "{f}"')
    if i["every"] is None:      # kein aggregateWindow: Rohpunkte
        assert len(cols) == 1
        c = source(i["bucket"], i["meas"], i["origin"], i["fields"][0])[2]
        return (f'SELECT {tcol} AS time, {c} AS "{i["fields"][0]}"\nFROM {table}\n'
                f"WHERE $__timeFilter({tcol}){where}\nORDER BY 1")
    b = iv(i["every"])
    return (f"SELECT time_bucket({b}, {tcol}) + {b} AS time,\n  " + ",\n  ".join(cols) +
            f"\nFROM {table}\nWHERE $__timeFilter({tcol}){where}\nGROUP BY 1\nORDER BY 1")


def q_superheat(i):
    b = iv("v.windowPeriod")
    return (f"SELECT time_bucket({b}, time) + {b} AS time,\n"
            f'  avg(sauggas_bt17) - avg(niederdruck_bp8_dew) AS "Superheat (K)"\n'
            f"FROM raw.wp\nWHERE $__timeFilter(time)\nGROUP BY 1\nORDER BY 1")


def q_stat_sum(i):
    t, tc, c, _ = source(i["bucket"], i["meas"], None, i["fields"][0])
    return f'SELECT sum({c}) / 60.0 AS "{i["fields"][0]}"\nFROM {t}\nWHERE $__timeFilter({tc})'


def q_cop_bins(i):
    expr = "cop_heizen + cop_enteisen" if "WP Enteisen" in i["fields"] else "cop_heizen"
    cond = "(cop_heizen <> 0 OR cop_enteisen <> 0)" if "WP Enteisen" in i["fields"] else "cop_heizen <> 0"
    return ("SELECT floor(at_bt1)::int::text AS temp_bin,\n"
            f'  avg({expr}) AS "COP"\n'
            "FROM calc.v_wp_cop_1m_a\n"
            f"WHERE $__timeFilter(bucket) AND at_bt1 IS NOT NULL AND {cond}\n"
            "GROUP BY floor(at_bt1)\nORDER BY floor(at_bt1)")


def q_period_sums(infos, unit):
    """Tages-/Monatssummen kWh, leere Perioden = 0 (createEmpty + fill 0), Stempel = Anfang."""
    per = {}
    order = []
    for i in infos:
        f = i["fields"][0]
        t, c = CALC_1H[(i["meas"], f)]
        per.setdefault(t, []).append((c, f))
        order.append(f)
    joins = []
    for n, (t, cols) in enumerate(per.items()):
        sel = ", ".join(f'sum({c}) AS "{f}"' for c, f in cols)
        joins.append(f"LEFT JOIN (\n  SELECT time_bucket(INTERVAL '1 {unit}', bucket, '{TZ}') AS p, {sel}\n"
                     f"  FROM {t} WHERE $__timeFilter(bucket) GROUP BY 1\n) s{n} USING (p)")
    sel = ",\n  ".join(f'coalesce("{f}", 0) AS "{f}"' for f in order)
    return (f"SELECT p AS time,\n  {sel}\n"
            f"FROM generate_series(time_bucket(INTERVAL '1 {unit}', $__timeFrom()::timestamptz, '{TZ}'), $__timeTo()::timestamptz,\n"
            f"                     INTERVAL '1 {unit}', '{TZ}') AS g(p)\n" + "\n".join(joins) + "\nORDER BY 1")


COUNTER = {"Verdichter, Anzahl Starts (EB101-EP14)": "zaehler_starts",
           "Verdichter, Gesamtbetriebszeit (EB101-EP14)": "zaehler_betriebszeit_h"}


def q_counter_diff(i):
    f = i["fields"][0]
    return ("SELECT tag AS time, v - lag(v) OVER (ORDER BY tag) AS \"%s\"\n"
            "FROM (\n  SELECT time_bucket(INTERVAL '1 day', bucket, '%s') AS tag, max(%s) AS v\n"
            "  FROM calc.wp_1h WHERE $__timeFilter(bucket) GROUP BY 1\n) d\n"
            "ORDER BY 1 OFFSET 1" % (f, TZ, COUNTER[f]))


LABELS = (f"to_char(tag AT TIME ZONE '{TZ}', 'YYYY') AS year,\n"
          f"  to_char(tag AT TIME ZONE '{TZ}', 'YYYY-MM') AS \"monthLabel\",\n"
          f"  to_char(tag AT TIME ZONE '{TZ}', 'DD') AS day")


def q_table(i):
    f = i["fields"]
    if f[0] in COUNTER:      # Differenz Tagesmaximum, wie Flux difference()
        return ("SELECT tag AS \"_time\", coalesce(v - lag(v) OVER (ORDER BY tag), 0) AS \"_value\",\n  %s\n"
                "FROM (\n  SELECT time_bucket(INTERVAL '1 day', bucket, '%s') AS tag, max(%s) AS v\n"
                "  FROM calc.wp_1h WHERE $__timeFilter(bucket) GROUP BY 1\n) d\n"
                "ORDER BY 1 OFFSET 1" % (LABELS, TZ, COUNTER[f[0]]))
    if i["meas"] == "WP Leistung 1m":
        src, expr = "calc.wp_1h", "sum(a_gesamt_kwh)"
    else:
        assert sorted(f) == ["K1 Heizen", "K1 WWB", "K2 Heizen"]
        src, expr = "calc.solar_1h", "sum(coalesce(a_k1_heizen_kwh, 0) + coalesce(a_k1_ww_kwh, 0) + coalesce(a_k2_kwh, 0))"
    return ("SELECT tag AS \"_time\", coalesce(v, 0) AS \"_value\",\n  %s\n"
            "FROM generate_series(time_bucket(INTERVAL '1 day', $__timeFrom()::timestamptz, '%s'), $__timeTo()::timestamptz,\n"
            "                     INTERVAL '1 day', '%s') AS g(tag)\n"
            "LEFT JOIN (\n  SELECT time_bucket(INTERVAL '1 day', bucket, '%s') AS tag, %s AS v\n"
            "  FROM %s WHERE $__timeFilter(bucket) GROUP BY 1\n) d USING (tag)\n"
            "ORDER BY 1" % (LABELS, TZ, TZ, TZ, expr, src))


def classify(q):
    q = re.sub(r"//[^\n]*", "", q)          # Flux-Kommentare (auskommentierte Schritte)
    i = flux_info(q)
    if "temp_bin" in q:
        return "cop", i
    if "monthLabel" in q:
        return "table", i
    if i["every"] in ("1mo", "1d") and i["fn"] == "sum":
        return "period_" + ("month" if i["every"] == "1mo" else "day"), i
    if i["every"] == "1d" and i["fn"] == "max":
        return "counter", i
    if re.search(r"\|>\s*sum\(\)\s*$", q.strip()):
        return "stat", i
    if "Superheat" in q:
        return "superheat", i
    return "ts", i


BUILD = {"cop": q_cop_bins, "table": q_table, "counter": q_counter_diff, "stat": q_stat_sum,
         "superheat": q_superheat, "ts": q_timeseries}


def target(ref, sql, fmt="table", hide=False):
    return {"refId": ref, "datasource": DS, "editorMode": "code", "format": fmt,
            "rawQuery": True, "rawSql": sql, "hide": hide}


def aliases(sql):
    return set(re.findall(r'AS "([^"]+)"', sql))


# ---------------------------------------------------------------------------
# Namen in Feldkonfiguration / Transformationen umschreiben
# ---------------------------------------------------------------------------
def rename(s):
    m = re.match(r'^(?:modbus |http )?(.+?) \{[^{}]*=[^{}]*\}$', s)
    if m:
        s = m.group(1)
    m = re.match(r"^(?:WP Leistung 1m|SO LadeLeistung 1m|WP COP 1m|Div 1m) (.+?)(?: Task)?$", s)
    if m:
        s = m.group(1)
    return s


def walk(o):
    if isinstance(o, dict):
        return {k: walk(v) for k, v in o.items()}
    if isinstance(o, list):
        return [walk(v) for v in o]
    if isinstance(o, str):
        return rename(o)
    return o


def convert_transform(t, cop):
    g, opts = t["group"], t["spec"].get("options", {})
    if cop and g == "labelsToFields":
        return {"id": "rowsToFields", "options": {}}
    out = {"id": g, "options": walk(opts)}
    for k in ("disabled", "filter", "topic"):
        if k in t["spec"]:
            out[k] = t["spec"][k]
    return out


def build_panel(el, gridpos, report):
    sp = el["spec"]
    viz = sp["vizConfig"]
    qs = [q["spec"] for q in sp["data"]["spec"]["queries"]]
    kinds = [classify(q["query"]["spec"]["query"]) for q in qs]
    names = {k for k, _ in kinds}
    cop = names == {"cop"}

    if len(names) == 1 and next(iter(names)).startswith("period_"):
        unit = next(iter(names)).split("_")[1]
        targets = [target("A", q_period_sums([i for _, i in kinds], unit))]
    else:
        targets = [target(q["refId"], BUILD[k](i), hide=q.get("hidden", False))
                   for q, (k, i) in zip(qs, kinds)]

    fc = walk(viz["spec"].get("fieldConfig", {"defaults": {}, "overrides": []}))
    if cop:
        dn = fc["defaults"].get("displayName", "")
        fc["defaults"]["displayName"] = dn.replace("${__series.name}", "${__field.name}")

    panel = {
        "id": sp["id"],
        "type": viz["group"],
        "title": sp["title"],
        "description": sp.get("description", ""),
        "transparent": sp.get("transparent", False),
        "links": sp.get("links", []),
        "pluginVersion": viz.get("version", ""),
        "datasource": DS,
        "gridPos": gridpos,
        "targets": targets,
        "options": walk(viz["spec"].get("options", {})),
        "fieldConfig": fc,
        "transformations": [convert_transform(t, cop) for t in sp["data"]["spec"].get("transformations", [])],
    }
    qo = dict(sp["data"]["spec"].get("queryOptions", {}))
    if "timeFrom" in qo:
        qo["timeFrom"] = qo["timeFrom"].removeprefix("now-")
    panel.update(qo)

    # Pruefung: jeder byName-Matcher muss auf eine Serie zeigen
    have = set().union(*(aliases(t["rawSql"]) for t in targets)) | {"Summe", "M/D"}
    for o in fc.get("overrides", []):
        m = o["matcher"]
        if m["id"] == "byName" and m["options"] not in have:
            report.append(f'  {sp["title"]}: Override "{m["options"]}" ohne Serie (auch im Original ohne Abfrage)')
    return panel


def main():
    d = json.loads(SRC.read_text(encoding="utf-8"))["spec"]
    E = d["elements"]
    panels, report, y, rid = [], [], 0, 900
    for row in d["layout"]["spec"]["rows"]:
        rs = row["spec"]
        rid += 1
        panels.append({"type": "row", "id": rid, "title": rs["title"], "collapsed": bool(rs.get("collapse")),
                       "gridPos": {"h": 1, "w": 24, "x": 0, "y": y}, "panels": []})
        y += 1
        bottom = y
        for it in rs["layout"]["spec"]["items"]:
            s = it["spec"]
            gp = {"h": s["height"], "w": s["width"], "x": s["x"], "y": y + s["y"]}
            panels.append(build_panel(E[s["element"]["name"]], gp, report))
            bottom = max(bottom, gp["y"] + gp["h"])
        y = bottom

    ts = d["timeSettings"]
    dash = {
        "uid": UID,
        "title": TITLE,
        "description": "1:1-Nachbau von 'thermische Energie aktuell' (InfluxDB2) auf TimescaleDB. "
                       "Generiert von grafana/dashboards-src/thermische_energie.py - Aenderungen dort.",
        "tags": ["timescaledb", "waermepumpe", "solar"],
        "editable": d.get("editable", True),
        "graphTooltip": {"Crosshair": 1, "Tooltip": 2}.get(d.get("cursorSync"), 0),
        "liveNow": d.get("liveNow", False),
        "fiscalYearStartMonth": ts.get("fiscalYearStartMonth", 0),
        "timezone": ts.get("timezone", "browser"),
        "time": {"from": ts["from"], "to": ts["to"]},
        "refresh": ts.get("autoRefresh", ""),
        "timepicker": {"refresh_intervals": ts.get("autoRefreshIntervals", []),
                       "hidden": ts.get("hideTimepicker", False)},
        "annotations": {"list": [{
            "builtIn": 1, "datasource": {"type": "grafana", "uid": "-- Grafana --"},
            "enable": True, "hide": True, "iconColor": "rgba(0, 211, 255, 1)",
            "name": "Annotations & Alerts", "type": "dashboard"}]},
        "templating": {"list": []},
        "links": [],
        "schemaVersion": 41,
        "version": 1,
        "panels": panels,
    }
    OUT.write_text(json.dumps(dash, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    n = sum(1 for p in panels if p["type"] != "row")
    print(f"{OUT.relative_to(REPO)}: {n} Panels, {sum(len(p.get('targets', [])) for p in panels)} Abfragen")
    for line in report:
        print(line)


if __name__ == "__main__":
    main()
