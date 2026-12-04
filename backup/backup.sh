#!/usr/bin/env bash
# =====================================================================
# Pi-Backup: konsistente Datenbank-Exporte + restic in alle Repos
#
# Ablauf (kein Datenbank-Container wird gestoppt):
#   1. TimescaleDB: pg_dump im Container (online, transaktionskonsistent)
#   2. InfluxDB2:   influx backup im Container (online), per docker cp heraus
#                   -> liest nur, am InfluxDB2-Stack wird nichts veraendert
#   3. Grafana + Portainer (SQLite/BoltDB) kurz stoppen, Daten kopieren, starten
#   4. restic: /srv/docker ohne Live-DB-Dateien (excludes.txt) + $STAGING
#      in jedes Repo aus $CONF_DIR/repo-*.env, danach forget
#      (sonntags zusaetzlich prune + check mit Stichprobe)
#
# Faellt ein Schritt aus, laufen die anderen trotzdem; am Ende Exit != 0
# und (falls HC_URL gesetzt) Meldung an healthchecks.io.
#
# Aufruf: systemd (pi-backup.timer) oder manuell:  sudo ./backup.sh
# =====================================================================
set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONF_DIR="${PI_BACKUP_CONF:-/etc/pi-backup}"
SRC_DIR=/srv/docker
EXCLUDE_FILE="$SCRIPT_DIR/excludes.txt"
LOG=/run/pi-backup.log
STOP_FOR_COPY=(grafana portainer)

[[ $EUID -eq 0 ]] || { echo "Bitte als root ausfuehren (sudo)." >&2; exit 1; }

# shellcheck source=/dev/null
source "$CONF_DIR/backup.env"
# Leer = InfluxDB2 wird nicht (mehr) gesichert, z. B. nach Abschaltung
INFLUX_TOKEN="${INFLUX_TOKEN:-}"
export INFLUX_TOKEN
STAGING="${STAGING:-/srv/backup-staging}"
KEEP_DAILY="${KEEP_DAILY:-7}"
KEEP_WEEKLY="${KEEP_WEEKLY:-5}"
KEEP_MONTHLY="${KEEP_MONTHLY:-12}"
HC_URL="${HC_URL:-}"

exec 9>/run/pi-backup.lock
flock -n 9 || { echo "Backup laeuft bereits." >&2; exit 0; }

: > "$LOG"
exec > >(tee -a "$LOG") 2>&1

failed=()

log() { printf '%s %s\n' "$(date '+%F %T')" "$*"; }

# healthchecks.io: hc start | hc fail | hc ""  (Body = Ende des Logs)
hc() {
  [[ -z "$HC_URL" ]] && return 0
  local suffix="${1:+/$1}"
  tail -c 9000 "$LOG" | curl -fsS -m 15 --retry 3 --data-binary @- "$HC_URL$suffix" >/dev/null || true
}

# Fuehrt einen Schritt in einer Subshell mit aktivem set -e aus.
# (Ein Aufruf in "cmd || ..." wuerde set -e im Schritt stillschweigend abschalten.)
step() {
  local name=$1; shift
  set +e
  ( set -Eeuo pipefail; "$@" )
  local rc=$?
  set -e
  if (( rc != 0 )); then
    log "FEHLER: $name (Exit $rc)"
    failed+=("$name")
  fi
}

on_exit() {
  local rc=$?
  if (( rc == 0 )); then
    log "Backup OK"
    hc ""
  else
    log "Backup FEHLGESCHLAGEN (Exit $rc)"
    hc fail
  fi
}
trap on_exit EXIT

prechecks() {
  local c
  for c in docker restic rsync flock mountpoint; do
    command -v "$c" >/dev/null || { log "Programm fehlt: $c"; exit 1; }
  done
  [[ -z "$HC_URL" ]] || command -v curl >/dev/null || { log "Programm fehlt: curl"; exit 1; }
  [[ -f "$EXCLUDE_FILE" ]] || { log "Fehlt: $EXCLUDE_FILE"; exit 1; }
  mkdir -p "$STAGING"/{timescaledb,grafana,portainer}
  chmod 700 "$STAGING"
}

# --- 1. TimescaleDB ---------------------------------------------------
dump_timescaledb() {
  local dir="$STAGING/timescaledb"
  log "TimescaleDB: pg_dump"
  {
    echo "dump_start=$(date -Is)"
    docker exec timescaledb psql -U postgres -d home -XAtc \
      "SELECT 'postgres=' || current_setting('server_version')
       UNION ALL
       SELECT 'timescaledb=' || extversion FROM pg_extension WHERE extname = 'timescaledb'"
    echo "image=$(docker inspect -f '{{.Config.Image}}' timescaledb)"
  } > "$dir/versions.txt.tmp"

  # Dump in die Datei im Container (seekbar -> pg_restore kann gezielt/parallel lesen).
  # -Z 0: unkomprimiert, damit restic deduplizieren und selbst komprimieren kann.
  # Warnungen "circular foreign-key constraints" sind bei TimescaleDB normal.
  docker exec timescaledb sh -c \
    'pg_dump -U postgres -d home -Fc -Z 0 -f /tmp/pi-backup.dump 2>/tmp/pi-backup.log \
       || { cat /tmp/pi-backup.log >&2; exit 1; }
     pg_restore --list /tmp/pi-backup.dump >/dev/null'
  docker cp timescaledb:/tmp/pi-backup.dump "$dir/home.dump.tmp" >/dev/null
  docker exec timescaledb rm -f /tmp/pi-backup.dump /tmp/pi-backup.log

  docker exec timescaledb pg_dumpall -U postgres --globals-only > "$dir/globals.sql.tmp"

  mv "$dir/home.dump.tmp"    "$dir/home.dump"
  mv "$dir/globals.sql.tmp"  "$dir/globals.sql"
  mv "$dir/versions.txt.tmp" "$dir/versions.txt"
  log "TimescaleDB: $(du -h "$dir/home.dump" | cut -f1) Dump"
}

