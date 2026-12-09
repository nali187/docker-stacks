# Migration InfluxDB → TimescaleDB

Ziel: Langzeit-Auswertungen (COP, Energie über Jahre) per SQL, schnell und
reproduzierbar. Seit 2026-12-09 schreibt nur noch `telegraf-haus` (nach TimescaleDB). Der alte
`telegraf` ist gestoppt, InfluxDB2 bleibt als eingefrorene Kopie bis nach dem Restore-Test am 1.1.2027.

## Architektur

```
Geräte (SMO S40, Fronius, Shelly, CMI)
   │                                   ┌─ telegraf (alt, gestoppt) ─► InfluxDB2 ─► Dashboard alt (eingefroren)
   └───────────────────────────────────┤
                                       └─ telegraf-haus ─► TimescaleDB ─► Dashboard v2
                                                          raw.*  (10 s / 30 s Rohdaten)
                                                          calc.* (1 min / 1 h / 1 d Aggregate)
```

| Stack | Ordner | Zweck |
|---|---|---|
| `timescaledb` | `timescaledb/` | PostgreSQL 17 + TimescaleDB, DB `home`, Rollen `telegraf` (schreibt raw), `grafana` (liest) |
| `telegraf-haus` | `telegraf-haus/` | Datenerfassung → `raw.*` (Nachfolger von `telegraf3`) |

## Aufbewahrung (Ziel, wird mit Schritt 5 umgesetzt)

| Stufe | Aufbewahrung |
|---|---|
| raw 10 s / 30 s | unbegrenzt, komprimiert nach 7 Tagen (Entscheidung Dez 2026: Neuberechnung aller Jahre muss möglich bleiben) |
| calc 1 min | unbegrenzt |
| calc 1 h / 1 d | unbegrenzt |

## Fahrplan

| # | Schritt | Status |
|---|---|---|
| 1 | Stack `timescaledb` | im Repo |
| 2 | `telegraf-haus` (Registerauswahl, Output Postgres) | im Repo |
| 3 | `timescaledb/verify.sh` | im Repo |
| 4 | Deploy + verify (Paul) | erledigt 2026-12-03 |
| 5 | Continuous Aggregates Stufe A+B, Kompression/Aufbewahrung (`timescaledb/sql/10_calc.sql`), Vergleich `timescaledb/vergleich_influx2.py` – Abfragen: `docs/calc-abfragen.md` | im Repo |
| 6 | Abnahme Ziel 3: Vergleich alt/neu (`vergleich_tag.py`) | erledigt 2026-12-04 (über die ganze Historie, siehe Ziel 4) |
| 7 | Grafana-Provisioning: Datasource `TimescaleDB` + Dashboards „thermische Energie aktuell (TimescaleDB)“ (1:1) und „Wärmepumpe & Solar (TimescaleDB)“ (`grafana/provisioning`, Quelle `grafana/dashboards-src`) | im Repo |
| 8 | Alten `telegraf` stoppen (nicht löschen), CMI in telegraf-haus aktiv (`10_uvr1611.conf`, 60 s), Lücke mit `import_influx2.py nachtrag uvr1611` schließen. Rückweg: Stack `telegraf` starten, vorher `10_uvr1611.conf` → `.aus` | erledigt 2026-12-09 (alter telegraf aus 14:57 Wiener Zeit, CMI live ab 14:58, Nachtrag uvr1611 gelaufen) |
| 9 | Ziel 4: Altdaten InfluxDB2 → TimescaleDB (Mapping: `docs/feldmapping-influx2.csv`, Ablauf siehe unten) | erledigt: Import 2026-12-04, Nachtrag uvr1611 und Abgleich 2026-12-09 (siehe unten) |
| 10 | InfluxDB2 stilllegen: Archiv-Snapshot, `INFLUX_TOKEN` leeren, `influxdb` stoppen, später löschen (Reihenfolge in `backup/README.md`). Danach `vergleich_*.py`, `migration/*.py`, `telegraf/`, `influxdb/` und die InfluxDB-Zeilen in `backup/excludes.txt` entfernen | offen, frühestens nach dem Restore-Test am 1.1.2027 |

### Stufe B (Methodik-Korrekturen, zusätzlich zu Stufe A)
- COP je Temperatur-Bin als Σ Wärme / Σ Strom statt Mittelwert der Minuten-COPs
- Wärme nur zählen, wenn Verdichter läuft (`verdichterfrequenz > 0`)
- Enteisung über `enteisung = 1` statt „ΔT < 0“
- Fühler-Offset BT12/BT3 bei Pumpe an / Verdichter aus als eigenes Panel
- System-Arbeitszahl inkl. Pumpen über Shelly-Energiezähler

## Deploy (Schritt 4)

Reihenfolge wichtig – nie `telegraf3` und `telegraf-haus` gleichzeitig laufen lassen
(sonst 4 Modbus-Clients auf der SMO).

