# Migration InfluxDB → TimescaleDB

Ziel: Langzeit-Auswertungen (COP, Energie über Jahre) per SQL, schnell und
reproduzierbar. InfluxDB2 + alter `telegraf` laufen bis zur Abnahme **unverändert** weiter.

## Architektur

```
Geräte (SMO S40, Fronius, Shelly, CMI)
   │                                   ┌─ telegraf (alt) ─► InfluxDB2 ─► Dashboard alt   (unverändert)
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
| raw 10 s / 30 s | 1 Jahr, komprimiert nach 7 Tagen |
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
| 6 | Abnahme Ziel 3: 2–3 Tage Vergleich alt/neu | offen |
| 7 | Grafana-Datasource + Dashboard v2 (Stufe A, dann **Stufe B**) | offen |
| 8 | Alten `telegraf` abschalten (influxdb3/explorer bereits entfernt 2026-12-03), danach CMI in telegraf-haus aktivieren (`10_uvr1611.conf.aus` → `.conf`, 60 s – CMI erlaubt nur 1 Abfrage/min) | offen |
| 9 | Ziel 4: Altdaten InfluxDB2 → TimescaleDB (Mapping: `docs/feldmapping-influx2.csv`) | später |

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
