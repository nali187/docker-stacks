#!/usr/bin/env python3
"""
Ziel 4, Schritt 1: Bestandsaufnahme InfluxDB2 (nur lesen).

Fuer jedes Feld aus docs/feldmapping-influx2.csv, das nach TimescaleDB
uebernommen werden soll (neu_tabelle gesetzt), zaehlt das Skript die Punkte
pro Monat - ueber die ganze Historie und getrennt nach Tag-Kombination
(Origin, host, ...). Daraus folgt, was die Migration abdecken muss:
  - Zeitraum je Quelle (erster / letzter Monat)
  - Messintervall (Sekunden pro Punkt) und ob es sich geaendert hat
  - Luecken (Monate mit deutlich weniger Punkten)
  - abweichende Tag-Kombinationen (z.B. umbenannte Origin)
  - fehlende Felder (in der Zuordnung, aber nie in InfluxDB2)
Fronius: zusaetzlich die *_SF-Felder, die fuer die Skalierung noetig sind.

Aufruf auf dem Pi (Token mit Lesezugriff auf KNV, TA, Shelly, Fronius):
    read -rs INFLUX_TOKEN && export INFLUX_TOKEN
    python3 ~/docker-stacks/timescaledb/migration/inventar_influx2.py

Laufzeit: einige Minuten (zaehlt die gesamte Historie).
Ergebnis: Zusammenfassung am Bildschirm, Monatswerte in ~/inventar_influx2.csv
"""
import csv
import io
import json
import os
import statistics
import sys
import time
import urllib.request
from collections import defaultdict
from pathlib import Path

INFLUX_URL = os.environ.get("INFLUX_URL", "http://localhost:8086")
ORG = os.environ.get("INFLUX_ORG", "Neubauer")
TOKEN = os.environ.get("INFLUX_TOKEN")
MAPPING = Path(__file__).resolve().parents[2] / "docs/feldmapping-influx2.csv"
OUT = Path.home() / "inventar_influx2.csv"
SEK_MONAT = 30.44 * 86400

if not TOKEN:
    sys.exit("INFLUX_TOKEN fehlt:  read -rs INFLUX_TOKEN && export INFLUX_TOKEN")


def flux(q):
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
    # Jede Tabelle im Ergebnis bringt ihre eigene Kopfzeile mit (Leerzeile davor).
    # Serien mit unterschiedlichen Tags haben unterschiedliche Spalten -> Kopf je Block lesen.
    rows, header = [], None
    for zeile in csv.reader(io.StringIO(raw)):
        if not any(zeile):
            header = None
        elif header is None or (len(zeile) > 2 and zeile[1] == "result"):
            header = zeile
        else:
            rows.append(dict(zip(header, zeile)))
    return rows


# ---------------------------------------------------------------- Zuordnung lesen
soll = defaultdict(set)          # (bucket, measurement) -> {feld}
ziel = {}                        # (bucket, origin, feld) -> tabelle.spalte
with open(MAPPING, encoding="utf-8") as f:
    for r in csv.DictReader(f, delimiter=";"):
        if r["neu_tabelle"]:
            soll[(r["alt_bucket"], r["alt_measurement"])].add(r["alt_feld"])
            ziel[(r["alt_bucket"], r["alt_origin"], r["alt_feld"])] = f'{r["neu_tabelle"]}.{r["neu_spalte"]}'

# ---------------------------------------------------------------- zaehlen
SYSTEM = {"result", "table", "_start", "_stop", "_time", "_value", "_field", "_measurement", ""}
monat = defaultdict(dict)        # (bucket, tags, feld) -> {YYYY-MM: punkte}
for (bucket, meas), felder in sorted(soll.items()):
    filt = " or ".join('r._field == "%s"' % x.replace('"', '\\"') for x in sorted(felder))
    if bucket == "Fronius":
        filt += ' or r._field =~ /_SF/'
    t0 = time.time()
    print(f"zaehle {bucket}/{meas} ({len(felder)} Felder) ...", end="", flush=True)
    rows = flux(f'''
from(bucket: "{bucket}")
  |> range(start: 0)
  |> filter(fn: (r) => r._measurement == "{meas}")
  |> filter(fn: (r) => {filt})
  |> aggregateWindow(every: 1mo, fn: count, createEmpty: false, timeSrc: "_start")''')
    print(f" {len(rows)} Monatswerte, {time.time() - t0:.0f} s")
    for r in rows:
        tags = tuple(sorted((k, v) for k, v in r.items() if k not in SYSTEM and v))
        monat[(bucket, tags, r["_field"])][r["_time"][:7]] = int(r["_value"])

