#!/usr/bin/env bash
# Records a headless Claude Code session that learns what three Obsidian MCP servers do to a vault, through the
# otchri MCP server only. Installs the servers (pinned versions, from npm) into project/servers first; Node.js comes
# from the demo extras (uv sync --all-extras). The agent may write files (its adapter and mapper) but has no shell:
# every query goes through otchri. The otchri MCP server runs in its own network namespace (unshare -rn), so it,
# the agent's adapter and every server the adapter starts have no network at all, whatever the agent's code does.
# Everything the run produces goes to project/ (ignored by git): the servers,
# otchri's trace store, the agent's files (project/agent), the transcript and stderr.
# `record.sh --resume` continues a session that was cut off (by a usage limit, say): it keeps project/, and the
# agent picks up from its files and otchri's stored queries (demo/resume.md). Each resumed session gets its own
# transcript.
set -euo pipefail
RESUME=0; [ "${1:-}" = "--resume" ] && RESUME=1
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
OUT="$HERE/project"
WORK="$OUT/agent"
SERVERS="$OUT/servers"
export PATH="$ROOT/.venv/bin:$PATH"
command -v node >/dev/null || { echo "node not found: run uv sync --all-extras" >&2; exit 1; }
# otchri and everything it starts run without network access (unshare -rn); stop if the system does not allow it
NOLAN='ip link set lo up && exec "$0" "$@"'  # a network namespace with only loopback, up
[ "$(unshare -rn sh -c "$NOLAN" sh -c 'tail -n +3 /proc/net/dev | cut -d: -f1 | tr -d " "')" = "lo" ] \
  || { echo "unshare -rn is not available: the servers could not be cut off from the network" >&2; exit 1; }
LOG="$OUT/transcript.jsonl"; ERR="$OUT/stderr.txt"
if [ "$RESUME" = 1 ]; then
  [ -d "$WORK" ] || { echo "nothing to resume: $WORK does not exist" >&2; exit 1; }
  N=1; while [ -e "$OUT/transcript.resume$N.jsonl" ]; do N=$((N + 1)); done
  LOG="$OUT/transcript.resume$N.jsonl"; ERR="$OUT/stderr.resume$N.txt"
else
  rm -rf "$OUT" && mkdir -p "$WORK" "$SERVERS"
fi
if [ ! -d "$SERVERS/node_modules" ]; then
  mkdir -p "$SERVERS" && cd "$SERVERS"
  npm init -y > /dev/null
  npm install --no-audit --no-fund --ignore-scripts \
    @bitbonsai/mcpvault@0.18.9 mcp-server-obsidian@2.1.0 @modelcontextprotocol/server-filesystem@2.4.2 \
    > "$OUT/npm.log" 2>&1
fi
"$ROOT/.venv/bin/python" -c 'import json, sys
args = ["-rn", "sh", "-c", sys.argv[1], sys.argv[2], "--project", sys.argv[3]]
print(json.dumps({"mcpServers": {"otchri": {"command": "unshare", "args": args}}}))' \
  "$NOLAN" "$ROOT/.venv/bin/otchri" "$OUT" > "$OUT/mcp.json"
TASK="$(cat "$HERE/task.md")"
[ "$RESUME" = 1 ] && TASK="$(cat "$HERE/../resume.md")"$'\n\n'"$TASK"
PROMPT="${TASK//"{WORK}"/"$WORK"}"
PROMPT="${PROMPT//"{SERVERS}"/"$SERVERS"}"
cd "$WORK"
claude -p "$PROMPT" --mcp-config "$OUT/mcp.json" --strict-mcp-config --setting-sources project \
  --permission-mode acceptEdits --allowedTools mcp__otchri \
  --disallowedTools Bash Glob Grep WebFetch WebSearch Agent Task NotebookEdit \
  --output-format stream-json --verbose > "$LOG" 2> "$ERR"
