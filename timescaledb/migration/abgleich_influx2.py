#!/usr/bin/env python3
"""
Abgleich InfluxDB2 <-> TimescaleDB nach dem Abschalten des alten telegraf.

Liest beide Datenbanken NUR (InfluxDB2 per Query-API, TimescaleDB per SELECT).
Nutzt Zuordnung, Skalierung und Import-Stand aus import_influx2.py.

Zeitraeume je Quelle (Job):
  Historie   vor der Import-Grenze  -> aus InfluxDB2 importiert, muss exakt stimmen
  Parallel   Grenze bis Abschaltung -> beide telegrafs liefen, Zaehlung ca. gleich
  Umschalt   Tag der Abschaltung    -> nur Luecken pruefen
  nur neu    danach                 -> InfluxDB2 muss leer sein

Bewusste Abweichungen, die das Skript herausrechnet:
  * wp/heizkreis: Werte < -3276 (Modbus-Fehlwert 0x8000, 21_fehlwert_8000.sql)
  * wp: Aussentemperaturen ausserhalb -40..50 degC (20_plausibilitaet_at.sql)
  * Fronius: Werte ohne gueltigen Scale-Factor -> NULL (als "SF?" markiert)

Aufruf auf dem Pi (Token mit Lesezugriff auf KNV, TA, Shelly, Fronius):
    read -rs INFLUX_TOKEN && export INFLUX_TOKEN
    python3 timescaledb/migration/abgleich_influx2.py status
    nohup python3 timescaledb/migration/abgleich_influx2.py luecken > ~/abgleich_luecken.log 2>&1 &

Befehle (optional danach Job-Namen, z.B. "zaehlen uvr1611"):
    status            Import-Stand, erster/letzter Punkt je Seite, Tage seit Grenze  (< 1 min)
    ausrichtung       Sekunden-Raster der Zeitstempel, Punkte je Minute             (< 1 min)
    luecken           Luecken > 5 min in TimescaleDB, je Luecke: hat InfluxDB2 dort Daten?
    werte [tag ...]   Stichproben: Historie Punkt fuer Punkt, Paralleltag als Minutenmittel
    zaehlen           Punkte je Tag und Feld, ganze Historie (lang, im Hintergrund starten)
    alles             alle der Reihe nach

Bericht: ~/abgleich_influx2.txt (wird angehaengt), Details: ~/abgleich_*.csv
"""
import csv
import json
import statistics
import sys
import time
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

import import_influx2 as imp
from import_influx2 import UTC, flux, jobs, kreis_sql, lade_state, lies_tag, psql, skaliere

BERICHT = Path.home() / "abgleich_influx2.txt"
FEHLWERT = -3276.0
AT = {"aussentemp_bt1": (-40.0, 50.0), "aussenluft_bt28": (-40.0, 50.0)}
LUECKE_MIN = 5
TOL_PARALLEL = 0.01        # 1 % Unterschied je Tag erlaubt, wenn beide telegrafs liefen
FRONIUS = {"gen24", "gen24_smartmeter", "symo"}


# ===================================================================== Hilfen
def aus(msg=""):
    print(msg, flush=True)
    with open(BERICHT, "a", encoding="utf-8") as f:
        f.write(msg + "\n")


def iso(dt):
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def ts(s):
    """Influx-/Postgres-Zeitstring -> datetime (UTC), Nanosekunden werden abgeschnitten."""
    s = s.strip().replace(" ", "T").replace("Z", "+00:00")
    if "." in s:
        a, b = s.split(".", 1)
        i = 0
        while i < len(b) and b[i].isdigit():
            i += 1
        s = f"{a}.{b[:min(i, 6)].ljust(6, '0')}{b[i:]}"
    d = datetime.fromisoformat(s)
    return d if d.tzinfo else d.replace(tzinfo=UTC)


def fmt(dt):
    return "-" if dt is None else dt.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")


