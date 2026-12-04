#!/usr/bin/env bash
# =====================================================================
# Restore-Test: prueft den letzten Snapshot eines restic-Repos, ohne die
# laufenden Container anzufassen (alles in Wegwerf-Containern ohne Netz).
#
#   1. Wichtige Dateien im Snapshot vorhanden?
#   2. TimescaleDB-Dump in Wegwerf-Container einspielen (pre/post_restore)
#      und Zeilenzahlen je Tabelle mit der Live-DB vergleichen
#   3. InfluxDB2-Backup in Wegwerf-Container einspielen (--full),
#      Buckets und juengsten Messpunkt je Bucket anzeigen
#
# Aufruf:  sudo ./restore-test.sh [/etc/pi-backup/repo-XYZ.env] [--skip-influx]
#          Ohne Repo-Angabe: erstes /etc/pi-backup/repo-*.env
# Platzbedarf: ca. 2x Groesse von $STAGING unter /srv (wird danach geloescht).
# =====================================================================
set -Eeuo pipefail

CONF_DIR="${PI_BACKUP_CONF:-/etc/pi-backup}"
SKIP_INFLUX=0
REPO_ENV=""
for a in "$@"; do
  case "$a" in
    --skip-influx) SKIP_INFLUX=1 ;;
    *) REPO_ENV="$a" ;;
  esac
done

[[ $EUID -eq 0 ]] || { echo "Bitte als root ausfuehren (sudo)." >&2; exit 1; }

# shellcheck source=/dev/null
source "$CONF_DIR/backup.env"
STAGING="${STAGING:-/srv/backup-staging}"
if [[ -z "$REPO_ENV" ]]; then
  shopt -s nullglob
  envs=("$CONF_DIR"/repo-*.env)
  REPO_ENV="${envs[0]:?keine $CONF_DIR/repo-*.env}"
fi
set -a
# shellcheck source=/dev/null
source "$REPO_ENV"
set +a

TS_C=restoretest-timescaledb
IN_C=restoretest-influxdb
TMP="$(mktemp -d /srv/restore-test.XXXXXX)"
problems=0

log()  { printf '\n=== %s\n' "$*"; }
warn() { printf '!!! %s\n' "$*"; problems=$((problems + 1)); }

cleanup() {
  local rc=$?
  docker rm -f -v "$TS_C" "$IN_C" >/dev/null 2>&1 || true
  rm -rf "$TMP"
  # Optional: eigener Check auf healthchecks.io (Periode 31 Tage)
  if [[ -n "${HC_URL_RESTORETEST:-}" ]]; then
    local suffix=""; (( rc == 0 )) || suffix="/fail"
    curl -fsS -m 15 --retry 3 -o /dev/null "$HC_URL_RESTORETEST$suffix" || true
  fi
}
trap cleanup EXIT

wait_until() {  # wait_until <sekunden> <befehl...>
  local t=$1; shift
  for ((i = 0; i < t; i += 2)); do
    "$@" >/dev/null 2>&1 && return 0
    sleep 2
  done
  return 1
}

# --- 0. Snapshot ------------------------------------------------------
log "Repo: $RESTIC_REPOSITORY"
restic snapshots --tag pi-backup --latest 1

# --- 1. Wichtige Dateien ------------------------------------------------
log "Wichtige Dateien im letzten Snapshot"
for p in \
  /srv/docker/nibe-frequenz-regler/start.sh \
  /srv/docker/adguard/conf/AdGuardHome.yaml \
  "$STAGING/grafana/grafana.db" \
  "$STAGING/portainer/portainer.db" \
  "$STAGING/timescaledb/home.dump" \
  "$STAGING/timescaledb/globals.sql"; do
  if restic ls latest --tag pi-backup "$p" 2>/dev/null | grep -qxF "$p"; then
    echo "ok      $p"
  else
    warn "FEHLT  $p"
  fi
done

# --- Restore der Exporte ------------------------------------------------
log "Restore der DB-Exporte nach $TMP"
restic restore latest --tag pi-backup --target "$TMP" \
  --include "$STAGING/timescaledb" --include "$STAGING/influxdb2"
R_TS="$TMP$STAGING/timescaledb"
R_IN="$TMP$STAGING/influxdb2"

