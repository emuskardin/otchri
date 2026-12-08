#!/usr/bin/env bash
# Records a headless Claude Code session that runs the experiment through the otchri MCP server only.
# The agent may write files (its adapters and mapper) but has no shell: every query goes through otchri.
# Everything the run produces goes to project/ (ignored by git): otchri's trace store, the agent's files
# (project/agent), the transcript and stderr.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
OUT="$HERE/project"
WORK="$OUT/agent"
rm -rf "$OUT" && mkdir -p "$WORK"
"$ROOT/.venv/bin/python" -c 'import json, sys
print(json.dumps({"mcpServers": {"otchri": {"command": sys.argv[1], "args": ["--project", sys.argv[2]]}}}))' \
  "$ROOT/.venv/bin/otchri" "$OUT" > "$OUT/mcp.json"
TASK="$(cat "$HERE/task.md")"
PROMPT="${TASK//"{WORK}"/"$WORK"}"
cd "$WORK"
claude -p "$PROMPT" --mcp-config "$OUT/mcp.json" --strict-mcp-config --setting-sources project \
  --permission-mode acceptEdits --allowedTools mcp__otchri \
  --disallowedTools Bash Glob Grep WebFetch WebSearch Agent Task NotebookEdit \
  --output-format stream-json --verbose > "$OUT/transcript.jsonl" 2> "$OUT/stderr.txt"