def flux_basis(j, von, bis, mit_sf=False):
    felder = sorted({k.split("_", 1)[1] for k in j["felder"]} | (set(j["sf_quellen"]) if mit_sf else set()))
    origins = " or ".join(f"r.Origin == {json.dumps(o, ensure_ascii=False)}" for o in j["origins"])
    ffilter = " or ".join(f"r._field == {json.dumps(f, ensure_ascii=False)}" for f in felder)
    return f'''
from(bucket: {json.dumps(j["bucket"], ensure_ascii=False)})
  |> range(start: {iso(von)}, stop: {iso(bis)})
  |> filter(fn: (r) => r._measurement == {json.dumps(j["measurement"], ensure_ascii=False)})
  |> filter(fn: (r) => {origins})
  |> filter(fn: (r) => {ffilter})
  |> filter(fn: (r) => not exists r.host)'''


def wertfilter(j):
    """Dieselben Regeln wie 21_fehlwert_8000.sql / 20_plausibilitaet_at.sql / 91_processor_plausibilitaet."""
    if j["tabelle"] not in ("wp", "heizkreis"):
        return ""
    bed = f"float(v: r._value) >= {FEHLWERT}"
    for key, c in j["felder"].items():
        if c in AT:
            lo, hi = AT[c]
            f = json.dumps(key.split("_", 1)[1], ensure_ascii=False)
            bed += f" and (r._field != {f} or (float(v: r._value) >= {lo} and float(v: r._value) <= {hi}))"
    return f"\n  |> filter(fn: (r) => {bed})"


def bereinigt(j, spalte, v):
    """True, wenn TimescaleDB diesen Influx-Wert bewusst auf NULL gesetzt hat."""
    if v is None or j["tabelle"] not in ("wp", "heizkreis"):
        return False
    if v < FEHLWERT:
        return True
    return spalte in AT and not AT[spalte][0] <= v <= AT[spalte][1]


def auswahl(namen):
    J, _ = jobs()
    return {k: j for k, j in J.items() if not namen or k in namen or j["tabelle"] in namen}


def grenzen(J):
    st = lade_state()
    return {jid: (ts(st[jid]["grenze"]) if jid in st else None) for jid in J}


_alt_ende = {}


def alt_ende(j):
    """Letzter Punkt in InfluxDB2 (letzte 60 Tage)."""
    if j["id"] not in _alt_ende:
        jetzt = datetime.now(UTC)
        q = flux_basis(j, jetzt - timedelta(days=60), jetzt) + '\n  |> last()\n  |> keep(columns: ["_time"])'
        zeiten = [ts(r["_time"]) for r in flux(q) if r.get("_time")]
        _alt_ende[j["id"]] = max(zeiten) if zeiten else None
    return _alt_ende[j["id"]]


def spalten(j):
    return sorted(set(j["felder"].values()))


def phase(tag, grenze, ende):
    """tag = date (UTC)."""
    if grenze is None or tag < grenze.date():
        return "Historie"
    if ende is not None and tag == ende.date():
        return "Umschalt"
    if ende is not None and tag < ende.date():
        return "Parallel" if tag > grenze.date() else "Grenztag"
    return "nur neu"


