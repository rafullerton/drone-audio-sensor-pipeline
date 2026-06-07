#!/usr/bin/env bash
# Orchestrate the Argos GCP -> Azure backfill: enumerate units, fan them out
# across N parallel workers, each running migrate_unit.py (idempotent, resumable).
#
#   ./run.sh 2026/04/01 2026/06/06            # date range (inclusive)
#   PARALLEL=24 STATIONS=SH000,SH002 ./run.sh 2026/05/01 2026/05/31
#
# Resumable: re-run with the same args — units already in the catalog are skipped.
# Requires: python deps (requirements.txt) + the env in backfill.env (see README).
set -euo pipefail

START="${1:?usage: run.sh <start YYYY/MM/DD> <end YYYY/MM/DD>}"
END="${2:?usage: run.sh <start YYYY/MM/DD> <end YYYY/MM/DD>}"
PARALLEL="${PARALLEL:-16}"
HERE="$(cd "$(dirname "$0")" && pwd)"
PY="${PYTHON:-python3}"
LOG="${LOG:-/tmp/argos_backfill_$(date +%Y%m%d_%H%M%S).log}"

echo "enumerating units ${START}..${END} (SEGMENT=${SEGMENT:-daily}) ..."
WORK="$(mktemp)"
"$PY" "$HERE/enumerate_units.py" --start "$START" --end "$END" > "$WORK"
TOTAL=$(wc -l < "$WORK" | tr -d ' ')
echo "$TOTAL units -> $PARALLEL workers; log: $LOG"

# One migrate_unit.py per line. xargs runs:  bash -c 'SCRIPT' <station> <date> [hour]
# so inside the script $0=station, $1=date, $2=hour (no `set --` re-split).
# --hour passed only when present (hourly segments). A unit failure logs FAIL and
# is retried on the next run (idempotent).
< "$WORK" xargs -P "$PARALLEL" -L1 bash -c '
  st="$0"; dt="${1:-}"; hr="${2:-}"
  if [ -n "$hr" ]; then
    '"$PY"' '"$HERE"'/migrate_unit.py --station "$st" --date "$dt" --hour "$hr"
  else
    '"$PY"' '"$HERE"'/migrate_unit.py --station "$st" --date "$dt"
  fi
' 2>&1 | tee "$LOG"

echo "---- summary ----"
for k in OK SKIP EMPTY FAIL; do
  printf "%-6s %s\n" "$k" "$(grep -c "^$k" "$LOG" 2>/dev/null || echo 0)"
done
rm -f "$WORK"
echo "done. re-run the same command to retry FAILs (idempotent)."