**Beide Stacks brauchen in Portainer „Enable relative path volumes“** (Git-Optionen,
Local filesystem path z.B. `/mnt`). Ohne diese Option zeigen `./telegraf.conf` bzw.
`./init` auf Portainers internen Klon-Pfad `/data/compose/...`, den der Docker-Host
nicht kennt:
- `telegraf-haus` scheitert dann mit „not a directory“,
- `timescaledb` startet zwar, **aber ohne Init-Skript** (keine Rollen telegraf/grafana).
  Kontrolle: `docker logs timescaledb 2>&1 | grep "init: Rollen"`.

1. **Portainer → Stack `telegraf3` stoppen und löschen.**
2. **Neuer Stack `timescaledb`** (Repository, Compose-Pfad `timescaledb/docker-compose.yml`).
   Env: `POSTGRES_PASSWORD`, `TELEGRAF_DB_PASSWORD`, `GRAFANA_DB_PASSWORD`
   (nur Buchstaben/Ziffern, z.B. `openssl rand -hex 24`). Warten bis *healthy*.
3. **Neuer Stack `telegraf-haus`** (Compose-Pfad `telegraf-haus/docker-compose.yml`).
   Env: `TELEGRAF_DB_PASSWORD` (gleich wie oben), `CMI_USERNAME`, `CMI_PASSWORD`.
4. 15 Minuten warten, dann auf dem Pi:
   ```bash
   cd ~ && [ -d docker-stacks ] || git clone https://github.com/nali187/docker-stacks.git
   cd ~/docker-stacks && git pull && bash timescaledb/verify.sh
   ```
5. Ausgabe prüfen bzw. weitergeben.

Rollback: Stack `telegraf-haus` stoppen. InfluxDB2 ist davon nie betroffen.

## Grafana-Umstellung (Schritt 7)

1. Sicherung: `docker stop grafana && sudo tar czf ~/grafana-data-$(date +%F).tgz -C /srv/docker/grafana data && docker start grafana`
2. In Portainer die Werte von `grafana_admin` / `grafana_password` notieren, Stack `grafana` entfernen
   (Container weg, Daten in `/srv/docker/grafana/data` bleiben).
3. Stack `grafana` neu anlegen: Compose-Pfad `grafana/docker-compose.yml`, **Enable relative path volumes**
   = `/srv/docker/grafana`, Env: `grafana_admin`, `grafana_password`, `GRAFANA_DB_PASSWORD` (= timescaledb).
4. Kontrolle: altes InfluxDB-Dashboard unverändert; neuer Ordner „Haustechnik (TimescaleDB)“.
5. Rollback: Stack entfernen, `sudo rm -rf /srv/docker/grafana/data && sudo tar xzf ~/grafana-data-<datum>.tgz -C /srv/docker/grafana`,
   alten Stand deployen.

Dashboard ändern: Generator in `grafana/dashboards-src/` anpassen, ausführen, JSON committen.
Grafana lädt Änderungen binnen 60 s (kein Redeploy nötig – Portainer-Klon aber per „Pull and redeploy“ aktualisieren).

### Dashboards im Ordner „Haustechnik (TimescaleDB)“

| Dashboard | Generator | Zweck |
|---|---|---|
| thermische Energie aktuell (TimescaleDB) | `thermische_energie.py` | 1:1-Nachbau des Influx-Dashboards (Quelle: Export `thermische_energie_influx2.v2.json`) |
| Wärmepumpe & Solar (TimescaleDB) | `wp_timescale.py` | Stufe-B-Kennzahlen (Partition, Offset, Arbeitszahl System) |
| Test – Varianten je Panel, Test – 1…4 (Aufteilung) | `varianten.py` | Überarbeitung (Dez 2026): Original vs. Varianten A/B/C je Thema, Probe-Aufteilung Übersicht/Kältekreis/Hydraulik/Langzeit. Abgeleitete Kennzahlen (Überhitzung, Unterkühlung, Gütegrad, Enteisungs-Ereignisse mit Notenteisung = Index-Sprung > 2000 in 5 min) vorerst als SQL im Panel, nicht in `10_calc.sql` |

Nachbau-Regeln (bewusst wie Flux, Kandidaten für spätere Optimierung):

- Zeitstempel = **Fensterende** (Flux `aggregateWindow` ohne `timeSrc`), Tages-/Monatswerte = Fensteranfang.
- Leistungen/COP = Stufe A (alte Task-Logik), COP je Temperatur = Mittel der Minuten-COP (verzerrt, siehe Stufe B).
- Seriennamen = alter Influx-Feldname ohne Tags; Overrides/Canvas-Felder entsprechend umbenannt.
- COP je Temperatur: `labelsToFields` → `rowsToFields`, Anzeigename `${__field.name}°C`.
- Abweichungen: Tagesgrenzen überall Europe/Vienna (Flux teils UTC: Starts/Betriebszeit);
  Balken 30 d / 1 Jahr als eine Abfrage statt sechs (gleiches Bild, Summe identisch).