# ===================================================================== status
def cmd_status(J):
    G = grenzen(J)
    aus("Job                Import-Grenze        Influx letzter Punkt  TS erster Punkt      TS letzter Punkt     TS erster ab Grenze")
    for jid, j in J.items():
        r = psql(f"SELECT min(time), max(time) FROM raw.{j['tabelle']} WHERE true{kreis_sql(j)};", csv_out=True)
        mn, mx = (ts(r[0][0]) if r and r[0][0] else None), (ts(r[0][1]) if r and r[0][1] else None)
        ab = imp.erster_neuer(j, ab=G[jid].isoformat()) if G[jid] else None
        aus(f"{jid:18s} {fmt(G[jid]):20s} {fmt(alt_ende(j)):21s} {fmt(mn):20s} {fmt(mx):20s} {fmt(ts(ab) if ab else None)}")
    aus()
    aus("Zeilen je Tag in TimescaleDB seit dem fruehesten Grenztag (UTC); erwartet: wp/heizkreis/Fronius/Shelly 8640, uvr1611 1440 (60 s) bzw. 2880 (30 s, Import)")
    start = min((g for g in G.values() if g), default=datetime.now(UTC) - timedelta(days=7))
    start = start.replace(hour=0, minute=0, second=0, microsecond=0)
    tage = [(start + timedelta(days=i)).date() for i in range((datetime.now(UTC) - start).days + 1)]
    aus(f"{'Job':18s} " + " ".join(f"{t:%m-%d}" for t in tage))
    for jid, j in J.items():
        r = psql(f"SELECT to_char(time AT TIME ZONE 'UTC', 'YYYY-MM-DD'), count(*) FROM raw.{j['tabelle']} "
                 f"WHERE time >= '{start.isoformat()}'{kreis_sql(j)} GROUP BY 1;", csv_out=True)
        n = {a: int(b) for a, b in r}
        aus(f"{jid:18s} " + " ".join(f"{n.get(str(t), 0):5d}" for t in tage))
    u = J.get("uvr1611")
    if u and G.get("uvr1611"):
        ab = imp.erster_neuer(u, ab=G["uvr1611"].isoformat())
        e = alt_ende(u)
        aus()
        if ab and e and ts(ab) < e - timedelta(minutes=30):
            aus(f"ACHTUNG uvr1611: TimescaleDB hat schon ab {fmt(ts(ab))} Daten (vor der Abschaltung {fmt(e)}), "
                f"vermutlich CMI-Testlauf. 'import_influx2.py nachtrag uvr1611' wuerde nur bis dahin nachtragen.")
        elif e and G["uvr1611"] < e - timedelta(minutes=30):
            aus(f"uvr1611: Luecke {fmt(G['uvr1611'])} bis {fmt(ts(ab) if ab else None)} ist noch offen -> "
                f"'import_influx2.py nachtrag uvr1611' schliesst sie.")
        else:
            aus("uvr1611: Import-Grenze liegt an der Abschaltung, Nachtrag ist erledigt.")


# ===================================================================== ausrichtung
def cmd_ausrichtung(J):
    G = grenzen(J)
    aus("Sekunde in der Minute (Top 4) und Anteil Zeitstempel mit Sekundenbruchteil, je 14 Tage vor/nach der Grenze")
    for jid, j in J.items():
        g = G[jid] or datetime.now(UTC)
        for name, von, bis in (("Import", g - timedelta(days=14), g), ("live", g, datetime.now(UTC))):
            r = psql(f"SELECT floor(extract(second FROM time))::int, count(*), "
                     f"count(*) FILTER (WHERE time <> date_trunc('second', time)) FROM raw.{j['tabelle']} "
                     f"WHERE time >= '{von.isoformat()}' AND time < '{bis.isoformat()}'{kreis_sql(j)} GROUP BY 1;",
                     csv_out=True)
            n = sum(int(x[1]) for x in r)
            if not n:
                aus(f"  {jid:18s} {name:6s} keine Daten")
                continue
            bruch = sum(int(x[2]) for x in r)
            top = sorted(r, key=lambda x: -int(x[1]))[:4]
            aus(f"  {jid:18s} {name:6s} {n:8d} Zeilen, Bruchteil {100 * bruch / n:5.1f} %, Sekunden: "
                + ", ".join(f":{int(s):02d} {100 * int(c) / n:.0f} %" for s, c, _ in top))
        r = psql(f"SELECT n, count(*) FROM (SELECT time_bucket('1 minute', time), count(*) n FROM raw.{j['tabelle']} "
                 f"WHERE time >= now() - interval '7 days' AND time >= '{g.isoformat()}'{kreis_sql(j)} GROUP BY 1) x "
                 f"GROUP BY n ORDER BY n;", csv_out=True)
        if r:
            aus(f"  {jid:18s} live   Punkte je Minute (letzte 7 Tage): " + ", ".join(f"{a}x: {b}" for a, b in r))


