# Lesezugriff für Claude über die Grafana-API

Ziel: Claude-Sitzungen in der Cloud können TimescaleDB-Daten **lesend** abfragen, ohne
neuen Port am Pi. Weg: Cloud-Sitzung → Cloudflare Access (Service-Token) → Tunnel →
Grafana-API (Service-Konto) → Datenquelle mit eigener DB-Rolle `claude_ro`.

## Aufbau und Sicherheitsgrenzen

| Ebene | Was | Grenze |
|---|---|---|
| Cloudflare Access | Service-Token `claude-grafana`, eigene Policy „Service Auth“ in der Grafana-Anwendung | Nur wer Client-ID + Secret hat, kommt durch. Die bestehende E-Mail-Policy bleibt unverändert. |
| Grafana | Eigene Organisation **„Claude“** (orgId 2), darin Service-Konto `claude-api` mit Rolle Viewer | Grafana OSS hat keine Rechte pro Datenquelle: Ein Viewer in der Haupt-Org könnte *jede* Datenquelle abfragen (auch InfluxDB2 und die Datenquelle mit User `grafana`). Die eigene Org ist deshalb die eigentliche Grenze: Dort gibt es nur eine Datenquelle. |
| Grafana-Datenquelle | `TimescaleDB (Claude)`, uid `timescaledb-claude`, aus `timescaledb-claude.yaml` (bis Etappe 1b in `grafana/spaeter/`, danach in `grafana/provisioning/datasources/`) | Verbindet als `claude_ro`. |
| TimescaleDB | Rolle `claude_ro` aus `timescaledb/sql/30_rolle_claude.sql` | Liest alles in `calc` und `raw.wp`, sonst nichts. Jede Transaktion read-only, 30 s Zeitlimit, max. 3 Verbindungen. |

Die Views in `calc` lesen teils andere `raw`-Tabellen (z. B. `calc.solar_1m` aus
`raw.uvr1611`). Das ist gewollt: Abgeleitete Werte aus `calc` sind freigegeben,
die Rohtabellen außer `raw.wp` nicht.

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

Erwartet am Ende eine Tabellenzeile `t | t | f | f`
(calc lesbar, raw.wp lesbar, raw.uvr1611 nicht, kein Schreibrecht).

### Etappe 4 – Datenquelle testen und Service-Konto anlegen (Grafana-UI)

1. Oben links die Organisation auf **Claude** umschalten.
2. **Explore** → Datenquelle `TimescaleDB (Claude)` → Code-Modus:
   `SELECT max(time) FROM raw.wp` → erwartet: ein Zeitstempel von vor wenigen Sekunden.
3. Gegenprobe: `SELECT 1 FROM raw.uvr1611 LIMIT 1` → erwartet: `permission denied`.
4. **Administration → Users and access → Service accounts → Add service account**:
   Name `claude-api`, Rolle **Viewer**, **Create**.
5. **Add service account token** → Ablauf z. B. 1 Jahr → Token (`glsa_…`) kopieren
   und sofort in Bitwarden speichern („Grafana claude-api Token“). Er wird nur einmal angezeigt.

### Etappe 5 – Cloudflare-Service-Token (Cloudflare Zero Trust)

1. **Access → Service credentials → Service Tokens → Create Service Token**:
   Name `claude-grafana`, Dauer 1 Jahr. Client-ID und Client-Secret in Bitwarden speichern
   (das Secret wird nur einmal angezeigt).
2. **Access → Applications** → die Anwendung für den Grafana-Hostnamen → **Policies** →
   neue Policy: Name `Claude API`, Action **Service Auth**,
   Include **Service Token** = `claude-grafana`. Speichern.
   (Eine „Allow“-Policy funktioniert mit Service-Tokens nicht, es muss „Service Auth“ sein.)
3. Die bestehende Login-Policy nicht ändern.

### Etappe 6 – Zugangsdaten in der Claude-Cloud-Umgebung (claude.ai)

Project settings → Environment → Zahnrad der Umgebung:

- **Allowed domains**: Grafana-Hostname (z. B. `grafana.newfarmer.cc`).
- **Network secrets** für diesen Host, je ein Eintrag:

  | Header | Wert |
  |---|---|
  | `CF-Access-Client-Id` | Client-ID aus Etappe 5 |
  | `CF-Access-Client-Secret` | Client-Secret aus Etappe 5 |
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

- Service-Token (Cloudflare) und Grafana-Token laufen nach 1 Jahr ab. Dann neu erzeugen
  und die Network secrets ersetzen.
- Sofort sperren: In Cloudflare den Service-Token widerrufen **oder** in Grafana den
  Token des Service-Kontos löschen. Beides wirkt unabhängig.
