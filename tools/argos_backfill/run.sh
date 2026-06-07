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

# One migrate_unit.py per line. --hour passed only when present (hourly segments).
# A unit failure logs FAIL and is retried on the next run (idempotent).
< "$WORK" xargs -P "$PARALLEL" -L1 bash -c '
  set -- $0
  if [ -n "${3:-}" ]; then
    '"$PY"' '"$HERE"'/migrate_unit.py --station "$1" --date "$2" --hour "$3"
  else
    '"$PY"' '"$HERE"'/migrate_unit.py --station "$1" --date "$2"
  fi
' 2>&1 | tee "$LOG"

echo "---- summary ----"
for k in OK SKIP EMPTY FAIL; do
  printf "%-6s %s\n" "$k" "$(grep -c "^$k" "$LOG" 2>/dev/null || echo 0)"
done
rm -f "$WORK"
echo "done. re-run the same command to retry FAILs (idempotent)."
