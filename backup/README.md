# Backup des Pi (restic)

Ersetzt Duplicati. Läuft auf dem Host (nicht in Docker), täglich per systemd-Timer.

```
TimescaleDB ─ pg_dump ───────────┐
InfluxDB2  ─ influx backup ──────┤──► /srv/backup-staging ─┐
Grafana/Portainer ─ Kopie (Stop) ┘                          ├─► restic ─► Hetzner Storage Box
/srv/docker (ohne Live-DB-Dateien) ────────────────────────┘
```

- **Keine Datenbank wird gestoppt** → keine Messlücken. Nur Grafana und Portainer sind
  für wenige Sekunden aus.
- **InfluxDB2 wird nicht verändert:** `influx backup` liest nur. Die Zwischendateien liegen
  im Container unter `/tmp`, werden per `docker cp` geholt und danach gelöscht.
- Ein Repo je Datei `/etc/pi-backup/repo-*.env`. Aktuell nur `repo-offsite.env` (Hetzner).
  Ein zweites Repo (z. B. NAS) wäre nur eine weitere Datei; fällt eines aus, läuft das andere trotzdem.
- Aufbewahrung: 7 täglich, 5 wöchentlich, 12 monatlich. Sonntags zusätzlich `prune` und
  `check` mit 5-%-Stichprobe der Daten.

| Datei | Zweck |
|---|---|
| `backup.sh` | Nächtlicher Lauf |
| `restore-test.sh` | Prüft den letzten Snapshot in Wegwerf-Containern |
| `excludes.txt` | Was *nicht* als Datei gesichert wird |
| `*.env.example` | Vorlagen für `/etc/pi-backup/` (echte Dateien nie committen) |
| `systemd/` | Timer: Backup täglich 00:00, Restore-Test am 1. jedes Monats |

## Einrichtung (einmalig)

### 1. Pakete

```bash
sudo apt install restic rsync curl
restic version            # >= 0.14 (Kompression)
```

### 2. Konfiguration

```bash
sudo install -d -m 700 /etc/pi-backup
cd ~/docker-stacks/backup
sudo install -m 600 backup.env.example        /etc/pi-backup/backup.env
sudo install -m 600 repo-offsite.env.example  /etc/pi-backup/repo-offsite.env
sudo sh -c 'umask 077; openssl rand -base64 32 > /etc/pi-backup/restic-password'
sudo nano /etc/pi-backup/backup.env           # INFLUX_TOKEN (Operator-Token), HC_URL
```

> **Das Restic-Passwort sofort in Bitwarden ablegen.** Ohne Passwort ist jedes Backup
> wertlos, und es liegt sonst nur auf dem Pi, also genau dem Gerät, das ausfallen kann.
> Ebenfalls dorthin: INFLUX_TOKEN, Storage-Box-Zugang und die Stack-Variablen aus Portainer.

### 3. (Optional, derzeit nicht genutzt) Zweites Repo auf dem NAS

```bash
mountpoint /mnt/nas-backup                     # muss "is a mountpoint" melden
sudo bash -c 'set -a; . /etc/pi-backup/repo-nas.env; restic init'
```

Der fstab-Eintrag für den SMB-Mount sollte `nofail` haben, damit der Pi auch ohne NAS bootet.
`backup.sh` bricht für dieses Repo ab, wenn der Mount fehlt.

### 4. Repo außer Haus – Variante A: Hetzner Storage Box

1. BX11 bestellen. In der Hetzner Console **SSH-Support** aktivieren und **automatische
   Snapshots** einrichten (z. B. täglich). Die Snapshots verwaltet Hetzner, nicht der Pi.
   Damit sind sie ein Schutz gegen Löschen oder Verschlüsseln vom Pi aus.
   Einmal prüfen: Über SFTP darf man Snapshots nicht löschen können.