# ===================================================================== luecken
def cmd_luecken(J):
    datei = Path.home() / "abgleich_luecken.csv"
    w = csv.writer(open(datei, "w", newline="", encoding="utf-8"), delimiter=";")
    w.writerow(["job", "von", "bis", "minuten", "influx_zeitpunkte", "bewertung"])
    for jid, j in J.items():
        t0 = time.time()
        r = psql(f"SELECT extract(epoch FROM prev), extract(epoch FROM time) FROM ("
                 f"SELECT time, lag(time) OVER (ORDER BY time) prev FROM raw.{j['tabelle']} WHERE true{kreis_sql(j)}) x "
                 f"WHERE time - prev > interval '{LUECKE_MIN} minutes' ORDER BY prev;", csv_out=True)
        lu = [(datetime.fromtimestamp(float(a), UTC), datetime.fromtimestamp(float(b), UTC)) for a, b in r]
        letzt = psql(f"SELECT extract(epoch FROM max(time)) FROM raw.{j['tabelle']} WHERE true{kreis_sql(j)};", csv_out=True)
        if letzt and letzt[0][0]:
            m = datetime.fromtimestamp(float(letzt[0][0]), UTC)
            if datetime.now(UTC) - m > timedelta(minutes=LUECKE_MIN):
                lu.append((m, datetime.now(UTC)))
        def influx_n(a, b):
            # count() je Reihe (Feld) und davon das Maximum; kein group(), weil die Feldtypen gemischt sind
            q = flux_basis(j, a, b) + '\n  |> count()\n  |> keep(columns: ["_value"])'
            return max((int(r["_value"]) for r in flux(q) if r.get("_value", "").isdigit()), default=0)
        e = alt_ende(j)
        if e:   # Positivkontrolle: die letzte Stunde vor der Abschaltung muss Punkte liefern
            k = influx_n(e - timedelta(hours=1), e + timedelta(seconds=1))
            aus(f"{jid:18s} Kontrolle: Influx-Abfrage liefert in der Stunde vor {fmt(e)} {k} Zeitpunkte"
                + ("" if k > 0 else "  -> ABFRAGE DEFEKT, Ergebnis unten nicht verwertbar"))
        fuellbar, leer, summe_f = [], 0, 0.0
        for a, b in lu:
            n = influx_n(a + timedelta(seconds=1), b - timedelta(seconds=1))
            minuten = (b - a).total_seconds() / 60
            bew = "Influx hat Daten" if n >= 3 else "auch in Influx leer"
            w.writerow([jid, fmt(a), fmt(b), f"{minuten:.0f}", n, bew])
            if n >= 3:
                fuellbar.append((a, b, minuten, n))
                summe_f += minuten
            else:
                leer += 1
        aus(f"{jid:18s} {len(lu):4d} Luecken > {LUECKE_MIN} min, davon {leer} auch in InfluxDB2 leer, "
            f"{len(fuellbar)} mit Influx-Daten ({summe_f / 60:.1f} h)  [{time.time() - t0:.0f} s]")
        for a, b, minuten, n in fuellbar[:25]:
            aus(f"      {fmt(a)} bis {fmt(b)}  {minuten:7.0f} min, Influx {n} Zeitpunkte")
        if len(fuellbar) > 25:
            aus(f"      ... {len(fuellbar) - 25} weitere in {datei}")
    aus(f"Alle Luecken: {datei}")


# ===================================================================== werte
def ts_zeilen(j, von, bis):
    sp = spalten(j)
    r = psql(f"SELECT extract(epoch FROM time), {', '.join(sp)} FROM raw.{j['tabelle']} "
             f"WHERE time >= '{von.isoformat()}' AND time < '{bis.isoformat()}'{kreis_sql(j)};", csv_out=True)
    return {round(float(x[0]) * 1000): {c: (float(v) if v != "" else None) for c, v in zip(sp, x[1:])} for x in r}


def influx_zeilen(j, von, bis):
    z = lies_tag(j, von, bis)
    stat = {"ohne_sf": 0}
    if j["sf"]:
        for zeile in z.values():
            skaliere(j, zeile, stat)
    quelle = {c: k for k, c in j["felder"].items()}
    out = {}
    for t, zeile in z.items():
        werte = {c: zeile.get(quelle[c]) for c in spalten(j)}
        if any(v is not None for v in werte.values()):     # wie der Import: leere Zeilen nicht schreiben
            out[round(ts(t).timestamp() * 1000)] = werte
    return out


