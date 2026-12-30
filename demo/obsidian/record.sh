#!/usr/bin/env bash
# Record an agent learning three Obsidian MCP servers through Otchri.
# Use --resume [run-directory] to continue a previous recording.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
source "$HERE/../record-common.sh"
require_recording_tools

SERVERS="$HERE/project/servers"
LAST_RUN="$HERE/project/last-run"
export PATH="$REPO_ROOT/.venv/bin:$PATH"
command -v node >/dev/null || { echo "Node.js is required. Run uv sync --all-extras." >&2; exit 1; }

# Give Otchri, its input mapper, and the target servers a network namespace with only loopback.
NOLAN='ip link set lo up && exec "$0" "$@"'
[ "$(unshare -rn sh -c "$NOLAN" sh -c 'tail -n +3 /proc/net/dev | cut -d: -f1 | tr -d " "')" = "lo" ] \
  || { echo "unshare -rn is required to isolate the Obsidian servers." >&2; exit 1; }

TASK="$(cat "$HERE/task.md")"
case "${1:-}" in
  "")
    new_recording "$HERE"
    printf '%s\n' "$OUT" > "$LAST_RUN"
    ;;
  --resume)
    [ "$#" -le 2 ] || { echo "Usage: $0 [--resume [run-directory]]" >&2; exit 1; }
    if [ "$#" -eq 2 ]; then
      OUT="$(cd -- "$2" && pwd)"
    elif [ -f "$LAST_RUN" ]; then
      OUT="$(cat "$LAST_RUN")"
    else
      OUT="$HERE/project"
    fi
    WORK="$OUT/agent"
    [ -d "$WORK" ] || { echo "No recording to resume at $OUT." >&2; exit 1; }
    N=1
    while [ -e "$OUT/transcript.resume$N.jsonl" ] || [ -e "$OUT/stderr.resume$N.txt" ]; do
      N=$((N + 1))
    done
    RECORD_TRANSCRIPT="$OUT/transcript.resume$N.jsonl"
    RECORD_STDERR="$OUT/stderr.resume$N.txt"
    TASK="Continue the previous recording. Read project_summary and your existing files in {WORK} first. Reuse the stored runs and completed jobs before querying the targets again."$'\n\n'"$TASK"
    ;;
  *) echo "Usage: $0 [--resume [run-directory]]" >&2; exit 1 ;;
esac

if [ ! -d "$SERVERS/node_modules" ]; then
  mkdir -p "$SERVERS"
  (
    cd "$SERVERS"
    npm init -y >/dev/null
    npm install --no-audit --no-fund --ignore-scripts \
      @bitbonsai/mcpvault@0.18.9 mcp-server-obsidian@2.1.0 @modelcontextprotocol/server-filesystem@2.4.2 \
      > "$OUT/npm.log" 2>&1
  )
fi
record_session "$TASK" unshare -rn sh -c "$NOLAN" "$OTCHRI" --project "$OUT"