- Solar-Panels (UVR1611) bleiben leer, bis die CMI in telegraf-haus aktiv ist.

## Ziel 4: Import der InfluxDB2-Historie

Skripte in `timescaledb/migration/`, InfluxDB2 wird nur gelesen.

Bestand laut `inventar_influx2.py` (Dez 2026): KNV und TA ab 2024-11, Shelly 2024-12 bis 2026-07,
Fronius ab 2025-03. Intervall durchgehend 10 s (TA 30 s), keine Monatslücken. Später ergänzte
Felder (Gradminuten, Sperrbereich, Kollektor_1_VL_vor_WT, Ladepumpe_Speicher) sind davor NULL.
Die TA-Nebenreihe mit Tag `host` (Nov 2024, ein Punkt alle 4 h) wird ignoriert.

| Schritt | Befehl (`import_influx2.py …`) | Ergebnis |
|---|---|---|
| 1 | `probe [YYYY-MM-DD]` | liest einen Tag je Quelle, schreibt nichts |
| 2 | `import` | Rohdaten tageweise bis zur Grenze (erster Zeitpunkt von telegraf-haus) |
| 3 | `pruefen` | Punkte je Feld und Monat gegen `~/inventar_influx2.csv` |
| 4 | `aggregate` | calc-Aggregate für die ganze Historie neu rechnen |
| 5 | `vergleich_tag.py 734` | Tageswerte alt/neu für die ganze Historie |
| 6 | `nachtrag uvr1611` | nach Abschalten des alten telegraf: Lücke bis CMI in telegraf-haus |
| 7 | `abgleich_influx2.py status / ausrichtung / werte / luecken / zaehlen` | Abgleich nach der Umschaltung (nur lesend): Import-Grenze, Lücken mit Influx-Daten, Stichproben Werte, Punkte je Tag und Feld. Bericht `~/abgleich_influx2.txt` |

Grenze und Fortschritt je Quelle stehen in `public.import_influx2_stand` (im selben Commit wie die Daten).
Ein Tag wird vor dem Schreiben gelöscht und neu geschrieben, Wiederholen ist sicher.
Nicht übernommen: die 2026-12 gestrichenen WP-Register (energiezaehler_be6, istleistung, sollwert_eev,
stromaufnahme_komponenten, verdichterfuehler_bt29), Symo-TmpCab, der Calc-Bucket (wird neu gerechnet).
Fronius: Rohwert × 10^SF wie der Starlark-Prozessor, |SF| > 10 → NULL.

Ergebnis 2026-12-04 (30.11.2024–03.12.2026, 734 Tage, alte Flux-Tasks gegen neues SQL aus denselben Rohdaten):
Summen Heizen +0,1 %, WW 0,0 %, Enteisen −0,2 %, Strom +0,2 %, Starts und Betriebsstunden exakt gleich.
COP je Außentemperatur in allen Bins mit vielen Minuten innerhalb ±0,6 %. Ausnahme ist +10 °C mit −2,3 %, vermutlich wegen derselben zwei Tage.
Auffällig sind nur 3 Tage:
- 30.11.2024: Calc fehlt, weil es der erste Tag ist.
- 10.03.2025 und 16.03.2025: alter Heizwert um 22 bzw. 18 kWh höher, Strom gleich. Ursache offen, vermutlich doppelte Calc-Punkte.

Plausibilität Außentemperatur (−537 °C in der Historie): neue Werte filtert `telegraf-haus/telegraf.d/91_processor_plausibilitaet.conf` (−40…+50 °C), die Historie bereinigt `timescaledb/sql/20_plausibilitaet_at.sql` einmalig.

### Abgleich nach der Umschaltung (2026-12-09, `abgleich_influx2.py`)

- Zählung je Tag und Feld über die ganze Historie: identisch. Einzige Ausnahme: gen24_smartmeter an 5 Tagen 1–2 Werte weniger (Werte ohne gültigen Scale-Factor → NULL, gewollt).
- Werte an 24 Stichprobentagen Punkt für Punkt identisch; Paralleltag 8.12. als Minutenmittel in allen Spalten gleich (prüft Skalierung von telegraf-haus unabhängig vom Import).
- Lücken > 5 min: keine, die InfluxDB2 füllen könnte. Umschaltung ohne Lücke. Shelly fehlt 26.07.–03.12.2026 auch in InfluxDB2 (nicht wiederherstellbar).
- `oeffnung_eev` liefert seit telegraf-haus Werte, InfluxDB2 hatte im Parallelzeitraum keine.
- wp/heizkreis: ca. 1,3 % der 10-s-Punkte fehlen schon immer (SMO beantwortet etwa jede 13. Minute eine Abfrage nicht), alt wie neu.