2. Schlüssel für root anlegen und hinterlegen:
   ```bash
   sudo ssh-keygen -t ed25519 -N '' -f /root/.ssh/storagebox
   sudo ssh-copy-id -p 23 -s -i /root/.ssh/storagebox.pub uXXXXXX@uXXXXXX.your-storagebox.de
   sudo tee -a /root/.ssh/config >/dev/null <<'EOF'
   Host storagebox
     HostName uXXXXXX.your-storagebox.de
     User uXXXXXX
     Port 23
     IdentityFile /root/.ssh/storagebox
   EOF
   sudo ssh storagebox ls             # Host-Key bestätigen
   sudo bash -c 'set -a; . /etc/pi-backup/repo-offsite.env; restic init'
   ```

Variante B (Backblaze B2): Bucket anlegen, Application Key nur für diesen Bucket, Werte in
`repo-offsite.env` eintragen (Variante B), dann `restic init` wie oben.

### 5. Erster Lauf + Restore-Test

```bash
sudo bash ~/docker-stacks/backup/backup.sh          # erster Lauf dauert länger (alles neu)
sudo bash ~/docker-stacks/backup/restore-test.sh    # erstes Repo, inkl. InfluxDB-Vollrestore
```

Der Restore-Test muss mit `Restore-Test OK.` enden. Bei TimescaleDB vergleicht er die
Zeilenzahl jeder `raw`-Tabelle im Backup mit der Live-DB (bis 5 min vor Dump-Beginn).
Die Werte müssen identisch sein.

### 6. Timer aktivieren

```bash
sudo cp ~/docker-stacks/backup/systemd/pi-backup*.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now pi-backup.timer pi-backup-restoretest.timer
systemctl list-timers 'pi-backup*'
journalctl -u pi-backup -n 50                 # Log des letzten Laufs
```

Nach `git pull` greifen Änderungen an `backup.sh` sofort. Änderungen an den Units brauchen
erneut `cp` + `daemon-reload`.

### 7. Duplicati ablösen

Zwei bis vier Wochen parallel laufen lassen, mit Duplicati zu einer anderen Uhrzeit.
Danach Stack `duplicati` in Portainer löschen, `/srv/docker/duplicati` entfernen
(2,4 GB) und das alte Duplicati-Ziel auf dem NAS aufräumen.

Stand 2026-12-09: Container und Image sind gelöscht. `/srv/docker/duplicati` und das Ziel auf
dem NAS bleiben bis zum erfolgreichen Restore-Test am 1.1.2027 als Rückfallebene.

## Kontrolle

- `HC_URL` setzen (healthchecks.io, kostenlos). Dann kommt eine Mail, wenn ein Lauf scheitert
  **oder ausbleibt**. Ohne Alarm fällt ein kaputtes Backup erst beim Restore auf.
- Nach einer Woche `restic stats --mode raw-data` je Repo prüfen. Wächst das Repo täglich um
  die volle Größe des InfluxDB-Backups, dedupliziert restic die `.tar.gz`-Shards nicht.
  Das ist bei wenigen GB unkritisch, aber gut zu wissen.

## Notfall: Pi komplett neu aufsetzen

1. Pi OS + Docker installieren, `git clone https://github.com/nali187/docker-stacks.git ~/docker-stacks`.
2. restic installieren, `/etc/pi-backup/` mit Passwort aus Bitwarden neu anlegen
   (oder `RESTIC_REPOSITORY` + `RESTIC_PASSWORD` direkt exportieren).
3. Dateien zurückholen:
   ```bash
   sudo -E restic restore latest --tag pi-backup --target /
   ```
   Damit sind `/srv/docker/*` (Konfigs, Regler-Code, AdGuard-Konfig) und `/srv/backup-staging` wieder da.
4. Grafana/Portainer-Daten zurück an ihren Platz:
   ```bash
   sudo rsync -a /srv/backup-staging/grafana/   /srv/docker/grafana/data/
   sudo rsync -a /srv/backup-staging/portainer/ /srv/docker/portainer/data/
   ```
