# Lesezugriff für Claude über die Grafana-API

Ziel: Claude-Sitzungen in der Cloud können TimescaleDB-Daten **lesend** abfragen, ohne
neuen Port am Pi. Weg: Cloud-Sitzung → Cloudflare-Tunnel →
Grafana-API (Service-Konto) → Datenquelle mit eigener DB-Rolle `claude_ro`.

**Stand 2026-12-15: eingerichtet und getestet.** `calc` und `raw.wp` lesbar, Schreiben abgelehnt,
Datenquelle `timescaledb-home` aus Org 1 für das Service-Konto unsichtbar (`Data source not found`).
Seit 2026-12-15 nachmittags darf `claude_ro` das ganze Schema `raw` lesen (Entscheidung Paul).

## Aufbau und Sicherheitsgrenzen

| Ebene | Was | Grenze |
|---|---|---|
| Cloudflare | grafana.newfarmer.cc liegt **nicht** hinter Cloudflare Access (Befund 2026-12-15). Paul hat entschieden, das so zu lassen. | Schutz nur durch das Grafana-Login bzw. den Token. |
| Grafana | Eigene Organisation **„Claude“** (orgId 2), darin Service-Konto `claude-api` mit Rolle Viewer | Grafana OSS hat keine Rechte pro Datenquelle: Ein Viewer in der Haupt-Org könnte *jede* Datenquelle abfragen (auch InfluxDB2 und die Datenquelle mit User `grafana`). Die eigene Org ist deshalb die eigentliche Grenze: Dort gibt es nur eine Datenquelle. |
| Grafana-Datenquelle | `TimescaleDB (Claude)`, uid `timescaledb-claude`, aus `timescaledb-claude.yaml` (bis Etappe 1b in `grafana/spaeter/`, danach in `grafana/provisioning/datasources/`) | Verbindet als `claude_ro`. |
| TimescaleDB | Rolle `claude_ro` aus `timescaledb/sql/30_rolle_claude.sql` | Liest alles in `calc` und `raw` (auch künftige Tabellen), sonst nichts. Jede Transaktion read-only, 30 s Zeitlimit, max. 3 Verbindungen. |

Ursprünglich war nur `raw.wp` freigegeben. Am 2026-12-15 hat Paul das auf ganz `raw`
erweitert: Der Zugang ist ohnehin read-only mit Zeitlimit, `calc` enthielt schon abgeleitete
Werte aus den anderen Tabellen, und die Grenze hätte nur Auswertungen blockiert.

## Einrichtung (Etappen)

Alles geht im Browser und per Browser-SSH, also auch vom Firmenlaptop.
**Reihenfolge einhalten:** Die Organisation muss existieren, bevor die Datenquellen-Datei
in `grafana/provisioning/datasources/` liegt. Sonst startet Grafana nicht
(`org.notFound … failed to get org by ID: 2`, passiert am 2026-12-15). Deshalb liegt die Datei
zunächst in `grafana/spaeter/` und wird erst nach Etappe 1 verschoben (Etappe 1b).

### Etappe 1 – Organisation „Claude“ anlegen (Grafana-UI)

1. Grafana öffnen → Menü **Administration → General → Organizations → New org**.
2. Name `Claude`, **Create**.
3. Prüfen: In der Liste **Administration → General → Organizations** steht `Claude` mit **ID 2**.
   Steht dort eine andere Zahl, nicht weitermachen und die Zahl melden
   (dann muss `orgId` in der YAML-Datei angepasst werden).

### Etappe 1b – Datenquelle aktivieren (Claude, Repo)

Erledigt 2026-12-15 (Org-ID 2 bestätigt). Claude verschiebt `grafana/spaeter/timescaledb-claude.yaml` nach
`grafana/provisioning/datasources/` und pusht nach `main`. Erst danach Etappe 2.

### Etappe 2 – Passwort setzen und Grafana neu ausrollen (Bitwarden + Portainer)

1. In Bitwarden ein neues Passwort erzeugen: 32 Zeichen, **nur Buchstaben und Ziffern**.
   Eintrag z. B. „TimescaleDB claude_ro“.
2. Portainer → Stack **grafana** → Environment variables → **Add**:
   Name `CLAUDE_DB_PASSWORD`, Wert = das Passwort.
