#!/usr/bin/env bash
# Record an agent learning the transaction behavior of sqlite3 and DuckDB through Otchri.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
source "$HERE/../record-common.sh"
require_recording_tools
"$PYTHON" -c 'import duckdb' 2>/dev/null || { echo "DuckDB is required. Run uv sync --all-extras." >&2; exit 1; }

# Give Otchri and its input mapper a network namespace with only loopback.
NOLAN='ip link set lo up && exec "$0" "$@"'
[ "$(unshare -rn sh -c "$NOLAN" sh -c 'tail -n +3 /proc/net/dev | cut -d: -f1 | tr -d " "')" = "lo" ] \
  || { echo "unshare -rn is required to isolate the database experiment." >&2; exit 1; }

new_recording "$HERE"
record_session "$(cat "$HERE/task.md")" unshare -rn sh -c "$NOLAN" "$OTCHRI" --project "$OUT"
