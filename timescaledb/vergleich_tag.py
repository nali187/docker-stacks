#!/usr/bin/env python3
"""
Abnahme Ziel 3, Tageswerte: InfluxDB2 (alte Flux-Logik) gegen TimescaleDB.

Prueft genau die Groessen, auf denen die historischen Panels des Dashboards
"thermische Energie aktuell (TimescaleDB)" aufbauen:
  1. Tagesenergie WP Heizen / WWB / Enteisen / Gesamt / Strom   (Calc "WP Leistung 1m")
  2. Verdichterstarts und Betriebsstunden pro Tag              (KNV modbus, Zaehler)
  3. COP je Aussentemperatur, ohne und mit Enteisung            (Calc "WP COP 1m" + "Div 1m")

Verglichen werden nur volle Tage (Ortszeit Wien) vor heute. Liest InfluxDB2 NUR.

Aufruf auf dem Pi:
    read -rs INFLUX_TOKEN && export INFLUX_TOKEN     # Read-Token fuer Buckets Calc + KNV
    python3 ~/docker-stacks/timescaledb/vergleich_tag.py [tage]       # Default 1 = gestern
"""
import csv
from collections import defaultdict
import io
import json
import os
import subprocess
import sys
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

INFLUX_URL = os.environ.get("INFLUX_URL", "http://localhost:8086")
ORG = os.environ.get("INFLUX_ORG", "Neubauer")
TOKEN = os.environ.get("INFLUX_TOKEN")
PSQL = os.environ.get("PSQL", "docker exec timescaledb psql -U postgres -d home").split()
TAGE = int(sys.argv[1]) if len(sys.argv) > 1 else 1
TZ = ZoneInfo("Europe/Vienna")

ENERGIE = {"WP Heizen": "a_heizen_kwh", "WP WWB": "a_ww_kwh", "WP Enteisen": "a_enteisen_kwh",
           "WP Gesamt": "a_gesamt_kwh", "WP Energie": "strom_kwh"}
ZAEHLER = {"Verdichter, Anzahl Starts (EB101-EP14)": "zaehler_starts",
           "Verdichter, Gesamtbetriebszeit (EB101-EP14)": "zaehler_betriebszeit_h"}
KURZ = {"a_heizen_kwh": "Heizen kWh", "a_ww_kwh": "WW kWh", "a_enteisen_kwh": "Enteis kWh",
        "a_gesamt_kwh": "Gesamt kWh", "strom_kwh": "Strom kWh",
        "zaehler_starts": "Starts", "zaehler_betriebszeit_h": "Betriebs-h"}

heute = datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0)
start = heute - timedelta(days=TAGE)
vortag = start - timedelta(days=1)          # fuer die Zaehler-Differenz des ersten Tages
iso = lambda t: t.isoformat()


# ------------------------------------------------------------------ InfluxDB2
def flux(q):
    if not TOKEN:
        sys.exit("INFLUX_TOKEN fehlt:  read -rs INFLUX_TOKEN && export INFLUX_TOKEN")
    req = urllib.request.Request(
        f"{INFLUX_URL}/api/v2/query?org={ORG}",
        data=json.dumps({"query": q, "type": "flux",
                         "dialect": {"header": True, "annotations": []}}).encode(),
        headers={"Authorization": f"Token {TOKEN}", "Content-Type": "application/json",
                 "Accept": "application/csv"}, method="POST")
    try:
        raw = urllib.request.urlopen(req, timeout=1800).read().decode()
    except Exception as e:
        sys.exit(f"InfluxDB-Abfrage fehlgeschlagen: {e}")
    return [r for r in csv.DictReader(io.StringIO(raw)) if r.get("result") != "result"]


