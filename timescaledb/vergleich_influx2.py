#!/usr/bin/env python3
"""
Abnahme Ziel 3: Stundenenergien InfluxDB2 (Bucket "Calc", alte Flux-Tasks)
gegen TimescaleDB (calc.wp_1h, Stufe A = 1:1-Nachbau).

Liest InfluxDB2 NUR (HTTP-Query-API), aendert dort nichts.

Aufruf auf dem Pi:
    read -rs INFLUX_TOKEN && export INFLUX_TOKEN     # Read-Token fuer Bucket Calc
    python3 ~/docker-stacks/timescaledb/vergleich_influx2.py [stunden]   # Default 24

Erwartung: Beide Seiten messen dasselbe Geraet, aber zu leicht verschiedenen
10-s-Zeitpunkten (zwei unabhaengige Telegrafs). Stundensummen sollten daher
innerhalb weniger Prozent uebereinstimmen; systematische Abweichungen ueber
alle Stunden deuten auf einen Fehler im Nachbau.
"""
import csv
import io
import json
import os
import subprocess
import sys
import urllib.request
from datetime import datetime, timezone

INFLUX_URL = os.environ.get("INFLUX_URL", "http://localhost:8086")
ORG = os.environ.get("INFLUX_ORG", "Neubauer")
TOKEN = os.environ.get("INFLUX_TOKEN")
HOURS = int(sys.argv[1]) if len(sys.argv) > 1 else 24

# Flux-Feld (Measurement "WP Leistung 1m") -> Spalte calc.wp_1h
MAPPING = {
    "WP Heizen":   "a_heizen_kwh",
    "WP WWB":      "a_ww_kwh",
    "WP Enteisen": "a_enteisen_kwh",
    "WP Gesamt":   "a_gesamt_kwh",
    "WP Energie":  "strom_kwh",
}

if not TOKEN:
    sys.exit("INFLUX_TOKEN fehlt:  read -rs INFLUX_TOKEN && export INFLUX_TOKEN")

# ---------------------------------------------------------------- InfluxDB2
flux = f'''
from(bucket: "Calc")
  |> range(start: -{HOURS}h)
  |> filter(fn: (r) => r._measurement == "WP Leistung 1m" and r.Origin == "Task")
  |> filter(fn: (r) => {" or ".join(f'r._field == "{f}"' for f in MAPPING)})
  |> aggregateWindow(every: 1h, fn: sum, createEmpty: false, timeSrc: "_start")
  |> map(fn: (r) => ({{ r with _value: r._value / 60.0 }}))
  |> keep(columns: ["_time", "_field", "_value"])
'''
req = urllib.request.Request(
    f"{INFLUX_URL}/api/v2/query?org={ORG}",
    data=json.dumps({"query": flux, "type": "flux",
                     "dialect": {"header": True, "annotations": []}}).encode(),
    headers={"Authorization": f"Token {TOKEN}",
             "Content-Type": "application/json",
             "Accept": "application/csv"},
    method="POST")
try:
    raw = urllib.request.urlopen(req, timeout=60).read().decode()
except Exception as e:
    sys.exit(f"InfluxDB-Abfrage fehlgeschlagen: {e}")

alt = {}  # (stunde_utc, spalte) -> kWh
for row in csv.DictReader(io.StringIO(raw)):
    if not row.get("_time") or row["_time"] == "_time":
        continue
    t = datetime.fromisoformat(row["_time"].replace("Z", "+00:00"))
    alt[(t, MAPPING[row["_field"]])] = float(row["_value"])

# ---------------------------------------------------------------- TimescaleDB
cols = list(MAPPING.values())
sql = (f"SELECT extract(epoch FROM bucket)::bigint, minuten, {', '.join(cols)} FROM calc.wp_1h "
       f"WHERE bucket >= now() - interval '{HOURS} hours' "
       f"AND bucket + interval '1 hour' <= now() - interval '30 minutes' "
       f"ORDER BY bucket")
out = subprocess.run(
    ["docker", "exec", "timescaledb", "psql", "-U", "postgres", "-d", "home",
     "-At", "-F", ",", "-c", sql],
    capture_output=True, text=True, check=True).stdout

neu, minuten = {}, {}
for line in out.strip().splitlines():
    parts = line.split(",")
    t = datetime.fromtimestamp(int(parts[0]), tz=timezone.utc)
    minuten[t] = int(parts[1])
    for c, v in zip(cols, parts[2:]):
        neu[(t, c)] = float(v) if v else 0.0

# ---------------------------------------------------------------- Vergleich
stunden = sorted(t for t in minuten if minuten[t] >= 55)   # nur volle Stunden
if not stunden:
    sys.exit("Noch keine vollstaendige Stunde in TimescaleDB (>= 55 Minuten).")

def pct(a, n):
    return "    -" if abs(a) < 0.05 else f"{(n - a) / abs(a) * 100:+6.1f}%"

kurz = {"a_heizen_kwh": "Heizen", "a_ww_kwh": "WW", "a_enteisen_kwh": "Enteis",
        "a_gesamt_kwh": "Gesamt", "strom_kwh": "Strom"}
print(f"Stundenenergie kWh  alt (InfluxDB2 Calc) | neu (TimescaleDB Stufe A) | Abweichung")
print(f"{'Stunde (Ortszeit)':17s} " + " ".join(f"{kurz[c]:>22s}" for c in cols))
summe_alt = {c: 0.0 for c in cols}
summe_neu = {c: 0.0 for c in cols}
for t in stunden:
    cells = []
    for c in cols:
        a, n = alt.get((t, c)), neu.get((t, c), 0.0)
        if a is None:
            cells.append(f"{'(alt fehlt)':>22s}")
            continue
        summe_alt[c] += a
        summe_neu[c] += n
        cells.append(f"{a:6.2f}|{n:6.2f} {pct(a, n):>8s}")
    print(f"{t.astimezone().strftime('%d.%m. %H:%M'):17s} " + " ".join(cells))
print("-" * (18 + 23 * len(cols)))
print(f"{'SUMME':17s} " + " ".join(
    f"{summe_alt[c]:6.2f}|{summe_neu[c]:6.2f} {pct(summe_alt[c], summe_neu[c]):>8s}" for c in cols))
print(f"\n{len(stunden)} volle Stunden verglichen. Abnahmekriterium (Vorschlag): "
      f"Summe Gesamt und Strom innerhalb +-3 %, keine einseitige Tendenz ueber alle Stunden.")