# --- 2. InfluxDB2 -----------------------------------------------------
backup_influxdb() {
  log "InfluxDB2: influx backup"
  # -e INFLUX_TOKEN ohne Wert: Token kommt aus der Umgebung, nicht aus der Prozessliste
  docker exec -e INFLUX_TOKEN influxdb sh -c \
    'rm -rf /tmp/pi-backup /tmp/pi-backup.log
     influx backup /tmp/pi-backup >/tmp/pi-backup.log 2>&1 \
       || { tail -20 /tmp/pi-backup.log >&2; exit 1; }
     grep WARN /tmp/pi-backup.log >&2 || true
     rm -f /tmp/pi-backup.log'
  rm -rf "$STAGING/influxdb2.tmp"
  docker cp influxdb:/tmp/pi-backup "$STAGING/influxdb2.tmp" >/dev/null
  docker exec influxdb rm -rf /tmp/pi-backup

  if [[ -z "$(find "$STAGING/influxdb2.tmp" -name '*.manifest' -print -quit)" ]]; then
    log "InfluxDB2: kein Manifest im Backup"
    exit 1
  fi
  rm -rf "$STAGING/influxdb2"
  mv "$STAGING/influxdb2.tmp" "$STAGING/influxdb2"
  log "InfluxDB2: $(du -sh "$STAGING/influxdb2" | cut -f1) Backup"
}

# --- 3. Grafana + Portainer -------------------------------------------
copy_small_state() {
  local c stopped=()
  restart() {
    for c in "${stopped[@]}"; do
      docker start "$c" >/dev/null && log "gestartet: $c" || log "FEHLER: $c startet nicht"
    done
    stopped=()
  }
  trap restart EXIT
  trap 'exit 143' TERM INT HUP

  for c in "${STOP_FOR_COPY[@]}"; do
    if [[ "$(docker inspect -f '{{.State.Running}}' "$c" 2>/dev/null)" == true ]]; then
      docker stop -t 30 "$c" >/dev/null
      stopped+=("$c")
      log "gestoppt: $c"
    fi
  done
  rsync -a --delete /srv/docker/grafana/data/   "$STAGING/grafana/"
  rsync -a --delete /srv/docker/portainer/data/ "$STAGING/portainer/"
  restart
}

# --- 4. restic ----------------------------------------------------------
run_repo() {
  local envfile=$1 name
  name="$(basename "$envfile" .env)"
  name="${name#repo-}"

  set -a
  # shellcheck source=/dev/null
  source "$envfile"
  set +a

  if [[ -n "${REQUIRE_MOUNT:-}" ]] && ! mountpoint -q "$REQUIRE_MOUNT"; then
    log "[$name] $REQUIRE_MOUNT ist nicht gemountet"
    exit 1
  fi

  log "[$name] backup"
  restic backup "$SRC_DIR" "$STAGING" \
    --exclude-file "$EXCLUDE_FILE" --tag pi-backup --host "$(hostname)"

  local prune=()
  [[ "$(date +%u)" == 7 ]] && prune=(--prune)
  log "[$name] forget ${prune[*]}"
  restic forget --tag pi-backup \
    --keep-daily "$KEEP_DAILY" --keep-weekly "$KEEP_WEEKLY" --keep-monthly "$KEEP_MONTHLY" \
    "${prune[@]}"

  if [[ "$(date +%u)" == 7 ]]; then
    log "[$name] check (5 % Stichprobe der Daten)"
    restic check --read-data-subset=5%
  fi
}

main() {
  prechecks
  hc start
  log "Start"

  step timescaledb dump_timescaledb
  if [[ -n "$INFLUX_TOKEN" ]]; then
    step influxdb2 backup_influxdb
  else
    log "InfluxDB2: uebersprungen (INFLUX_TOKEN leer)"
    rm -rf "$STAGING/influxdb2"
  fi
  step grafana+portainer copy_small_state

  shopt -s nullglob
  local repos=("$CONF_DIR"/repo-*.env) f
  (( ${#repos[@]} )) || { log "Keine Repos: $CONF_DIR/repo-*.env"; exit 1; }
  for f in "${repos[@]}"; do
    step "restic:$(basename "$f" .env)" run_repo "$f"
  done

  if (( ${#failed[@]} )); then
    log "Fehlgeschlagen: ${failed[*]}"
    exit 2
  fi
}

main "$@"