def tag_von(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(TZ).date()


LOC = 'import "timezone"\nloc = timezone.location(name: "Europe/Vienna")\n'

alt = {}   # (datum, spalte) -> wert
fil = " or ".join(f'r._field == "{f}"' for f in ENERGIE)
for r in flux(LOC + f'''
from(bucket: "Calc")
  |> range(start: {iso(start)}, stop: {iso(heute)})
  |> filter(fn: (r) => r._measurement == "WP Leistung 1m" and r.Origin == "Task")
  |> filter(fn: (r) => {fil})
  |> aggregateWindow(every: 1d, fn: sum, createEmpty: false, location: loc, timeSrc: "_start")
  |> map(fn: (r) => ({{ r with _value: r._value / 60.0 }}))
  |> keep(columns: ["_time", "_field", "_value"])'''):
    alt[(tag_von(r["_time"]), ENERGIE[r["_field"]])] = float(r["_value"])

fil = " or ".join(f'r._field == "{f}"' for f in ZAEHLER)
for r in flux(LOC + f'''
from(bucket: "KNV")
  |> range(start: {iso(vortag)}, stop: {iso(heute)})
  |> filter(fn: (r) => r._measurement == "modbus")
  |> filter(fn: (r) => {fil})
  |> aggregateWindow(every: 1d, fn: max, createEmpty: false, location: loc, timeSrc: "_start")
  |> difference()
  |> keep(columns: ["_time", "_field", "_value"])'''):
    d = tag_von(r["_time"])
    if d >= start.date():
        alt[(d, ZAEHLER[r["_field"]])] = float(r["_value"])

cop_alt, cop_sum = {}, defaultdict(lambda: [0.0, 0])
abschnitte = []                 # 60-Tage-Abschnitte: Pivot ueber Jahre braucht in InfluxDB zu viel Speicher
a0 = start
while a0 < heute:
    abschnitte.append((a0, min(a0 + timedelta(days=60), heute)))
    a0 += timedelta(days=60)
VARIANTEN = (
    ("ohne", 'r._field == "WP Heizen" or r._field == "AT"', 'r["WP Heizen"] != 0', 'r["WP Heizen"]'),
    ("mit", 'r._field == "WP Heizen" or r._field == "AT" or r._field == "WP Enteisen"',
     'r["WP Heizen"] != 0 or r["WP Enteisen"] != 0', 'r["WP Heizen"] + r["WP Enteisen"]'))
for variante, feld_filter, bed, ausdruck in VARIANTEN:
    for c0, c1 in abschnitte:
        for r in flux(f'''import "math"
from(bucket: "Calc")
  |> range(start: {iso(c0)}, stop: {iso(c1)})
  |> filter(fn: (r) => r._measurement == "WP COP 1m" or r._measurement == "Div 1m")
  |> filter(fn: (r) => r.Origin == "Task")
  |> filter(fn: (r) => {feld_filter})
  |> drop(columns: ["_measurement"])
  |> pivot(rowKey: ["_time"], columnKey: ["_field"], valueColumn: "_value")
  |> filter(fn: (r) => {bed})
  |> map(fn: (r) => ({{ temp_bin: math.floor(x: float(v: r.AT)), COP: {ausdruck} }}))
  |> group(columns: ["temp_bin"])
  |> reduce(identity: {{s: 0.0, n: 0}}, fn: (r, accumulator) => ({{s: accumulator.s + r.COP, n: accumulator.n + 1}}))'''):
            if r.get("temp_bin") and r.get("n"):
                k = (variante, int(float(r["temp_bin"])))
                cop_sum[k][0] += float(r["s"])
                cop_sum[k][1] += int(r["n"])
cop_alt = {k: v[0] / v[1] for k, v in cop_sum.items() if v[1]}


# ------------------------------------------------------------------ TimescaleDB
def sql(q):
    out = subprocess.run(PSQL + ["-At", "-F", ",", "-c", q], capture_output=True, text=True)
    if out.returncode:
        sys.exit(f"psql-Fehler: {out.stderr.strip()}")
    return [line.split(",") for line in out.stdout.strip().splitlines() if line]


neu, minuten = {}, {}
for p in sql(f"""
SELECT to_char(time_bucket(INTERVAL '1 day', bucket, 'Europe/Vienna') AT TIME ZONE 'Europe/Vienna', 'YYYY-MM-DD'),
       sum(minuten), {', '.join(f'sum({c})' for c in ENERGIE.values())}
FROM calc.wp_1h WHERE bucket >= '{iso(start)}' AND bucket < '{iso(heute)}' GROUP BY 1 ORDER BY 1"""):
    d = datetime.strptime(p[0], "%Y-%m-%d").date()
    minuten[d] = int(float(p[1] or 0))
    for c, v in zip(ENERGIE.values(), p[2:]):
        neu[(d, c)] = float(v) if v else 0.0

for p in sql(f"""
SELECT to_char(tag AT TIME ZONE 'Europe/Vienna', 'YYYY-MM-DD'),
       s - lag(s) OVER (ORDER BY tag), b - lag(b) OVER (ORDER BY tag)
FROM (SELECT time_bucket(INTERVAL '1 day', bucket, 'Europe/Vienna') AS tag,
             max(zaehler_starts) AS s, max(zaehler_betriebszeit_h) AS b
      FROM calc.wp_1h WHERE bucket >= '{iso(vortag)}' AND bucket < '{iso(heute)}' GROUP BY 1) x
ORDER BY 1"""):
    d = datetime.strptime(p[0], "%Y-%m-%d").date()
    if d >= start.date():
        for c, v in zip(ZAEHLER.values(), p[1:]):
            if v:
                neu[(d, c)] = float(v)

cop_neu, cop_n = {}, {}
for variante, ausdruck, bed in (("ohne", "cop_heizen", "cop_heizen <> 0"),
                                ("mit", "cop_heizen + cop_enteisen", "(cop_heizen <> 0 OR cop_enteisen <> 0)")):
    for p in sql(f"""
SELECT floor(at_bt1)::int, avg({ausdruck}), count(*)
FROM calc.v_wp_cop_1m_a
WHERE bucket >= '{iso(start)}' AND bucket < '{iso(heute)}' AND at_bt1 IS NOT NULL AND {bed}
GROUP BY 1 ORDER BY 1"""):
        cop_neu[(variante, int(p[0]))] = float(p[1])
        cop_n[(variante, int(p[0]))] = int(p[2])


# ------------------------------------------------------------------ Ausgabe
def pct(a, n, schwelle=0.05):
    if a is None or n is None:
        return "    fehlt"
    return "        -" if abs(a) < schwelle and abs(n) < schwelle else \
        ("     neu≠0" if abs(a) < 1e-9 else f"{(n - a) / abs(a) * 100:+8.1f}%")


WOCHENTAG = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]
tage = [(start + timedelta(days=i)).date() for i in range(TAGE)]
spalten = list(ENERGIE.values()) + list(ZAEHLER.values())
print(f"Tageswerte  alt (InfluxDB2) | neu (TimescaleDB) | Abweichung      Zeitraum {start:%d.%m.} – {heute - timedelta(days=1):%d.%m.%Y}\n")
LANG = TAGE > 7
if LANG:
    monate = sorted({d.strftime("%Y-%m") for d in tage})
    print("Monatssummen: Abweichung neu gegenueber alt (Starts/Betriebs-h = Summe der Tagesdifferenzen)")
    print(f"   {'Monat':8s}" + "".join(f"{KURZ[c].replace(' kWh', ''):>11s}" for c in spalten))
    summe = lambda quelle, c, mo=None: sum(quelle.get((d, c), 0) for d in tage if mo is None or d.strftime("%Y-%m") == mo)
    for mo in monate:
        print(f"   {mo:8s}" + "".join(f"{pct(summe(alt, c, mo), summe(neu, c, mo)):>11s}" for c in spalten))
    print(f"\n   {'gesamt':8s}" + "".join(f"{pct(summe(alt, c), summe(neu, c)):>11s}" for c in spalten))
    print(f"   {'alt':8s}" + "".join(f"{summe(alt, c):11.0f}" for c in spalten))
    print(f"   {'neu':8s}" + "".join(f"{summe(neu, c):11.0f}" for c in spalten))
    print()
    grenzen = {c: 0.03 for c in ENERGIE.values()}
    auff = []
    for d in tage:
        gruende = []
        for c in spalten:
            a, n = alt.get((d, c)), neu.get((d, c))
            if a is None and n is None:
                continue
            if a is None or n is None:
                if abs(a if a is not None else n) > 0.5:
                    gruende.append(f"{KURZ[c]} {'alt fehlt' if a is None else 'neu fehlt'}")
                continue
            if c in grenzen:
                if max(abs(a), abs(n)) > 1 and abs(n - a) > grenzen[c] * max(abs(a), 1):
                    gruende.append(f"{KURZ[c]} {a:.1f}|{n:.1f}")
            elif abs(n - a) > (1 if c == "zaehler_starts" else 0.2):
                gruende.append(f"{KURZ[c]} {a:.1f}|{n:.1f}")
        if gruende:
            auff.append(f"   {WOCHENTAG[d.weekday()]} {d:%d.%m.%Y} ({minuten.get(d, 0)} min): " + ", ".join(gruende))
    print(f"Auffaellige Tage (Energie > 3 %, Starts > 1, Betriebs-h > 0.2, ein Wert fehlt): {len(auff)} von {len(tage)}")
    for z in auff[:40]:
        print(z)
    if len(auff) > 40:
        print(f"   ... und {len(auff) - 40} weitere")
    print()

