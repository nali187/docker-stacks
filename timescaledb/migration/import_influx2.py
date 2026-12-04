#!/usr/bin/env python3
"""
Ziel 4: InfluxDB2-Historie -> TimescaleDB raw.*  (InfluxDB2 wird nur gelesen)

Uebernimmt die Rohdaten nach docs/feldmapping-influx2.csv in die Tabellen, die
telegraf-haus heute beschreibt. Die calc-Aggregate werden danach aus diesen
Rohdaten neu gerechnet (Calc-Bucket wird bewusst NICHT uebernommen).

Regeln
  * Nur Spalten, die telegraf-haus heute liest (Registerauswahl). Felder, die
    damals bewusst gestrichen wurden, bleiben in InfluxDB2.
  * Grenze je Tabelle: erster Zeitpunkt, ab dem telegraf-haus schreibt. Davor
    wird importiert, danach nichts angefasst -> keine Doppelten.
  * Fronius: Rohwert * 10^SF wie der Starlark-Prozessor (gleiche Namensregel,
    |SF| > 10 -> NULL). SF-Register je Tabelle aus telegraf-haus/telegraf.d.
  * TA: die Neben-Reihe mit Tag "host" (Nov 2024, Testlauf) wird ignoriert.
  * Tageweise (UTC), fortsetzbar. Grenze und Fortschritt stehen in der Datenbank
    (public.import_influx2_stand), im selben Commit wie die Daten des Tages.
    Ein Tag wird vor dem Schreiben im Zielbereich geloescht -> Wiederholen ist sicher.

Aufruf auf dem Pi (Token mit Lesezugriff auf KNV, TA, Shelly, Fronius):
    read -rs INFLUX_TOKEN && export INFLUX_TOKEN
    nohup python3 timescaledb/migration/import_influx2.py import > ~/import_influx2.log 2>&1 &
    tail -n 20 ~/import_influx2.log

Befehle
    probe [YYYY-MM-DD]     nur lesen: einen Tag je Quelle abfragen (Default 2025-06-15)
    import [tabelle ...]   Hauptlauf (alle Tabellen oder nur die genannten)
    pruefen                Punkte je Feld und Monat gegen ~/inventar_influx2.csv
    aggregate              calc-Aggregate fuer die ganze Historie neu rechnen
    nachtrag [tabelle ...] nach Abschalten des alten telegraf: Luecke bis zum
                           Beginn der neuen Daten schliessen (v.a. uvr1611)
"""
import csv
import glob
import io
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
MAPPING = REPO / "docs/feldmapping-influx2.csv"
CONF = REPO / "telegraf-haus/telegraf.d"
INVENTAR = Path.home() / "inventar_influx2.csv"

INFLUX_URL = os.environ.get("INFLUX_URL", "http://localhost:8086")
ORG = os.environ.get("INFLUX_ORG", "Neubauer")
TOKEN = os.environ.get("INFLUX_TOKEN")
PSQL = os.environ.get("PSQL", "docker exec -i timescaledb psql -U postgres -d home").split()
START_DEFAULT = "2024-01-01"
KREIS = {"Klimatisierungssystem 2": "2", "Klimatisierungssystem 3": "3"}
CAGGS = ["calc.wp_1m", "calc.solar_1m", "calc.heizraum_1m", "calc.heizraum_energie_1h",
         "calc.wp_1h", "calc.solar_1h"]          # Reihenfolge: 1-min-Stufe vor den hierarchischen

UTC = timezone.utc


def log(msg):
    print(f"{datetime.now():%H:%M:%S} {msg}", flush=True)


# ===================================================================== Konfiguration
def telegraf_namen():
    """Feldnamen, die telegraf-haus schreibt (inkl. deaktivierter .aus-Dateien)."""
    namen = set()
    for f in glob.glob(str(CONF / "*")):
        namen |= set(re.findall(r'(?:name|rename)\s*=\s*"([a-z0-9_]+)"', Path(f).read_text()))
    return namen