def werte_historie(j, tag):
    von = datetime.combine(tag, datetime.min.time(), UTC)
    bis = von + timedelta(days=1)
    I, T = influx_zeilen(j, von, bis), ts_zeilen(j, von, bis)
    nur_i = len(I.keys() - T.keys())
    nur_t = len(T.keys() - I.keys())
    zaehl = defaultdict(lambda: defaultdict(int))
    bsp = {}
    for k in I.keys() & T.keys():
        for c in spalten(j):
            a, b = I[k][c], T[k][c]
            if a is None and b is None:
                continue
            if a is not None and b is not None and abs(a - b) <= 1e-6 * max(1.0, abs(a)):
                zaehl[c]["gleich"] += 1
                continue
            art = ("bereinigt" if bereinigt(j, c, a) else "fehlt in TS") if b is None else \
                  ("nur in TS" if a is None else "anders")
            zaehl[c][art] += 1
            if art != "bereinigt":
                bsp.setdefault((c, art), f"{datetime.fromtimestamp(k / 1000, UTC):%H:%M:%S} influx={a} ts={b}")
    gleich = sum(v["gleich"] for v in zaehl.values())
    probleme = {c: {a: n for a, n in v.items() if a not in ("gleich", "bereinigt")} for c, v in zaehl.items()}
    probleme = {c: v for c, v in probleme.items() if v}
    ber = sum(v["bereinigt"] for v in zaehl.values())
    status = "OK" if not probleme and not nur_i and not nur_t else "PRUEFEN"
    aus(f"  {j['id']:18s} {tag}  Zeitpunkte Influx {len(I)}, TS {len(T)}, nur Influx {nur_i}, nur TS {nur_t}; "
        f"Werte gleich {gleich}, bereinigt {ber}  -> {status}")
    for c, v in list(probleme.items())[:10]:
        aus(f"      {c}: " + ", ".join(f"{a} {n} (z.B. {bsp.get((c, a), '')})" for a, n in v.items()))


def werte_parallel(j, tag):
    von = datetime.combine(tag, datetime.min.time(), UTC)
    bis = von + timedelta(days=1)
    I = influx_zeilen(j, von, bis)
    im = defaultdict(lambda: defaultdict(list))
    for k, z in I.items():
        m = k // 60000
        for c, v in z.items():
            if v is not None and not bereinigt(j, c, v):
                im[m][c].append(v)
    sp = spalten(j)
    r = psql(f"SELECT (extract(epoch FROM time_bucket('1 minute', time)) / 60)::bigint, "
             + ", ".join(f"avg({c})" for c in sp)
             + f" FROM raw.{j['tabelle']} WHERE time >= '{von.isoformat()}' AND time < '{bis.isoformat()}'{kreis_sql(j)} GROUP BY 1;",
             csv_out=True)
    tm = {int(x[0]): {c: (float(v) if v != "" else None) for c, v in zip(sp, x[1:])} for x in r}
    gem = sorted(im.keys() & tm.keys())
    aus(f"  {j['id']:18s} {tag}  Minuten Influx {len(im)}, TS {len(tm)}, gemeinsam {len(gem)}")
    datei = Path.home() / "abgleich_werte_parallel.csv"
    neu = not datei.exists()
    with open(datei, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f, delimiter=";")
        if neu:
            w.writerow(["job", "tag", "spalte", "minuten", "median_influx", "median_ts", "verhaeltnis", "mittl_diff", "p95_absdiff", "flag"])
        auff = []
        for c in sp:
            paare = [(statistics.fmean(im[m][c]), tm[m][c]) for m in gem if im[m].get(c) and tm[m].get(c) is not None]
            if not paare:
                if any(im[m].get(c) for m in im):
                    auff.append(f"{c}: keine gemeinsamen Minuten")
                continue
            a = [p[0] for p in paare]
            b = [p[1] for p in paare]
            d = sorted(abs(x - y) for x, y in paare)
            ma, mb = statistics.median(a), statistics.median(b)
            v = (mb / ma) if abs(ma) > 1e-9 else (1.0 if abs(mb) < 1e-9 else float("inf"))
            p95 = d[int(0.95 * (len(d) - 1))]
            bias = statistics.fmean(y - x for x, y in paare)
            skala = max(abs(ma), abs(mb), 1e-9)
            flag = ""
            if abs(v - 1) > 0.05 and skala > 0.5:
                flag = "Skalierung?"
            elif p95 > 0.10 * skala and p95 > 0.5:
                flag = "streut"
            w.writerow([j["id"], tag, c, len(paare), f"{ma:.4g}", f"{mb:.4g}", f"{v:.4f}", f"{bias:.4g}", f"{p95:.4g}", flag])
            if flag:
                auff.append(f"{c}: {flag} (Median Influx {ma:.4g}, TS {mb:.4g}, p95 |Diff| {p95:.4g}, n={len(paare)})")
    for t in auff:
        aus(f"      {t}")
    if not auff:
        aus("      alle Spalten: Minutenmittel stimmen ueberein (Verhaeltnis der Mediane 0,95..1,05, p95-Abweichung < 10 %)")


