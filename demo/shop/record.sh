#!/usr/bin/env bash
# Records a headless Claude Code session that learns the demo shop through the otchri MCP server only.
# Starts the shop on 127.0.0.1:8765 for the duration of the session. The agent may write files (its adapter and
# mapper) but has no shell: every query goes through otchri. Everything the run produces goes to project/
# (ignored by git): otchri's trace store, the agent's files (project/agent), the transcript and stderr.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
OUT="$HERE/project"
WORK="$OUT/agent"
rm -rf "$OUT" && mkdir -p "$WORK"
cd "$ROOT"
"$ROOT/.venv/bin/python" -m uvicorn demo.shop.app:app --host 127.0.0.1 --port 8765 --log-level warning \
  > "$OUT/shop.log" 2>&1 &
SHOP=$!
trap 'kill $SHOP 2>/dev/null || true' EXIT
"$ROOT/.venv/bin/python" - "$WORK/openapi.json" <<'PY'
import sys, time, urllib.request
for _ in range(100):
    try:
        data = urllib.request.urlopen("http://127.0.0.1:8765/openapi.json", timeout=1).read()
        break
    except OSError:
        time.sleep(0.1)
else:
    sys.exit("the shop did not start")
open(sys.argv[1], "wb").write(data)
PY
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