def sf_register():
    """{tabelle: [(adresse, sf_name)]} aus den Fronius-Requests von telegraf-haus."""
    out = defaultdict(list)
    for f in sorted(glob.glob(str(CONF / "2*_fronius_*.conf"))):
        for block in Path(f).read_text().split("[[inputs.modbus.request]]")[1:]:
            m = re.search(r'measurement\s*=\s*"([a-z0-9_]+)"', block)
            for adr, name in re.findall(r'address\s*=\s*(\d+),\s*name\s*=\s*"([a-z0-9_]+_sf)"', block):
                out[m.group(1)].append((int(adr), name))
    return out


def jobs():
    """Ein Job = eine Influx-Quelle -> eine Zieltabelle (heizkreis je Kreis)."""
    erlaubt = telegraf_namen()
    sf = sf_register()
    zeilen = list(csv.DictReader(open(MAPPING, encoding="utf-8"), delimiter=";"))
    adr = {(r["alt_origin"], r["adresse"]): r["alt_feld"] for r in zeilen}
    J, uebersprungen = {}, []
    for r in zeilen:
        if not r["neu_tabelle"]:
            continue
        tab = r["neu_tabelle"].split(".")[1]
        if r["neu_spalte"] not in erlaubt:
            uebersprungen.append(f'{tab}.{r["neu_spalte"]}')
            continue
        kreis = KREIS.get(r["alt_origin"])
        jid = f"{tab}_{kreis}" if kreis else tab
        j = J.setdefault(jid, {"id": jid, "tabelle": tab, "bucket": r["alt_bucket"],
                               "measurement": r["alt_measurement"], "origins": [], "kreis": kreis,
                               "felder": {}, "sf": []})
        if r["alt_origin"] not in j["origins"]:
            j["origins"].append(r["alt_origin"])
        j["felder"][f'{r["alt_origin"]}_{r["alt_feld"]}'] = r["neu_spalte"]
    # Fronius: SF-Felder (alter Name ueber die Registeradresse) + Zielspalten nach Starlark-Regel
    for j in J.values():
        for a, sf_name in sf.get(j["tabelle"], []):
            basis = sf_name[:-3]
            ziele = [c for c in j["felder"].values() if c == basis or c.endswith("_" + basis)]
            for o in j["origins"]:
                if (o, str(a)) in adr:
                    j["sf"].append((f"{o}_{adr[(o, str(a))]}", ziele))
        j["sf_quellen"] = [k.split("_", 1)[1] for k, _ in j["sf"]]
    prio = ["wp", "heizkreis_2", "heizkreis_3", "uvr1611", "shelly_heizraum", "gen24", "gen24_smartmeter", "symo"]
    J = dict(sorted(J.items(), key=lambda kv: prio.index(kv[0]) if kv[0] in prio else 99))
    return J, sorted(set(uebersprungen))


# ===================================================================== InfluxDB2
def flux(q):
    if not TOKEN:
        sys.exit("INFLUX_TOKEN fehlt:  read -rs INFLUX_TOKEN && export INFLUX_TOKEN")
    req = urllib.request.Request(
        f"{INFLUX_URL}/api/v2/query?org={ORG}",
        data=json.dumps({"query": q, "type": "flux",
                         "dialect": {"header": True, "annotations": []}}).encode(),
        headers={"Authorization": f"Token {TOKEN}", "Content-Type": "application/json",
                 "Accept": "application/csv"}, method="POST")
    for versuch in range(3):
        try:
            raw = urllib.request.urlopen(req, timeout=600).read().decode()
            break
        except Exception as e:
            if versuch == 2:
                raise RuntimeError(f"InfluxDB-Abfrage fehlgeschlagen: {e}")
            time.sleep(10)
    rows, header = [], None
    for zeile in csv.reader(io.StringIO(raw)):
        if not any(zeile):
            header = None
        elif header is None or (len(zeile) > 2 and zeile[1] == "result"):
            header = zeile
        else:
            rows.append(dict(zip(header, zeile)))
    return rows