# --- 2. TimescaleDB -----------------------------------------------------
log "TimescaleDB"
cat "$R_TS/versions.txt"
TS_IMAGE="$(sed -n 's/^image=//p' "$R_TS/versions.txt")"
DUMP_START="$(sed -n 's/^dump_start=//p' "$R_TS/versions.txt")"

# timescaledb-tune erkennt im Container auf dem Pi den Speicher nicht (kein
# cgroup memory.max) und bricht ab -> Tuning aus bzw. Werte vorgeben wie im
# Produktiv-Stack (TS_TUNE_MEMORY/TS_TUNE_NUM_CPUS)
docker run -d --name "$TS_C" --network none -e POSTGRES_PASSWORD=restoretest \
  -e NO_TS_TUNE=true -e TS_TUNE_MEMORY=1GB -e TS_TUNE_NUM_CPUS=2 \
  -v "$R_TS:/restore:ro" "$TS_IMAGE" >/dev/null
wait_until 180 sh -c "docker logs $TS_C 2>&1 | grep -q 'PostgreSQL init process complete'" \
  || { warn "Container startet nicht"; docker logs --tail 30 "$TS_C"; exit 1; }
wait_until 60 docker exec "$TS_C" pg_isready -U postgres -q

# Rollen (telegraf, grafana) inkl. Passwort-Hashes; "role postgres already exists" ist normal
docker exec "$TS_C" psql -U postgres -d postgres -Xq -f /restore/globals.sql >/dev/null 2>&1 || true
docker exec "$TS_C" createdb -U postgres home
docker exec "$TS_C" psql -U postgres -d home -Xqc \
  "CREATE EXTENSION IF NOT EXISTS timescaledb; SELECT timescaledb_pre_restore();" >/dev/null
set +e
docker exec "$TS_C" pg_restore -U postgres -d home /restore/home.dump 2>"$TMP/pg_restore.log"
set -e
docker exec "$TS_C" psql -U postgres -d home -Xqc "SELECT timescaledb_post_restore();" >/dev/null

real_errors="$(grep -i 'error' "$TMP/pg_restore.log" | grep -v 'already exists' || true)"
if [[ -n "$real_errors" ]]; then
  warn "pg_restore meldet Fehler:"
  echo "$real_errors" | head -20
else
  echo "pg_restore ohne relevante Fehler"
fi

# Zeilen je raw-Tabelle bis kurz vor Dump-Beginn - muss in Backup und Live-DB gleich sein
COUNT_SQL=$(cat <<'SQL'
SELECT string_agg(format(
  'SELECT %L, count(*), max(time) FROM raw.%I WHERE time < %L::timestamptz - interval ''5 minutes''',
  table_name, table_name, :'cutoff'), E'\nUNION ALL\n') || E'\nORDER BY 1'
FROM information_schema.tables
WHERE table_schema = 'raw' AND table_type = 'BASE TABLE'
\gexec
SQL
)
counts() {  # counts <container>
  docker exec -i "$1" psql -U postgres -d home -XAt -F '|' -v cutoff="$DUMP_START" <<<"$COUNT_SQL"
}
counts "$TS_C" > "$TMP/counts_backup.txt"

if [[ "$(docker inspect -f '{{.State.Running}}' timescaledb 2>/dev/null)" == true ]]; then
  counts timescaledb > "$TMP/counts_live.txt"
  printf '%-22s %14s %14s\n' tabelle backup live
  join -t '|' -a1 -a2 -e '-' -o 0,1.2,2.2 \
       <(sort "$TMP/counts_backup.txt") <(sort "$TMP/counts_live.txt") \
    | while IFS='|' read -r t b l; do
        mark=""; [[ "$b" == "$l" ]] || mark="  <-- Abweichung"
        printf '%-22s %14s %14s%s\n' "$t" "$b" "$l" "$mark"
      done
  if ! diff -q <(cut -d'|' -f1,2 "$TMP/counts_backup.txt" | sort) \
              <(cut -d'|' -f1,2 "$TMP/counts_live.txt"   | sort) >/dev/null; then
    warn "Zeilenzahlen weichen ab (Aufbewahrungsrichtlinie zwischen Backup und Test gelaufen?)"
  fi
else
  echo "Live-TimescaleDB laeuft nicht - nur Backup-Werte:"
  cat "$TMP/counts_backup.txt"