def cmd_werte(J, tage):
    G = grenzen(J)
    aus("Historie: dieselben Zeitpunkte muessen dieselben Werte haben (Fronius nach Scale-Factor).")
    for jid, j in J.items():
        if not G[jid]:
            aus(f"  {jid}: kein Import-Stand")
            continue
        if tage:
            ziel = [d for d in tage if d < G[jid].date()]
        else:
            r = psql(f"SELECT min(time) FROM raw.{j['tabelle']} WHERE true{kreis_sql(j)};", csv_out=True)
            a = ts(r[0][0]).date() + timedelta(days=15)
            e = G[jid].date() - timedelta(days=2)
            ziel = [a, a + (e - a) / 2, e] if e > a else []
        for d in ziel:
            werte_historie(j, d)
    aus()
    aus("Paralleltag: beide telegrafs gleichzeitig, verglichen werden Minutenmittel (unabhaengige Messzeitpunkte).")
    for jid, j in J.items():
        e = alt_ende(j)
        if not G[jid] or not e:
            continue
        d = (e - timedelta(days=1)).date()
        if d <= G[jid].date():
            aus(f"  {jid:18s} kein voller Paralleltag (Grenze {fmt(G[jid])}, Influx bis {fmt(e)})")
            continue
        werte_parallel(j, d)


