# docker-stacks – Hinweise für Claude

Pauls Homelab auf einem Raspberry Pi 5 (Hostname `Database`, 8 GB RAM, 1 TB SSD,
Raspberry Pi OS bookworm). Persistente Daten liegen unter `/srv/docker/<stack>`.

## Laufende Vorhaben – zuerst lesen

| Thema | Dokument |
|---|---|
| Migration InfluxDB2 → TimescaleDB (Fahrplan, Status) | `docs/timescaledb-migration.md` |
| Backup (restic → Hetzner Storage Box, Restore-Test, Notfall-Ablauf) | `backup/README.md` |
| Lesezugriff für Claude über die Grafana-API (Org „Claude“, Rolle `claude_ro`) | `docs/claude-datenzugriff.md` |

## Deploy

- Die Stacks laufen über Portainer (Git-Repo, Branch `main`, „Enable relative path volumes“).
  Ablauf: commit/push → Paul macht `git pull` bzw. Redeploy in Portainer. Direkt in `main` arbeiten ist ok.
- Portainer selbst läuft als Host-Compose und wird **nicht** von Portainer verwaltet.
- **Grafana-Dashboards** (`grafana/provisioning`): Nach Redeploy in Portainer den Container `grafana` neu starten.
  Portainer legt den Repo-Ordner neu an, der laufende Container hängt sonst am gelöschten Ordner
  (geprüft 2026-12-15: Datei im Container „No such file“). Prüfen:
  `docker exec grafana ls /etc/grafana/provisioning/dashboards/json`.
- `pymodbus_nibe/` (nibe-frequenz-regler) wird als Image aus dem Repo gebaut: nach Code-Änderungen
  den Image-Tag in der Compose-Datei hochzählen, sonst läuft das alte Image weiter. Details im README dort.
- `backup/` ist **kein** Stack. Es läuft auf dem Host per systemd-Timer (täglich 00:00,
  Restore-Test am 1. jedes Monats). Skriptänderungen wirken nach `git pull`.
  Änderungen an Units/Timern brauchen `cp` nach `/etc/systemd/system` + `daemon-reload`.

## Nicht anfassen

- **InfluxDB2-Welt** (`influxdb/`, `telegraf/`, alte Dashboards, Tasks) bleibt unverändert
  bis zum erfolgreichen Restore-Test am 1.1.2027 (Entscheidung 2026-12-09). Seit 9.12. 14:57
  schreibt niemand mehr hinein; `influxdb` läuft nur noch, damit das Backup den Endstand sichert.
  Danach Stilllegung in der Reihenfolge aus `backup/README.md` („Wenn InfluxDB2 abgeschaltet wird“).
  Lesen ist ok, das Backup liest z. B. per `influx backup`.
- **Secrets nie ins Repo.** Stack-Variablen liegen in Portainer, Backup-Konfiguration unter
  `/etc/pi-backup/`. Im Repo nur `*.example`. Die Originale liegen bei Paul in Bitwarden.
- **Geräte-Grenzen:** Die TA CMI erlaubt nur 1 Abfrage/min. Die NIBE SMO S40 verträgt nur
  wenige gleichzeitige Modbus-Clients.

## Arbeitsweise mit Paul

- Paul arbeitet über Browser-SSH (Cloudflare Access) und Portainer. Linux jenseits von
  Portainer ist für ihn Neuland. Deshalb Befehle copy-paste-fertig, in kleinen Etappen,
  und nach jeder Etappe die Ausgabe zurückmelden lassen.
- Lange Jobs nicht im Vordergrund starten, weil die Browser-SSH-Verbindung abreißen kann.
  Stattdessen `systemctl start --no-block …` und das Log mit
  `journalctl -u <unit> --no-pager -n 100` lesen. Nicht `-f`: Das wirkt auf ihn, als würde
  das Terminal hängen.
- Nie Ausgaben anfordern, die Tokens, Passwörter oder `*.env`-Inhalte enthalten.
  Logs als `.txt`-Anhang sind besser lesbar als Screenshots.
- Was hier nicht laufen kann (Docker auf dem Pi), als ungetestet kennzeichnen und mit einem
  Prüfschritt übergeben, der ein eindeutiges Ergebnis zeigt.

## Gelernte Stolperfallen

- **Bash mit `set -euo pipefail`:** `grep` ohne Treffer in einer Pipeline oder in `$( … )`
  beendet das Skript still. Lösung: `|| true`. Funktionen, die in `cmd || …` aufgerufen
  werden, laufen ohne `set -e`.
- **systemd-Services haben kein `$HOME`.** Für restic `Environment=HOME=/root` setzen,
  sonst gibt es keinen Cache.
- **`timescale/timescaledb`-Container ohne `TS_TUNE_MEMORY`/`NO_TS_TUNE`:**
  `timescaledb-tune` bricht auf dem Pi mit `panic` ab, weil es kein cgroup `memory.max` gibt.
- **Flux:** `group()` vor `last()` scheitert bei Buckets mit gemischten Feldtypen
  (Fronius, Shelly). Erst `last()`/`keep()`, dann `group()`.
- **InfluxDB2-System-Buckets** `_monitoring`/`_tasks` haben eine Aufbewahrungsdauer.
  Die Meldung „Shard removed during backup“ ist deshalb harmlos. Die Daten-Buckets haben
  keine Aufbewahrungsdauer.
- **restic** kommt aus Debian bookworm in Version 0.14. Neuere Funktionen wie
  `--stdin-from-command` fehlen.
- **apt:** Bei `repos.influxdata.com` fehlt der GPG-Key (`NO_PUBKEY`). Das ist harmlos,
  die Quelle wird nicht mehr gebraucht.

## Commits

Deutsch, mit Präfix nach Bereich: `backup: …`, `timescaledb: …`, `grafana: …`.