fi
echo "calc-Objekte im Backup: $(docker exec "$TS_C" psql -U postgres -d home -XAtc \
  "SELECT count(*) FROM timescaledb_information.continuous_aggregates")"

# --- 3. InfluxDB2 -------------------------------------------------------
if [[ -z "${INFLUX_TOKEN:-}" && ! -d "$R_IN" ]]; then
  log "InfluxDB2 nicht im Backup (INFLUX_TOKEN leer) - uebersprungen"
elif [[ ! -d "$R_IN" ]]; then
  warn "InfluxDB2-Backup fehlt im Snapshot, obwohl INFLUX_TOKEN gesetzt ist"
elif (( SKIP_INFLUX )); then
  log "InfluxDB2 uebersprungen (--skip-influx)"
else
  log "InfluxDB2"
  IN_IMAGE="$(docker inspect -f '{{.Config.Image}}' influxdb 2>/dev/null || echo influxdb:2.7.11)"
  docker run -d --name "$IN_C" --network none -v "$R_IN:/restore:ro" \
    -e DOCKER_INFLUXDB_INIT_MODE=setup \
    -e DOCKER_INFLUXDB_INIT_USERNAME=restoretest \
    -e DOCKER_INFLUXDB_INIT_PASSWORD=restoretest-pw \
    -e DOCKER_INFLUXDB_INIT_ORG=restoretest \
    -e DOCKER_INFLUXDB_INIT_BUCKET=restoretest \
    -e DOCKER_INFLUXDB_INIT_ADMIN_TOKEN=restoretest-token \
    "$IN_IMAGE" >/dev/null
  wait_until 120 docker exec "$IN_C" influx bucket list -t restoretest-token \
    || { warn "InfluxDB-Testcontainer startet nicht"; docker logs --tail 30 "$IN_C"; exit 1; }

  # Ausgabe (eine Zeile je Shard) nur bei Fehler zeigen
  if ! docker exec "$IN_C" influx restore /restore --full -t restoretest-token \
       >"$TMP/influx_restore.log" 2>&1; then
    warn "influx restore fehlgeschlagen:"
    tail -20 "$TMP/influx_restore.log"
    exit 1
  fi
  echo "influx restore: $(grep -c 'Restoring TSM snapshot' "$TMP/influx_restore.log") Shards eingespielt"
  # Nach --full gilt das Original-Operator-Token
  export INFLUX_TOKEN
  inflx() { docker exec -e INFLUX_TOKEN "$IN_C" influx "$@"; }

  orgs_json="$(inflx org list --json)" || { warn "Original-Token gilt nicht nach Restore"; orgs_json="[]"; }
  while IFS=$'\t' read -r org_id org_name; do
    [[ -n "$org_id" ]] || continue
    echo "Org: $org_name"
    inflx bucket list --org-id "$org_id" --json \
      | python3 -c 'import json,sys; [print(b["name"]) for b in json.load(sys.stdin) if not b["name"].startswith("_")]' \
      | while read -r bucket; do
          # last() je Serie, dann nur _time behalten: so stoeren gemischte
          # Feldtypen (float/int/string) beim Zusammenfassen nicht
          out="$(inflx query --org-id "$org_id" --raw \
            "from(bucket: \"$bucket\") |> range(start: -3d) |> last() |> keep(columns: [\"_time\"]) |> group() |> sort(columns: [\"_time\"], desc: true) |> limit(n: 1)" \
            2>&1 || true)"
          newest="$(grep -oE '20[0-9]{2}-[0-9-]+T[0-9:.]+Z' <<<"$out" | sort | tail -1 || true)"
          if [[ -z "$newest" ]] && grep -qi 'error' <<<"$out"; then
            newest="Abfragefehler: $(grep -i -m1 'error' <<<"$out" | cut -c1-120)"
          fi
          printf '  %-30s juengster Punkt (3 Tage): %s\n' "$bucket" "${newest:-keiner}"
        done
  done < <(python3 -c 'import json,sys; [print(o["id"]+"\t"+o["name"]) for o in json.load(sys.stdin)]' <<<"$orgs_json")
fi

# --- Ergebnis -----------------------------------------------------------
log "Ergebnis"
if (( problems )); then
  echo "Restore-Test mit $problems Auffaelligkeit(en) - siehe '!!!' oben."
  exit 1
fi
echo "Restore-Test OK."