3. **Pull and redeploy** (holt die neue Compose-Datei und die Datenquelle aus `main`).
4. Prüfen per SSH (zeigt das Passwort nicht an):

   ```bash
   docker ps --filter name=grafana --format '{{.Status}}'
   docker exec grafana sh -c 'test ${#CLAUDE_DB_PASSWORD} -ge 16 && echo "Passwort ok" || echo "Passwort FEHLT"'
   ```

   Erwartet: `Up …` und `Passwort ok`. Startet Grafana nicht, Log holen mit
   `docker logs grafana --tail 50` und melden.

### Etappe 3 – DB-Rolle anlegen (SSH)

```bash
cd ~/docker-stacks && git pull
docker exec -i timescaledb psql -U postgres -d home -v ON_ERROR_STOP=1 \
  -v pw="$(docker exec grafana printenv CLAUDE_DB_PASSWORD)" \
  < timescaledb/sql/30_rolle_claude.sql
```

Erwartet am Ende eine Tabellenzeile `t | t | t | f`
(calc lesbar, raw.wp lesbar, raw.uvr1611 lesbar, kein Schreibrecht).

### Etappe 4 – Datenquelle testen und Service-Konto anlegen (Grafana-UI)

1. Oben links die Organisation auf **Claude** umschalten.
2. **Explore** → Datenquelle `TimescaleDB (Claude)` → Code-Modus:
   `SELECT max(time) FROM raw.wp` → erwartet: ein Zeitstempel von vor wenigen Sekunden.
3. Gegenprobe: `CREATE TABLE calc.x (i int)` → erwartet: `cannot execute CREATE TABLE in a read-only transaction`.
4. **Administration → Users and access → Service accounts → Add service account**:
   Name `claude-api`, Rolle **Viewer**, **Create**.
5. **Add service account token** → Ablauf z. B. 1 Jahr → Token (`glsa_…`) kopieren
   und sofort in Bitwarden speichern („Grafana claude-api Token“). Er wird nur einmal angezeigt.

### Etappe 5 – entfällt

Kein Cloudflare-Service-Token nötig, weil Grafana nicht hinter Access liegt (Entscheidung 2026-12-15).
Wird Access später davorgesetzt: Service-Token anlegen, in der Access-Anwendung eine Policy mit
Action **Service Auth** dafür ergänzen und die Header `CF-Access-Client-Id`/`CF-Access-Client-Secret`
als zusätzliche Network secrets eintragen.

### Etappe 6 – Zugangsdaten in der Claude-Cloud-Umgebung (claude.ai)

Project settings → Environment → Zahnrad der Umgebung:

- **Allowed domains**: Grafana-Hostname (z. B. `grafana.newfarmer.cc`).
- **Network secrets** für diesen Host, je ein Eintrag:

  | Header | Wert |
  |---|---|
    | `Authorization` | `Bearer glsa_…` (Token aus Etappe 4, mit dem Wort `Bearer` und Leerzeichen davor) |

Die Werte nie in einen Chat kopieren. Eine **neue** Sitzung übernimmt sie.

## Abfrage aus einer Claude-Sitzung

Die Header setzt die Umgebung automatisch, im Befehl steht kein Geheimnis.

```bash
GRAFANA=https://grafana.newfarmer.cc
curl -sS "$GRAFANA/api/health"                       # Erreichbarkeit
curl -sS -X POST "$GRAFANA/api/ds/query" -H 'Content-Type: application/json' -d '{
  "from": "now-24h", "to": "now",
  "queries": [{
    "refId": "A",
    "datasource": {"uid": "timescaledb-claude"},
    "format": "table",
    "rawSql": "SELECT time_bucket('\''1 hour'\'', time) AS t, count(*) FROM raw.wp WHERE time > now() - interval '\''24 hours'\'' GROUP BY 1 ORDER BY 1"
  }]
}'
```

Antwort: JSON mit `results.A.frames[0].data.values` (Spaltenweise). Fehler der DB stehen
in `results.A.error`. Hinweise:

- Zeitlimit 30 s pro Abfrage. Lange Zeiträume über `calc.wp_1h` / `calc.v_wp_tag` statt `raw.wp`.
- Grafana-Makros (`$__timeFilter(time)`) funktionieren auch hier und nutzen `from`/`to`.
- Bekannte Abfragen und Spalten: `docs/calc-abfragen.md`.

## Erneuerung und Abschalten

- Der Grafana-Token läuft nach 1 Jahr ab. Dann neu erzeugen und das Network secret ersetzen.
- Sofort sperren: In Grafana (Org Claude) den Token des Service-Kontos löschen.