# ===================================================================== zaehlen
def cmd_zaehlen(J, nur_tage=None):
    G = grenzen(J)
    datei = Path.home() / "abgleich_tage.csv"
    w = csv.writer(open(datei, "w", newline="", encoding="utf-8"), delimiter=";")
    w.writerow(["job", "tag", "phase", "spalte", "influx", "timescale", "diff"])
    for jid, j in J.items():
        t0 = time.time()
        sp = spalten(j)
        e = alt_ende(j)
        r = psql(f"SELECT min(time) FROM raw.{j['tabelle']} WHERE true{kreis_sql(j)};", csv_out=True)
        if not r or not r[0][0]:
            aus(f"{jid}: keine Daten in TimescaleDB")
            continue
        # psql liefert min(time) in der Zeitzone der Datenbank (Wien) -> erst nach UTC, sonst
        # liegen die Monatsgrenzen auf 23:00 UTC und der Monatsletzte wird zerteilt
        m = ts(r[0][0]).astimezone(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        ende = datetime.now(UTC)
        ic, tc, tz = defaultdict(int), defaultdict(int), defaultdict(int)
        if nur_tage:
            fenster = [(datetime.combine(d, datetime.min.time(), UTC),
                        datetime.combine(d, datetime.min.time(), UTC) + timedelta(days=1)) for d in sorted(nur_tage)]
        else:
            fenster = []
            while m < ende:
                n = m.replace(year=m.year + 1, month=1) if m.month == 12 else m.replace(month=m.month + 1)
                fenster.append((m, n))
                m = n
        for m, n in fenster:
            if m >= ende:
                continue
            q = (flux_basis(j, m, min(n, ende)) + wertfilter(j)
                 + '\n  |> aggregateWindow(every: 1d, fn: count, createEmpty: false, timeSrc: "_start")'
                 + '\n  |> keep(columns: ["_time", "_value", "_field", "Origin"])')
            for x in flux(q):
                c = j["felder"].get(f'{x.get("Origin")}_{x.get("_field")}')
                if c and x.get("_value", "").isdigit():
                    ic[(x["_time"][:10], c)] += int(x["_value"])
            for x in psql(f"SELECT to_char(time AT TIME ZONE 'UTC', 'YYYY-MM-DD'), count(*), "
                          + ", ".join(f"count({c})" for c in sp)
                          + f" FROM raw.{j['tabelle']} WHERE time >= '{m.isoformat()}' AND time < '{n.isoformat()}'"
                          f"{kreis_sql(j)} GROUP BY 1;", csv_out=True):
                tz[x[0]] += int(x[1])
                for c, v in zip(sp, x[2:]):
                    tc[(x[0], c)] += int(v)
        tage = sorted({k[0] for k in ic} | {k[0] for k in tc})
        stat = defaultdict(lambda: {"tage": 0, "abw_tage": set(), "i": 0, "t": 0})
        for tag in tage:
            ph = phase(datetime.fromisoformat(tag).date(), G[jid], e)
            s = stat[ph]
            s["tage"] += 1
            for c in sp:
                a, b = ic.get((tag, c), 0), tc.get((tag, c), 0)
                s["i"] += a
                s["t"] += b
                if a == b:
                    continue
                if ph == "Historie" or (ph in ("Parallel", "Grenztag") and abs(a - b) > TOL_PARALLEL * max(a, b)) \
                        or (ph == "nur neu" and a > 0):
                    s["abw_tage"].add(tag)
                    w.writerow([jid, tag, ph, c, a, b, b - a])
        teile = []
        for ph in ("Historie", "Grenztag", "Parallel", "Umschalt", "nur neu"):
            if ph in stat:
                s = stat[ph]
                rel = f"{100 * (s['t'] - s['i']) / s['i']:+.2f} %" if s["i"] else "Influx 0"
                teile.append(f"{ph} {s['tage']} T: {len(s['abw_tage'])} T abweichend, Summe TS-Influx {rel}")
        aus(f"{jid:18s} " + " | ".join(teile) + f"  [{(time.time() - t0) / 60:.1f} min]")
        abw = sorted(set().union(*[s["abw_tage"] for s in stat.values()])) if stat else []
        if abw:
            aus(f"      abweichende Tage: {', '.join(abw[:12])}{' ...' if len(abw) > 12 else ''}"
                + ("  (Fronius: weniger in TS = Werte ohne gueltigen SF)" if j["tabelle"] in FRONIUS else ""))
    aus(f"Details: {datei}")


# ===================================================================== main
if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    rest = sys.argv[2:]
    if cmd not in ("status", "ausrichtung", "luecken", "werte", "zaehlen", "alles"):
        sys.exit(__doc__)
    tage = [datetime.fromisoformat(a).date() for a in rest if a[:2] == "20"]
    if "monatsende" in rest:      # Monatsletzte ab Nov 2024 bis heute
        d = datetime(2024, 12, 1).date()
        while d <= datetime.now(UTC).date():
            tage.append(d - timedelta(days=1))
            d = (d.replace(year=d.year + 1, month=1) if d.month == 12 else d.replace(month=d.month + 1))
    rest = [a for a in rest if a != "monatsende"]
    J = auswahl([a for a in rest if a[:2] != "20"])
    aus(f"\n===== abgleich_influx2.py {' '.join(sys.argv[1:])}  ({datetime.now():%Y-%m-%d %H:%M}) =====")
    schritte = ["status", "ausrichtung", "werte", "luecken", "zaehlen"] if cmd == "alles" else [cmd]
    for s in schritte:
        aus(f"\n--- {s}")
        t0 = time.time()
        if s == "status":
            cmd_status(J)
        elif s == "ausrichtung":
            cmd_ausrichtung(J)
        elif s == "luecken":
            cmd_luecken(J)
        elif s == "werte":
            cmd_werte(J, tage)
        elif s == "zaehlen":
            cmd_zaehlen(J, tage)
        aus(f"--- {s} fertig ({(time.time() - t0) / 60:.1f} min)")