for d in ([] if LANG else tage):
    m = minuten.get(d, 0)
    hinweis = "" if m >= 1430 else f"   ACHTUNG: nur {m} von 1440 Minuten in TimescaleDB – Tag unvollstaendig"
    print(f"{WOCHENTAG[d.weekday()]} {d:%d.%m.}  ({m} min){hinweis}")
    for c in spalten:
        a, n = alt.get((d, c)), neu.get((d, c))
        fa = "   -   " if a is None else f"{a:7.2f}"
        fn = "   -   " if n is None else f"{n:7.2f}"
        print(f"   {KURZ[c]:12s} {fa} | {fn}  {pct(a, n)}")
    print()

for variante in ("ohne", "mit"):
    bins = sorted({b for v, b in list(cop_alt) + list(cop_neu) if v == variante})
    print(f"COP je Aussentemperatur, {variante} Enteisung  (n = Minuten in TimescaleDB)")
    for b in bins:
        a, n = cop_alt.get((variante, b)), cop_neu.get((variante, b))
        fa = "   -  " if a is None else f"{a:6.2f}"
        fn = "   -  " if n is None else f"{n:6.2f}"
        print(f"   {b:+3d} °C  {fa} | {fn}  {pct(a, n):>9s}   n={cop_n.get((variante, b), 0)}")
    print()

print("Erwartung: zwei unabhaengige Telegrafs lesen zu leicht verschiedenen 10-s-Zeitpunkten.\n"
      "Energie/Strom innerhalb +-3 %, Starts und Betriebsstunden gleich (+-1 bzw. +-0.1 h),\n"
      "COP je Bin mit n >= 60 innerhalb +-5 %. Bins mit kleinem n schwanken staerker.\n"
      "Systematische Abweichung in eine Richtung ueber alle Groessen = Fehler im Nachbau.")