5. Portainer (Host-Compose) starten, Docker-Netze anlegen, dann die Stacks aus dem Repo deployen:
   ```bash
   docker network create homelab
   docker network create cloudflared-net
   # AdGuard (IP 192.168.50.54 steht in adguard/docker-compose.yml). Auf dem alten Pi wurde das Netz
   # aus dem Config-Netz vlan50_clg (nur parent=eth0) erzeugt; direkt angelegt ist es gleichwertig.
   # Ungetestet - danach mit "docker network inspect vlan50_macvlan" pruefen.
   docker network create -d macvlan -o parent=eth0 --subnet 192.168.50.0/24 --gateway 192.168.50.1 vlan50_macvlan
   ```
   Stack-Variablen kommen aus den Portainer-Daten (oder aus Bitwarden).
6. **TimescaleDB** (leeres `/srv/docker/timescaledb/data`, Stack gestartet; das Init-Skript
   legt Rollen und Schemas an). **`telegraf-haus` erst danach starten**, sonst legt es
   leere Tabellen an, bevor der Restore läuft:
   ```bash
   docker cp /srv/backup-staging/timescaledb/home.dump timescaledb:/tmp/
   docker exec timescaledb psql -U postgres -c "DROP DATABASE home WITH (FORCE)" -c "CREATE DATABASE home"
   docker exec timescaledb psql -U postgres -d home -c "CREATE EXTENSION IF NOT EXISTS timescaledb" -c "SELECT timescaledb_pre_restore()"
   docker exec timescaledb pg_restore -U postgres -d home /tmp/home.dump
   docker exec timescaledb psql -U postgres -d home -c "SELECT timescaledb_post_restore()"
   ```
   Wichtig: Das gleiche Image-Tag wie im Backup verwenden (`versions.txt`).
7. **InfluxDB2** (frischer Container mit Setup, dann Vollrestore):
   ```bash
   docker cp /srv/backup-staging/influxdb2 influxdb:/tmp/restore
   docker exec influxdb influx restore /tmp/restore --full -t <Token aus dem Setup>
   ```
   Danach gilt wieder das alte Operator-Token, und Telegraf schreibt ohne Änderung weiter.

## Wenn InfluxDB2 abgeschaltet wird

Die Altdaten sind seit 2026-12-09 vollständig in TimescaleDB (Abgleich in
`docs/timescaledb-migration.md`). InfluxDB2 enthält aber weiterhin als Einziges den alten
calc-Bucket (Ergebnisse der Flux-Tasks). Die Reihenfolge ist wichtig:

- Wird `influxdb` gestoppt, solange `INFLUX_TOKEN` gesetzt ist, scheitert jede Nacht der
  InfluxDB2-Schritt und das Backup meldet einen Fehler.
- Wird `INFLUX_TOKEN` geleert, bevor ein Archiv-Snapshot existiert, verschwindet die letzte
  InfluxDB2-Sicherung nach 12 Monaten durch `forget`.

Ablauf (Entscheidung 2026-12-09: erst nach erfolgreichem Restore-Test am 1.1.2027). Beim
Restore-Test zeigt jeder Bucket „juengster Punkt (3 Tage): keiner“, das ist erwartet:

1. Einen dauerhaften Archiv-Snapshot anlegen. Das Tag `influx-archiv` wird von `forget`
   (filtert auf `pi-backup`) nie gelöscht:
   ```bash
   sudo bash -c 'set -a; . /etc/pi-backup/repo-offsite.env; restic backup /srv/backup-staging/influxdb2 --tag influx-archiv'
   ```
2. `INFLUX_TOKEN` in `/etc/pi-backup/backup.env` leeren. `backup.sh` und `restore-test.sh`
   überspringen InfluxDB2 dann automatisch, `backup.sh` löscht `/srv/backup-staging/influxdb2`.
3. Erst jetzt Stack `influxdb` in Portainer stoppen (nicht löschen). Der alte `telegraf` ist
   seit 2026-12-09 gestoppt.
4. Nach einer Frist ohne Bedarf: Stacks `influxdb` und `telegraf`, `/srv/docker/influxdb2`,
   `/srv/docker/telegraf`, die Images `influxdb:2.7.11`/`telegraf:1.36.3` und die
   InfluxDB2-Datasource samt altem Dashboard in Grafana löschen. Für einen späteren
   Archiv-Restore lässt sich das Image `influxdb:2.7.11` jederzeit neu laden.