def lies_tag(j, von, bis):
    """Ein Tag im Langformat lesen und in Python pivotieren.
    Feldfilter als ODER-Kette (wird in den Speicher durchgereicht, contains() nicht),
    kein Flux-pivot/map: beides war am Pi der Grossteil der Laufzeit."""
    felder = sorted({k.split("_", 1)[1] for k in j["felder"]} | set(j["sf_quellen"]))
    origins = " or ".join(f"r.Origin == {json.dumps(o, ensure_ascii=False)}" for o in j["origins"])
    ffilter = " or ".join(f"r._field == {json.dumps(f, ensure_ascii=False)}" for f in felder)
    q = f'''
from(bucket: {json.dumps(j["bucket"], ensure_ascii=False)})
  |> range(start: {von:%Y-%m-%dT%H:%M:%SZ}, stop: {bis:%Y-%m-%dT%H:%M:%SZ})
  |> filter(fn: (r) => r._measurement == {json.dumps(j["measurement"], ensure_ascii=False)})
  |> filter(fn: (r) => {origins})
  |> filter(fn: (r) => {ffilter})
  |> filter(fn: (r) => not exists r.host)
  |> keep(columns: ["_time", "_value", "_field", "Origin"])'''
    gesucht = set(j["felder"]) | {s for s, _ in j["sf"]}
    zeilen = defaultdict(dict)
    for r in flux(q):
        t, v = r.get("_time"), r.get("_value")
        k = f'{r.get("Origin")}_{r.get("_field")}'
        if not t or v in (None, "") or k not in gesucht:
            continue
        if v in ("true", "false"):
            v = 1.0 if v == "true" else 0.0
        try:
            zeilen[t][k] = float(v)
        except ValueError:
            pass            # Textwerte gibt es in den zugeordneten Feldern nicht
    return zeilen


def skaliere(j, zeile, stat):
    for sf_key, ziele in j["sf"]:
        sf = zeile.get(sf_key)
        for z in ziele:
            quelle = next(k for k, c in j["felder"].items() if c == z)
            if quelle not in zeile:
                continue
            if sf is None or not -10 <= sf <= 10:
                zeile[quelle] = None
                stat["ohne_sf"] += 1
            else:
                zeile[quelle] = zeile[quelle] * 10 ** int(sf)


