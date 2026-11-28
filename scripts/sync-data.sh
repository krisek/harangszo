#!/usr/bin/env bash
# Copy locations+events from the local Postgres to the live (k8s) one.
#
#   scripts/sync-data.sh sync [--force]   backup live, replace it with local, verify
#   scripts/sync-data.sh backup [file]    dump live data to backups/
#   scripts/sync-data.sh restore <file>   load a dump into live (replaces data)
#
# Local password: export PGPASSWORD=... (or use ~/.pgpass).
set -euo pipefail

CTX=${KUBE_CONTEXT:-h8s}
NS=${NAMESPACE:-harangszo}
POD=${POD:-harangszo-postgres-0}
REMOTE_DB=${REMOTE_DB:-it}
REMOTE_USER=${REMOTE_USER:-postgres}
LOCAL_URL=${LOCAL_DATABASE_URL:-postgresql://postgres@localhost:5432/it}
BACKUP_DIR=${BACKUP_DIR:-$(cd "$(dirname "$0")/.." && pwd)/backups}
TABLES=(-t locations -t events -t events_id_seq)

k()     { kubectl --context "$CTX" -n "$NS" "$@"; }
rpsql() { k exec -i "$POD" -- psql -U "$REMOTE_USER" -d "$REMOTE_DB" -v ON_ERROR_STOP=1 "$@"; }
lpsql() { psql "$LOCAL_URL" -v ON_ERROR_STOP=1 "$@"; }
# newer local pg_dump emits things a PG16 server/psql does not know
clean() { grep -v -e '^SET transaction_timeout' -e '^\\restrict' -e '^\\unrestrict'; }

COUNT_SQL="select count(*)||' '||(select count(*) from events) from locations"  # locations events
counts_local()  { lpsql -Atc "$COUNT_SQL"; }
counts_remote() { rpsql -Atc "$COUNT_SQL"; }

cmd_backup() {
  mkdir -p "$BACKUP_DIR"
  local out=${1:-$BACKUP_DIR/live-$(date +%Y%m%d-%H%M%S).sql}
  k exec "$POD" -- pg_dump -U "$REMOTE_USER" -d "$REMOTE_DB" --data-only --no-owner "${TABLES[@]}" | clean > "$out"
  [ -s "$out" ] || { rm -f "$out"; echo "backup failed/empty" >&2; exit 1; }
  echo "backup: $out ($(wc -l < "$out") lines)" >&2
  echo "$out"
}

cmd_restore() {
  local file=${1:?usage: restore <file>}
  [ -s "$file" ] || { echo "no such dump: $file" >&2; exit 1; }
  # one transaction: if anything fails the live data is untouched
  { echo 'TRUNCATE events, locations;'; clean < "$file"; } | rpsql -q --single-transaction -o /dev/null
}

cmd_sync() {
  local force=${1:-}
  read -r l_loc l_ev <<< "$(counts_local)"
  read -r r_loc r_ev <<< "$(counts_remote)"
  [[ "$r_loc" =~ ^[0-9]+$ && "$r_ev" =~ ^[0-9]+$ ]] || { echo "cannot read live counts (cluster/db unreachable?)" >&2; exit 1; }
  echo "local : $l_loc locations, $l_ev events"
  echo "live  : $r_loc locations, $r_ev events"
  [ "$l_loc" -gt 0 ] && [ "$l_ev" -gt 0 ] || { echo "local data is empty - refusing" >&2; exit 1; }
  # guard against copying a half-finished local sync
  if [ "$force" != "--force" ] && { [ $((l_loc * 10)) -lt $((r_loc * 8)) ] || [ $((l_ev * 2)) -lt "$r_ev" ]; }; then
    echo "local looks much smaller than live (sync unfinished?). Use --force to override." >&2
    exit 1
  fi
  local bak; bak=$(cmd_backup | tail -1)
  local dump; dump=$(mktemp)
  pg_dump "$LOCAL_URL" --data-only --no-owner "${TABLES[@]}" | clean > "$dump"
  cmd_restore "$dump"; rm -f "$dump"
  read -r n_loc n_ev <<< "$(counts_remote)"
  echo "live now: $n_loc locations, $n_ev events"
  if [ "$n_loc" = "$l_loc" ] && [ "$n_ev" = "$l_ev" ]; then
    echo "OK - live matches local. Rollback: $0 restore $bak"
  else
    echo "MISMATCH after load! Rollback: $0 restore $bak" >&2; exit 1
  fi
}

case ${1:-} in
  sync)    shift; cmd_sync "$@" ;;
  backup)  shift; cmd_backup "$@" >/dev/null ;;
  restore) shift; cmd_restore "$@" ;;
  *) sed -n '2,9p' "$0"; exit 1 ;;
esac