with open(OUT, "w", newline="", encoding="utf-8") as f:
    w = csv.writer(f, delimiter=";")
    w.writerow(["bucket", "tags", "feld", "monat", "punkte"])
    for (b, tags, feld), m in sorted(monat.items()):
        for mo, n in sorted(m.items()):
            w.writerow([b, ",".join(f"{k}={v}" for k, v in tags), feld, mo, n])

# ---------------------------------------------------------------- Zusammenfassung
print(f"\nMonatswerte: {OUT}\n")
gruppen = defaultdict(list)      # (bucket, tags) -> [(feld, monate)]
for (b, tags, feld), m in monat.items():
    gruppen[(b, tags)].append((feld, m))

for (b, tags), liste in sorted(gruppen.items()):
    origin = dict(tags).get("Origin", "")
    alle = sorted({mo for _, m in liste for mo in m})
    print(f"== {b}  {' '.join(f'{k}={v}' for k, v in tags)}")
    print(f"   {len(liste)} Felder, {alle[0]} bis {alle[-1]} ({len(alle)} Monate mit Daten)")
    # Intervall je Monat aus dem Feld mit den meisten Punkten (volle Monate)
    ref = max(liste, key=lambda x: sum(x[1].values()))[1]
    voll = sorted(ref)[1:-1] or sorted(ref)
    median_n = statistics.median(ref[mo] for mo in voll)
    iv = {mo: SEK_MONAT / ref[mo] for mo in voll if ref[mo] >= 0.5 * median_n}   # Luecken-Monate nicht werten
    if iv:
        med = statistics.median(iv.values())
        print(f"   Intervall typisch {med:.0f} s/Punkt", end="")
        wechsel = []
        prev = None
        for mo in sorted(iv):
            stufe = round(iv[mo] / 5) * 5 or round(iv[mo])
            if prev is not None and abs(stufe - prev) > max(5, 0.3 * prev):
                wechsel.append(f"{mo}: {prev}->{stufe} s")
            prev = stufe
        print(f", Wechsel: {', '.join(wechsel)}" if wechsel else ", gleichbleibend")
        luecken = [mo for mo in voll if ref[mo] < 0.5 * median_n]
        j0, m0 = map(int, alle[0].split("-")); j1, m1 = map(int, alle[-1].split("-"))
        spanne = [f"{(j0 * 12 + m0 - 1 + i) // 12}-{(m0 - 1 + i) % 12 + 1:02d}"
                  for i in range((j1 * 12 + m1) - (j0 * 12 + m0) + 1)]
        fehlende = [mo for mo in spanne if mo not in ref]
        if luecken or fehlende:
            print(f"   Luecken (<50 % der ueblichen Punkte): {', '.join(luecken + [m + ' (0)' for m in fehlende])}")
    # Felder mit abweichendem Zeitraum
    for feld, m in sorted(liste):
        mos = sorted(m)
        if mos[0] != alle[0] or mos[-1] != alle[-1]:
            print(f"   abweichend: {feld}: {mos[0]} bis {mos[-1]}")
    unbekannt = [feld for feld, _ in liste
                 if (b, origin, feld) not in ziel and not feld.endswith("_SF") and "_SF " not in feld]
    if unbekannt:
        print(f"   Tag-Kombination nicht in der Zuordnung: {len(unbekannt)} Felder (z.B. {unbekannt[0]})")
    print()

gefunden = {(b, dict(t).get("Origin", ""), f) for (b, t, f) in monat}
nie = sorted(k for k in ziel if k not in gefunden)
if nie:
    print("In der Zuordnung, aber nie in InfluxDB2 gefunden:")
    for b, o, f in nie:
        print(f"   {b} / {o} / {f}")