# ===================================================================== TimescaleDB
def psql(script, csv_out=False):
    args = PSQL + ["-v", "ON_ERROR_STOP=1", "-X", "-q"] + (["-At", "-F", ","] if csv_out else [])
    r = subprocess.run(args, input=script, capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError(f"psql: {r.stderr.strip()[:500]}")
    return [l.split(",") for l in r.stdout.strip().splitlines() if l] if csv_out else None


def sicher_spalten(j):
    vorhanden = {r[0] for r in psql(
        f"SELECT column_name FROM information_schema.columns WHERE table_schema='raw' AND table_name='{j['tabelle']}';",
        csv_out=True)}
    if not vorhanden:
        raise RuntimeError(f"Tabelle raw.{j['tabelle']} gibt es nicht")
    fehlt = sorted(set(j["felder"].values()) - vorhanden)
    if fehlt:
        psql(f"ALTER TABLE raw.{j['tabelle']} " +
             ", ".join(f"ADD COLUMN IF NOT EXISTS {c} double precision" for c in fehlt) + ";")
        log(f"raw.{j['tabelle']}: Spalten ergaenzt: {', '.join(fehlt)}")


def kreis_sql(j):
    return f" AND kreis = '{j['kreis']}'" if j["kreis"] else ""


def erster_neuer(j, ab=None):
    w = f" WHERE time >= '{ab}'" if ab else " WHERE true"
    r = psql(f"SELECT to_char(min(time) AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS\"+00:00\"') "
             f"FROM raw.{j['tabelle']}{w}{kreis_sql(j)};", csv_out=True)
    return r[0][0] if r and r[0] and r[0][0] else None


def stand_sql(jid, grenze=None, erledigt_bis=None):
    g = f"'{grenze}'" if grenze else "NULL"
    e = f"'{erledigt_bis}'" if erledigt_bis else "NULL"
    return (f"INSERT INTO public.import_influx2_stand (job, grenze, erledigt_bis) VALUES ('{jid}', {g}, {e}) "
            f"ON CONFLICT (job) DO UPDATE SET grenze = coalesce(EXCLUDED.grenze, import_influx2_stand.grenze), "
            f"erledigt_bis = coalesce(EXCLUDED.erledigt_bis, import_influx2_stand.erledigt_bis);\n")


def schreibe(j, von, bis, zeilen):
    spalten = sorted(set(j["felder"].values()))
    quelle = {c: k for k, c in j["felder"].items()}
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    for t in sorted(zeilen):
        z = zeilen[t]
        werte = [z.get(quelle[c]) for c in spalten]
        if all(v is None for v in werte):
            continue
        w.writerow([t] + ([j["kreis"]] if j["kreis"] else []) +
                   ["" if v is None else repr(v) for v in werte])
    ziel = ", ".join(["time"] + (["kreis"] if j["kreis"] else []) + spalten)
    psql(f"BEGIN;\nDELETE FROM raw.{j['tabelle']} WHERE time >= '{von.isoformat()}' "
         f"AND time < '{bis.isoformat()}'{kreis_sql(j)};\n"
         f"\\copy raw.{j['tabelle']} ({ziel}) FROM STDIN WITH (FORMAT csv)\n"
         f"{buf.getvalue()}\\.\n" + stand_sql(j["id"], erledigt_bis=bis.isoformat()) + "COMMIT;\n")
    return buf.getvalue().count("\n")


# ===================================================================== Ablauf
ISO = "'YYYY-MM-DD\"T\"HH24:MI:SS\"+00:00\"'"


def lade_state():
    psql("CREATE TABLE IF NOT EXISTS public.import_influx2_stand "
         "(job text PRIMARY KEY, grenze timestamptz, erledigt_bis timestamptz);")
    s = {}
    for jid, g, e in psql(f"SELECT job, to_char(grenze AT TIME ZONE 'UTC', {ISO}), "
                          f"coalesce(to_char(erledigt_bis AT TIME ZONE 'UTC', {ISO}), '') "
                          f"FROM public.import_influx2_stand;", csv_out=True):
        s[jid] = {"grenze": g, **({"erledigt_bis": e} if e else {})}
    return s


def speichere_grenze(jid, grenze):
    psql(stand_sql(jid, grenze=grenze))


def startdatum(j):
    """Erster Monat laut Inventar (ohne host-Reihe), sonst START_DEFAULT."""
    erste = []
    if INVENTAR.exists():
        for r in csv.DictReader(open(INVENTAR, encoding="utf-8"), delimiter=";"):
            tags = dict(t.split("=", 1) for t in r["tags"].split(",") if "=" in t)
            if r["bucket"] == j["bucket"] and tags.get("Origin") in j["origins"] and "host" not in tags:
                erste.append(r["monat"])
    return datetime.fromisoformat((min(erste) if erste else START_DEFAULT[:7]) + "-01").replace(tzinfo=UTC)


def lauf(j, von_tag, grenze, state, key):
    """Tage [von_tag, grenze) importieren; Stand nach jedem Tag sichern."""
    sicher_spalten(j)
    tag = von_tag
    gesamt, t0 = 0, time.time()
    stat = {"ohne_sf": 0}
    while tag < grenze:
        bis = min(tag + timedelta(days=1), grenze)
        t1 = time.time()
        zeilen = lies_tag(j, tag, bis)
        if j["sf"]:
            for z in zeilen.values():
                skaliere(j, z, stat)
        n = schreibe(j, tag, bis, zeilen)
        gesamt += n
        if n or tag.day == 1:
            log(f"{j['id']:18s} {tag:%Y-%m-%d}  {n:6d} Zeilen  {time.time() - t1:4.1f} s")
        tag = bis
    log(f"{j['id']:18s} fertig: {gesamt} Zeilen in {(time.time() - t0) / 60:.1f} min"
        + (f", {stat['ohne_sf']} Werte ohne gueltigen SF -> NULL" if stat["ohne_sf"] else ""))


def cmd_import(namen, nachtrag=False):
    J, uebersprungen = jobs()
    if uebersprungen and not nachtrag:
        log("nicht uebernommen (liest telegraf-haus nicht mehr): " + ", ".join(uebersprungen))
    state = lade_state()
    for jid, j in J.items():
        if namen and j["tabelle"] not in namen and jid not in namen:
            continue
        s = state.get(jid, {})
        if nachtrag:
            if "grenze" not in s:
                log(f"{jid}: noch kein Hauptlauf - uebersprungen")
                continue
            alt = s["grenze"]
            neu = erster_neuer(j, ab=alt) or datetime.now(UTC).replace(microsecond=0).isoformat()
            von = datetime.fromisoformat(alt)
            von = von.replace(hour=0, minute=0, second=0, microsecond=0)
            log(f"{jid}: Nachtrag {von:%Y-%m-%d %H:%M} bis {neu[:16]}")
            s["grenze"] = neu
            state[jid] = s
            speichere_grenze(jid, neu)
            lauf(j, von, datetime.fromisoformat(neu), state, jid)
            # Aggregate fuer den nachgetragenen Zeitraum neu rechnen (liegt meist ausserhalb der Policy-Fenster)
            ende = datetime.fromisoformat(neu).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
            psql("".join(f"CALL refresh_continuous_aggregate('{c}', '{von.isoformat()}', '{ende.isoformat()}');\n"
                         for c in CAGGS))
            log(f"{jid}: calc-Aggregate {von:%Y-%m-%d} bis {ende:%Y-%m-%d} neu gerechnet")
            continue
        if "grenze" not in s:
            g = erster_neuer(j) or datetime.now(UTC).replace(microsecond=0).isoformat()
            if datetime.fromisoformat(g) < datetime.now(UTC) - timedelta(days=30):
                sys.exit(f"{jid}: raw.{j['tabelle']} hat Daten ab {g[:10]}, aber kein Import-Stand. "
                         f"Das sieht nach einem frueheren Import aus - abgebrochen, bitte melden.")
            s = {"grenze": g}
            state[jid] = s
            speichere_grenze(jid, g)
        grenze = datetime.fromisoformat(s["grenze"].replace(" ", "T"))
        if grenze.tzinfo is None:
            grenze = grenze.replace(tzinfo=UTC)
        von = datetime.fromisoformat(s["erledigt_bis"]) if "erledigt_bis" in s else startdatum(j)
        if von >= grenze:
            log(f"{jid}: bereits erledigt (bis {grenze:%Y-%m-%d %H:%M})")
            continue
        log(f"{jid}: {j['bucket']}/{'+'.join(j['origins'])} -> raw.{j['tabelle']}, "
            f"{len(j['felder'])} Felder{', ' + str(len(j['sf'])) + ' SF' if j['sf'] else ''}, "
            f"{von:%Y-%m-%d} bis {grenze:%Y-%m-%d %H:%M} UTC")
        lauf(j, von, grenze, state, jid)
    log("Import beendet. Naechster Schritt: pruefen")


def cmd_pruefen():
    if not INVENTAR.exists():
        sys.exit(f"{INVENTAR} fehlt - zuerst inventar_influx2.py laufen lassen")
    J, _ = jobs()
    state = lade_state()
    inv = defaultdict(int)          # (origin, feld, monat) -> punkte
    for r in csv.DictReader(open(INVENTAR, encoding="utf-8"), delimiter=";"):
        tags = dict(t.split("=", 1) for t in r["tags"].split(",") if "=" in t)
        if "host" not in tags:
            inv[(r["bucket"], tags.get("Origin", ""), r["feld"], r["monat"])] += int(r["punkte"])
    fehler = 0
    for jid, j in J.items():
        if jid not in state:
            continue
        grenze_monat = state[jid]["grenze"][:7]
        spalten = sorted(set(j["felder"].values()))
        rows = psql(f"SELECT to_char(time AT TIME ZONE 'UTC', 'YYYY-MM'), "
                    + ", ".join(f"count({c})" for c in spalten)
                    + f" FROM raw.{j['tabelle']} WHERE time < '{state[jid]['grenze']}'{kreis_sql(j)} GROUP BY 1 ORDER BY 1;",
                    csv_out=True)
        neu = {(r[0], c): int(v) for r in rows for c, v in zip(spalten, r[1:])}
        abw, monate = [], set()
        for key, c in j["felder"].items():
            origin, feld = key.split("_", 1)
            for (b, o, f, m), n_alt in inv.items():
                if b == j["bucket"] and o == origin and f == feld and m < grenze_monat:
                    monate.add(m)
                    n_neu = neu.get((m, c), 0)
                    if n_alt and abs(n_neu - n_alt) / n_alt > 0.001:
                        abw.append(f"{m} {c}: alt {n_alt}, neu {n_neu}")
        status = "OK" if not abw else f"{len(abw)} Abweichungen"
        log(f"{jid:18s} {len(monate):3d} Monate x {len(j['felder'])} Felder verglichen: {status}")
        for a in abw[:15]:
            print(f"      {a}")
        if len(abw) > 15:
            print(f"      ... und {len(abw) - 15} weitere")
        fehler += len(abw)
    log("Erwartung: OK ueberall (Grenzmonat wird nicht verglichen). Fronius: Abweichung = Werte ohne SF."
        if fehler else "Alle Zaehlungen stimmen. Naechster Schritt: aggregate")


def cmd_aggregate():
    r = psql("SELECT least((SELECT min(time) FROM raw.wp), (SELECT min(time) FROM raw.uvr1611), "
             "(SELECT min(time) FROM raw.shelly_heizraum));", csv_out=True)
    if not r or not r[0][0]:
        sys.exit("keine Rohdaten")
    m = datetime.fromisoformat(r[0][0].replace(" ", "T")[:19]).replace(day=1, hour=0, minute=0, second=0, tzinfo=UTC)
    ende = datetime.now(UTC)
    log(f"calc-Aggregate neu rechnen ab {m:%Y-%m}")
    while m < ende:
        n = (m.replace(year=m.year + 1, month=1) if m.month == 12 else m.replace(month=m.month + 1))
        t1 = time.time()
        psql("".join(f"CALL refresh_continuous_aggregate('{c}', '{m.isoformat()}', '{min(n, ende).isoformat()}');\n"
                     for c in CAGGS))
        log(f"{m:%Y-%m} fertig ({time.time() - t1:.0f} s)")
        m = n
    log("Aggregate fertig. Kontrolle: python3 timescaledb/vergleich_tag.py 30")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    rest = sys.argv[2:]
    if cmd == "import":
        cmd_import(rest)
    elif cmd == "nachtrag":
        cmd_import(rest, nachtrag=True)
    elif cmd == "pruefen":
        cmd_pruefen()
    elif cmd == "aggregate":
        cmd_aggregate()
    elif cmd == "probe":
        # Nur lesen: einen Tag je Quelle abfragen und zeigen, was ankaeme. Schreibt nichts.
        tag = datetime.fromisoformat(rest[0] if rest else "2025-06-15").replace(tzinfo=UTC)
        J, _ = jobs()
        for j in J.values():
            t1 = time.time()
            z = lies_tag(j, tag, tag + timedelta(days=1))
            stat = {"ohne_sf": 0}
            if j["sf"]:
                for r in z.values():
                    skaliere(j, r, stat)
            belegt = {c for r in z.values() for k, c in j["felder"].items() if r.get(k) is not None}
            leer = sorted(set(j["felder"].values()) - belegt)
            print(f"{j['id']:18s} {tag:%Y-%m-%d}: {len(z):5d} Zeitpunkte, {len(belegt)}/{len(set(j['felder'].values()))} Spalten belegt, "
                  f"{time.time() - t1:.1f} s" + (f", ohne SF: {stat['ohne_sf']}" if stat["ohne_sf"] else ""))
            if leer:
                print(f"{'':20s}leer: {', '.join(leer)}")
            if z:
                bsp = z[sorted(z)[len(z) // 2]]
                zeig = [(c, bsp.get(k)) for k, c in list(j["felder"].items())[:6]]
                print(f"{'':20s}Beispiel {sorted(z)[len(z) // 2]}: " + ", ".join(f"{c}={v:g}" if v is not None else f"{c}=NULL" for c, v in zeig))
    elif cmd == "plan":
        J, ueb = jobs()
        for j in J.values():
            print(f"{j['id']:18s} {j['bucket']}/{'+'.join(j['origins'])}: {len(j['felder'])} Felder, SF {[(k, z) for k, z in j['sf']]}")
        print("uebersprungen:", ueb)
    else:
        sys.exit(__doc__)
